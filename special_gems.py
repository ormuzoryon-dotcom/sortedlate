import io
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
import warnings
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache

from google.api_core.exceptions import Aborted
from google.cloud import firestore, storage

from flask import Blueprint, current_app, jsonify, request, send_file, send_from_directory
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont
from werkzeug.exceptions import HTTPException

gems = Blueprint("gems", __name__)
THEMES = {
    "victorian_christmas": (
        "A refined Victorian Christmas portrait in a candlelit London parlour.",
        "Formal portrait by a decorated Christmas tree.",
        "Group beside a Victorian carriage in falling snow.",
    ),
    "winter_wonderland": (
        "Photorealistic winter holiday portrait in a snowy alpine setting.",
        "Lantern-lit pine forest at dusk.",
        "Warmly lit alpine cabin porch.",
    ),
    "christmas_pets": (
        "Heartwarming Christmas portrait with pets prominent and their markings preserved.",
        "Beside a decorated tree and presents.",
        "Beside a festive wooden sleigh and fireplace.",
    ),
    "christmas_blockbuster": (
        "Cinematic Christmas movie poster illustration, no typography.",
        "Heroic rooftop winter adventure.",
        "Cheerful snowy-town romantic comedy.",
    ),
}
MODELS = ("gemini-3-pro-image-preview", "gemini-3.1-flash-image")
SESSION_TTL = 24 * 60 * 60


def enabled():
    return os.getenv("SPECIAL_GEMS_ENABLED") == "1"


@gems.errorhandler(Exception)
def handle_gems_error(error):
    if isinstance(error, HTTPException):
        return error
    current_app.logger.exception("Special Gems request failed")
    return jsonify(error="Special Gems service temporarily unavailable"), 503


def firestore_client():
    project = os.environ["GOOGLE_CLOUD_PROJECT"]
    return firestore.Client(project=project, database="sorted-late")


@lru_cache(maxsize=1)
def private_bucket():
    name = os.environ.get(
        "SPECIAL_GEMS_BUCKET",
        "gen-lang-client-0637156537-card-assets",
    )
    if not name:
        raise RuntimeError("SPECIAL_GEMS_BUCKET is not configured")
    bucket = storage.Client(project=os.environ["GOOGLE_CLOUD_PROJECT"]).bucket(name)
    bucket.reload()
    config = bucket.iam_configuration
    if not config.uniform_bucket_level_access_enabled or config.public_access_prevention != "enforced":
        raise RuntimeError("Special Gems bucket must enforce uniform access and public access prevention")
    return bucket


def session_ref(db, token):
    return db.collection("special_gems_sessions").document(token)

def run_transaction(db, operation):
    from google.cloud import firestore

    @firestore.transactional
    def wrapped(transaction):
        return operation(transaction)

    return wrapped(db.transaction())

def order_ref(db, order_id):
    return db.collection("special_gems_orders").document(order_id)

def get_document(ref):
    snapshot = ref.get()
    return snapshot.to_dict() if snapshot.exists else None


def get_session(token):
    if not isinstance(token, str):
        return None
    data = get_document(session_ref(firestore_client(), token))
    if (
        not data
        or data.get("status") not in ("previews", "pending_payment", "paid")
        or data.get("expires_at", datetime.min.replace(tzinfo=timezone.utc)).timestamp() <= time.time()
    ):
        return None
    return data


def reserve_customer_attempt(customer, limit, now):
    db = firestore_client()
    ref = db.collection("special_gems_customers").document(customer)

    def reserve(transaction):
        snapshot = ref.get(transaction=transaction)
        data = snapshot.to_dict() if snapshot.exists else {}
        attempts = data.get("attempts", [])
        active = [timestamp for timestamp in attempts if (now - timestamp).total_seconds() < 86400]
        if len(active) >= limit:
            return False
        active.append(now)
        transaction.set(
            ref,
            {"attempts": active, "expires_at": now + timedelta(days=1)},
            merge=True,
        )
        return True

    return run_transaction(db, reserve)


def upload_private_image(object_name, data, content_type):
    blob = private_bucket().blob(object_name)
    blob.upload_from_string(data, content_type=content_type)
    return object_name


def download_private_image(object_name):
    return private_bucket().blob(object_name).download_as_bytes()


def update_document(ref, values):
    ref.update(values)


@gems.after_request
def prevent_gems_caching(response):
    if request.path.startswith("/api/gems/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def setting_int(name, default):
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a non-negative integer") from error
    if value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def price_quote(people, photo_count, pet_count, complexity):
    rates = {
        "extra_person": setting_int("GEMS_PRICE_EXTRA_PERSON_PENCE", 0),
        "extra_photo": setting_int("GEMS_PRICE_EXTRA_PHOTO_PENCE", 0),
        "pets": setting_int("GEMS_PRICE_PETS_PENCE", 0),
        "detailed": setting_int("GEMS_PRICE_DETAILED_SCENE_PENCE", 0),
        "bespoke": setting_int("GEMS_PRICE_BESPOKE_SCENE_PENCE", 0),
    }
    base = 499
    line_items = [("Two AI artwork previews and one finished download", base)]
    charges = [
        ("extra_person", max(0, people - 2)),
        ("extra_photo", max(0, photo_count - 1)),
        ("pets", pet_count),
        ("detailed", int(complexity == "detailed")),
        ("bespoke", int(complexity == "bespoke")),
    ]
    for name, count in charges:
        amount = rates[name] * count
        if amount:
            label = {
                "extra_person": "Additional person",
                "extra_photo": "Additional reference photo",
                "pets": "Pet subjects",
                "detailed": "Detailed Christmas scene",
                "bespoke": "Bespoke Christmas scene",
            }[name]
            line_items.append((f"{label} x {count}", amount))
    return {
        "currency": "GBP",
        "total_pence": sum(amount for _, amount in line_items),
        "line_items": [{"label": label, "amount_pence": amount} for label, amount in line_items],
    }


def compose(master, headline, subtext, watermark=False):
    image = master.copy().convert("RGB")
    draw = ImageDraw.Draw(image)
    w, h = image.size
    font_size = max(18, h // 35)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", font_size)
    except OSError:
        font = ImageFont.load_default(size=font_size)
    for i, text in enumerate((headline, subtext)):
        if not text:
            continue
        box = draw.textbbox((0, 0), text, font=font)
        x = max(10, (w - (box[2] - box[0])) // 2)
        y = int(h * (0.81 + i * 0.07))
        draw.text((x, y), text, font=font, fill="white", stroke_width=3, stroke_fill="#18202c")
    if watermark:
        text = "SORTEDLATE PREVIEW"
        box = draw.textbbox((0, 0), text, font=font)
        draw.text(
            ((w - (box[2] - box[0])) // 2, h // 2),
            text,
            font=font,
            fill="#ffffff",
            stroke_width=2,
            stroke_fill="#555555",
        )
    out = io.BytesIO()
    image.save(out, "JPEG", quality=90 if not watermark else 80)
    return out.getvalue()


def customer_key():
    return request.cookies.get("gems_customer") or request.remote_addr or "unknown"


def paypal_access_token():
    environment = os.getenv("PAYPAL_ENVIRONMENT", "sandbox")
    if environment not in ("sandbox", "live"):
        raise ValueError("PAYPAL_ENVIRONMENT must be sandbox or live")
    host = "api-m.paypal.com" if environment == "live" else "api-m.sandbox.paypal.com"
    credentials = (os.getenv("PAYPAL_CLIENT_ID"), os.getenv("PAYPAL_CLIENT_SECRET"))
    if not all(credentials):
        raise RuntimeError("PayPal credentials are not configured")
    body = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode()
    import base64
    auth = base64.b64encode(f"{credentials[0]}:{credentials[1]}".encode()).decode()
    req = urllib.request.Request(
        f"https://{host}/v1/oauth2/token",
        data=body,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as response:
        return json.loads(response.read())["access_token"]


def paypal_api(path, payload=None, token=None, request_id=None):
    if token is None:
        token = paypal_access_token()
    environment = os.getenv("PAYPAL_ENVIRONMENT", "sandbox")
    host = "api-m.paypal.com" if environment == "live" else "api-m.sandbox.paypal.com"
    req = urllib.request.Request(
        f"https://{host}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "PayPal-Request-Id": request_id or secrets.token_hex(16),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.loads(response.read())


@gems.get("/special-gems")
def page():
    if not enabled():
        return jsonify(error="Special Gems unavailable"), 404
    response = send_from_directory(".", "special-gems.html")
    if not request.cookies.get("gems_customer"):
        response.set_cookie(
            "gems_customer",
            secrets.token_urlsafe(24),
            max_age=86400,
            secure=True,
            httponly=True,
            samesite="Lax",
        )
    return response


@gems.post("/api/gems/quote")
def quote():
    if not enabled():
        return jsonify(error="Special Gems unavailable"), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON"), 400
    try:
        people = int(data.get("people_count", 1))
        photo_count = int(data.get("photo_count", 1))
        pet_count = int(data.get("pet_count", 0))
        complexity = data.get("complexity", "standard")
        if not 1 <= people <= 20 or not 1 <= photo_count <= 4 or not 0 <= pet_count <= 20:
            raise ValueError
        if complexity not in ("standard", "detailed", "bespoke"):
            raise ValueError
    except (ValueError, TypeError):
        return jsonify(error="Invalid pricing choices"), 400
    try:
        return jsonify(price_quote(people, photo_count, pet_count, complexity))
    except ValueError:
        current_app.logger.exception("Special Gems price configuration is invalid")
        return jsonify(error="Special Gems pricing is temporarily unavailable"), 503


@gems.post("/api/gems/previews")
def previews():
    if not enabled():
        return jsonify(error="Special Gems unavailable"), 404
    files = request.files.getlist("photos")
    theme = request.form.get("theme", "")
    instruction = request.form.get("instruction", "").strip()
    if theme not in THEMES and theme != "custom":
        return jsonify(error="Choose a Christmas scene"), 400
    if not 1 <= len(files) <= 4:
        return jsonify(error="Upload 1 to 4 photographs"), 400
    if len(instruction) > 1000:
        return jsonify(error="Creative instruction must be 1000 characters or less"), 400
    labels = request.form.getlist("labels")
    if len(labels) != len(files) or any(not label.strip() or len(label) > 100 for label in labels):
        return jsonify(error="Provide one subject description per photograph (up to 100 characters)"), 400
    try:
        people = int(request.form.get("people_count", "1"))
        pet_count = int(request.form.get("pet_count", "0"))
        complexity = request.form.get("complexity", "standard")
        if not 1 <= people <= 20 or not 0 <= pet_count <= 20 or complexity not in ("standard", "detailed", "bespoke"):
            raise ValueError
    except ValueError:
        return jsonify(error="Invalid pricing choices"), 400
    if theme == "custom" and not instruction:
        return jsonify(error="Describe your custom Christmas scene"), 400
    try:
        session_price = price_quote(people, len(files), pet_count, complexity)
    except ValueError:
        current_app.logger.exception("Special Gems price configuration is invalid")
        return jsonify(error="Special Gems pricing is temporarily unavailable"), 503
    images = []
    originals = []
    for file in files:
        raw = file.read(5 * 1024 * 1024 + 1)
        if len(raw) > 5 * 1024 * 1024:
            return jsonify(error="Each photograph must be 5 MB or less"), 400
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                image = Image.open(io.BytesIO(raw))
                image.verify()
                image = Image.open(io.BytesIO(raw)).convert("RGB")
                image.thumbnail((1536, 1536))
            buf = io.BytesIO()
            image.save(buf, "JPEG", quality=88)
            images.append(buf.getvalue())
            originals.append((raw, file.mimetype or "application/octet-stream"))
        except Exception:
            return jsonify(error="Invalid photograph"), 400

    now = datetime.now(timezone.utc)
    customer = customer_key()
    try:
        limit = setting_int("GEMS_DAILY_GENERATION_LIMIT_PER_CUSTOMER", 3)
    except ValueError:
        current_app.logger.exception("Special Gems generation limit configuration is invalid")
        return jsonify(error="Special Gems generation is temporarily unavailable"), 503
    try:
        if not reserve_customer_attempt(customer, limit, now):
            return jsonify(error="Daily artwork limit reached. Please try again tomorrow."), 429
    except Exception:
        current_app.logger.exception("Special Gems generation quota could not be checked")
        return jsonify(error="Artwork generation is temporarily unavailable"), 503

    base, first_scene, second_scene = THEMES.get(theme, ("", "", ""))
    manifest = "\n".join(f"Reference {i}: {label}" for i, label in enumerate(labels, 1))

    if pet_count > 0:
        subject_rule = (
            f"Include exactly {people} {'person' if people == 1 else 'people'} "
            f"and {pet_count} {'pet' if pet_count == 1 else 'pets'} from the reference photos. "
            "Preserve each pet's exact species, breed, size, face, coat colours, and markings."
        )
    else:
        subject_rule = (
            f"Include ONLY the exact {people} {'person' if people == 1 else 'people'} "
            "from the reference photos. Do NOT include any animals, pets, livestock, or extra people."
        )

    prompt = (
        "Compose a realistic Christmas holiday photograph placing the specified foreground "
        "subjects into a new festive scene. "
        f"{subject_rule} "
        "STRICT IDENTITY LOCK: Keep each person's exact face, facial proportions, ethnic traits, "
        "skin tone, actual age (do not make anyone look younger or older), natural body build, "
        "hair, and eyewear/glasses exactly as shown in their reference photo. "
        "Completely discard all original backgrounds, distant animals, people, fences, buildings, "
        "and unrelated objects from the reference photos. "
        "Match lighting, shadows, scale, and perspective naturally to the new scene. "
        "Full-bleed composition filling the entire frame edge to edge (no white borders or empty bottom band). "
        "Keep the lower foreground uncluttered and slightly darker for optional text overlay. "
        "No text, letters, numbers, logos, or watermarks inside the image.\n"
        f"Setting: {base or 'Festive winter Christmas setting.'}\n"
        f"Subjects:\n{manifest}\n"
        f"Pose / Action: {instruction or 'Natural, warm holiday pose.'}"
    )
    model = os.getenv("GEMINI_IMAGE_MODEL", MODELS[0])
    if model not in MODELS:
        return jsonify(error="GEMINI_IMAGE_MODEL must be a supported image model"), 503
    image_cost = os.getenv("GEMINI_IMAGE_ESTIMATED_COST_GBP")
    try:
        cost_per_image = Decimal(image_cost) if image_cost is not None else None
        if cost_per_image is not None and (not cost_per_image.is_finite() or cost_per_image < 0):
            raise ValueError
    except InvalidOperation:
        return jsonify(error="GEMINI_IMAGE_ESTIMATED_COST_GBP must be a non-negative decimal GBP amount"), 503
    except ValueError:
        return jsonify(error="GEMINI_IMAGE_ESTIMATED_COST_GBP must be a non-negative decimal GBP amount"), 503
    token = secrets.token_urlsafe(32)
    expires_at = now + timedelta(seconds=SESSION_TTL)
    session_document = None
    try:
        db = firestore_client()
        session_document = session_ref(db, token)
        session_document.set({
            "created_at": now,
            "expires_at": expires_at,
            "status": "generating",
            "payment_status": "unpaid",
            "headline": "Merry Christmas",
            "subtext": "",
            "selected": "v1",
            "price": session_price,
            "people": people,
            "photo_count": len(files),
            "pets": pet_count,
            "complexity": complexity,
            "model": model,
            "original_objects": [],
            "generated_objects": {},
        })
        original_objects = []
        for index, (raw, content_type) in enumerate(originals, 1):
            object_name = f"special-gems/{token}/originals/{index}"
            upload_private_image(object_name, raw, content_type)
            original_objects.append(object_name)
        update_document(session_document, {"original_objects": original_objects})

        client = genai.Client(
            enterprise=True,
            project=os.environ["GOOGLE_CLOUD_PROJECT"],
            location=os.getenv("GOOGLE_CLOUD_LOCATION", "global"),
        )
        generated_objects = {}
        model_usage = []
        for variant, scene in (("v1", first_scene or instruction), ("v2", second_scene or f"{instruction}; a distinctly different cinematic composition")):
            parts = [f"{prompt}\nComposition: {scene}"] + [
                types.Part.from_bytes(data=image, mime_type="image/jpeg") for image in images
            ]
            result = client.models.generate_content(
                model=model,
                contents=parts,
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE"],
                    temperature=0.25,
                    image_config=types.ImageConfig(aspect_ratio="3:4", image_size="1K"),
                ),
            )
            blob = next(
                (
                    part.inline_data.data
                    for candidate in (result.candidates or [])
                    for part in (candidate.content.parts if candidate.content else [])
                    if part.inline_data
                ),
                None,
            )
            if not blob:
                raise ValueError("Image model returned no artwork")
            artwork = Image.open(io.BytesIO(blob)).convert("RGB")
            output = io.BytesIO()
            artwork.save(output, "JPEG", quality=90)
            object_name = f"special-gems/{token}/generated/{variant}.jpg"
            upload_private_image(object_name, output.getvalue(), "image/jpeg")
            generated_objects[variant] = object_name
            usage = getattr(result, "usage_metadata", None)
            model_usage.append(str(usage) if usage else None)
            current_app.logger.info(
                "special_gems_model_usage model=%s variant=%s usage=%s estimated_cost_gbp=%s",
                model,
                variant,
                usage,
                os.getenv("GEMINI_IMAGE_ESTIMATED_COST_GBP", "not-configured"),
            )
        estimated_cost = format(cost_per_image * len(generated_objects), "f") if cost_per_image is not None else None
        update_document(session_document, {
            "status": "previews",
            "generated_objects": generated_objects,
            "model_usage": model_usage,
            "estimated_cost_gbp": estimated_cost,
        })
        return jsonify(
            session_id=token,
            variants={v: f"/api/gems/preview/{token}/{v}" for v in generated_objects},
            price=session_price,
            model=model,
            estimated_cost_gbp=estimated_cost,
        )
    except Exception:
        if session_document is not None:
            try:
                session_document.update({"status": "failed"})
            except Exception:
                current_app.logger.exception("Failed to persist Special Gems generation failure status")
        current_app.logger.exception("Special Gems artwork generation failed")
        return jsonify(error="Image generation unavailable; check Cloud Run logs"), 503


@gems.post("/api/gems/update")
def update():
    if not enabled():
        return jsonify(error="Special Gems unavailable"), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON"), 400
    token = data.get("session_id", "")
    session = get_session(token)
    if not session:
        return jsonify(error="Session expired"), 404
    variant = data.get("selected_variant", session["selected"])
    if variant not in ("v1", "v2"):
        return jsonify(error="Invalid variation"), 400
    values = {}
    for key, limit in (("headline", 75), ("subtext", 75)):
        value = data.get(key, session[key])
        if not isinstance(value, str) or len(value) > limit:
            return jsonify(error="Greeting must be 75 characters or less"), 400
        values[key] = value.strip()
    values["selected"] = variant
    db = firestore_client()
    ref = session_ref(db, token)

    def save_greeting(transaction):
        snapshot = ref.get(transaction=transaction)
        current = snapshot.to_dict() if snapshot.exists else None
        if not current or current.get("status") != "previews":
            return False
        transaction.update(ref, values)
        return True

    try:
        saved = run_transaction(db, save_greeting)
    except Exception:
        current_app.logger.exception("Special Gems greeting could not be saved")
        return jsonify(error="Could not save greeting. Please try again."), 503
    if not saved:
        return jsonify(error="Artwork is locked while payment is in progress"), 409
    return jsonify(preview_url=f"/api/gems/preview/{token}/{variant}?t={int(time.time())}")


@gems.get("/api/gems/preview/<token>/<variant>")
def preview(token, variant):
    if not enabled():
        return jsonify(error="Special Gems unavailable"), 404
    session = get_session(token)
    if not session or variant not in session["generated_objects"]:
        return jsonify(error="Preview not found"), 404
    return send_file(
        io.BytesIO(compose(
            Image.open(io.BytesIO(download_private_image(session["generated_objects"][variant]))),
            session["headline"],
            session["subtext"],
            True,
        )),
        mimetype="image/jpeg",
        max_age=0,
    )


@gems.get("/api/gems/session/<token>")
def session_details(token):
    if not enabled():
        return jsonify(error="Special Gems unavailable"), 404
    session = get_session(token)
    if not session:
        return jsonify(error="Session expired"), 404
    result = {
        "variants": {v: f"/api/gems/preview/{token}/{v}" for v in session["generated_objects"]},
        "price": session["price"],
        "selected_variant": session["selected"],
        "headline": session["headline"],
        "subtext": session["subtext"],
        "model": session["model"],
    }
    if session.get("payment_status") == "paid":
        expires_at = session.get("download_expires_at")
        download_token = session.get("download_token")
        if not expires_at or expires_at.timestamp() <= time.time():
            try:
                download_token = refresh_download_token(token)
            except Exception:
                current_app.logger.exception("Special Gems download link could not be refreshed")
                return jsonify(error="Paid artwork delivery is temporarily unavailable"), 503
        if download_token:
            result["download_url"] = f"/api/gems/download/{token}/{download_token}"
    return jsonify(result)


def refresh_download_token(session_id):
    db = firestore_client()
    session_document = session_ref(db, session_id)
    token = secrets.token_urlsafe(32)
    paid_at = datetime.now(timezone.utc)
    expires_at = paid_at + timedelta(minutes=15)

    def refresh(transaction):
        snapshot = session_document.get(transaction=transaction)
        session = snapshot.to_dict() if snapshot.exists else None
        if not session or session.get("payment_status") != "paid":
            return None
        order_document = order_ref(db, session["order_id"])
        order_snapshot = order_document.get(transaction=transaction)
        order = order_snapshot.to_dict() if order_snapshot.exists else None
        if not order or order.get("status") != "paid":
            return None
        transaction.update(session_document, {
            "download_token": token,
            "download_expires_at": expires_at,
        })
        return token

    return run_transaction(db, refresh)


@gems.post("/api/gems/paypal/create-order")
def create_order():
    if not enabled():
        return jsonify(error="Special Gems unavailable"), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON"), 400
    token = data.get("session_id", "")
    session = get_session(token)
    if not session:
        return jsonify(error="Session expired"), 404
    if session.get("order_id") or session.get("payment_status") != "unpaid":
        return jsonify(error="Payment has already been started for this artwork"), 409
    price = session["price"]
    amount = f"{price['total_pence'] // 100}.{price['total_pence'] % 100:02d}"
    db = firestore_client()
    session_document = session_ref(db, token)

    def reserve_request_id(transaction):
        snapshot = session_document.get(transaction=transaction)
        current = snapshot.to_dict() if snapshot.exists else None
        if not current or current.get("status") != "previews":
            return None
        request_id = current.get("paypal_create_request_id") or f"GEMS-{secrets.token_hex(16)}"
        transaction.update(session_document, {"paypal_create_request_id": request_id})
        return request_id

    try:
        request_id = run_transaction(db, reserve_request_id)
        if not request_id:
            return jsonify(error="Artwork is no longer available for checkout"), 409
        public_url = os.getenv(
            "SPECIAL_GEMS_PUBLIC_URL",
            "https://sortedlate-git-325552691252.europe-west1.run.app",
        ).rstrip("/")
        result = paypal_api(
            "/v2/checkout/orders",
            {
                "intent": "CAPTURE",
                "purchase_units": [{
                    "description": "SortedLate Special Gems Christmas artwork",
                    "custom_id": token,
                    "amount": {"currency_code": "GBP", "value": amount},
                }],
                "application_context": {
                    "brand_name": "SortedLate Special Gems",
                    "user_action": "PAY_NOW",
                    "return_url": public_url + f"/special-gems?session_id={urllib.parse.quote(token)}",
                    "cancel_url": public_url + f"/special-gems?cancelled=1&session_id={urllib.parse.quote(token)}",
                },
            },
            request_id=request_id,
        )
        approval = next((link["href"] for link in result.get("links", []) if link.get("rel") == "approve"), None)
        order_id = result.get("id")
        if not isinstance(order_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", order_id) or not approval:
            raise ValueError("PayPal did not return an approval link")
        order_document = order_ref(db, order_id)
        order = {
            "session_id": token,
            "price": price,
            "status": "pending",
            "created_at": datetime.now(timezone.utc),
            "model": session["model"],
            "model_usage": session["model_usage"],
            "estimated_cost_gbp": session.get("estimated_cost_gbp"),
        }
        order_document.set(order)

        def save_order(transaction):
            snapshot = session_document.get(transaction=transaction)
            current = snapshot.to_dict() if snapshot.exists else None
            if not current or current.get("status") != "previews":
                return False
            transaction.update(session_document, {
                "order_id": order_id,
                "status": "pending_payment",
                "payment_status": "pending",
            })
            return True

        if not run_transaction(db, save_order):
            return jsonify(error="Artwork is no longer available for checkout"), 409
        return jsonify(approval_url=approval)
    except Exception:
        current_app.logger.exception("PayPal order creation failed")
        return jsonify(error="PayPal checkout unavailable"), 503


@gems.post("/api/gems/paypal/capture")
def capture_order():
    if not enabled():
        return jsonify(error="Special Gems unavailable"), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON"), 400
    order_id = data.get("order_id", "")
    session_id = data.get("session_id", "")
    if not isinstance(order_id, str) or not isinstance(session_id, str):
        return jsonify(error="Invalid payment order"), 400
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", order_id):
        return jsonify(error="Invalid payment order"), 400
    db = firestore_client()
    order_document = order_ref(db, order_id)
    order = get_document(order_document)
    session = get_session(session_id)
    if (
        not order
        or order["session_id"] != session_id
        or not session
        or session.get("order_id") != order_id
    ):
        return jsonify(error="Payment order not found"), 404
    if order["status"] == "paid":
        if session.get("download_expires_at").timestamp() <= time.time():
            return jsonify(error="The download link has expired"), 410
        return jsonify(download_url=f"/api/gems/download/{session_id}/{session['download_token']}")
    try:
        def reserve_capture(transaction):
            snapshot = order_document.get(transaction=transaction)
            current = snapshot.to_dict() if snapshot.exists else None
            if not current or current.get("status") != "pending":
                return None
            request_id = current.get("capture_request_id") or f"GEMS-CAP-{secrets.token_hex(16)}"
            transaction.update(order_document, {"capture_request_id": request_id})
            return request_id

        capture_request_id = run_transaction(db, reserve_capture)
        if not capture_request_id:
            return jsonify(error="Payment order is not ready for capture"), 409
        result = paypal_api(
            f"/v2/checkout/orders/{urllib.parse.quote(order_id)}/capture",
            {},
            request_id=capture_request_id,
        )
        unit = result["purchase_units"][0]
        capture = unit["payments"]["captures"][0]
        expected = order["price"]["total_pence"]
        amount = capture["amount"]
        try:
            actual_amount = Decimal(amount["value"]) * 100
            actual_pence = (
                int(actual_amount)
                if actual_amount.is_finite() and actual_amount == actual_amount.to_integral_value()
                else -1
            )
        except (InvalidOperation, TypeError, ValueError):
            actual_pence = -1
        if (
            result.get("id") != order_id
            or result.get("status") != "COMPLETED"
            or unit.get("custom_id") not in (None, session_id)
            or amount.get("currency_code") != "GBP"
            or actual_pence != expected
            or capture.get("status") != "COMPLETED"
        ):
            current_app.logger.error("PayPal capture validation failed order_id=%s", order_id)
            return jsonify(error="Payment could not be verified"), 402
        download_token = secrets.token_urlsafe(32)
        paid_at = datetime.now(timezone.utc)
        download_expires_at = paid_at + timedelta(minutes=15)
        session_document = session_ref(db, session_id)

        def record_payment(transaction):
            order_snapshot = order_document.get(transaction=transaction)
            session_snapshot = session_document.get(transaction=transaction)
            current_order = order_snapshot.to_dict() if order_snapshot.exists else None
            current_session = session_snapshot.to_dict() if session_snapshot.exists else None
            if not current_order or not current_session:
                return None
            if current_order.get("status") == "paid":
                return current_session.get("download_token")
            if current_order.get("session_id") != session_id or current_session.get("order_id") != order_id:
                return None
            transaction.update(order_document, {
                "status": "paid",
                "payment_status": "paid",
                "capture_id": capture.get("id"),
                "paid_at": paid_at,
            })
            transaction.update(session_document, {
                "status": "paid",
                "payment_status": "paid",
                "payment_capture_id": capture.get("id"),
                "paid_at": paid_at,
                "download_token": download_token,
                "download_expires_at": download_expires_at,
            })
            return download_token

        issued_token = run_transaction(db, record_payment)
        if not issued_token:
            current_app.logger.error("Verified PayPal payment could not be durably recorded order_id=%s", order_id)
            return jsonify(error="Payment was received but delivery is pending. Contact support before retrying."), 503
        logging.getLogger(__name__).info(
            "special_gems_order_paid order_id=%s capture_id=%s model=%s model_usage=%s variants=2 estimated_cost_gbp=%s",
            order_id,
            capture.get("id"),
            order["model"],
            order["model_usage"],
            order.get("estimated_cost_gbp") or "not-configured",
        )
        return jsonify(download_url=f"/api/gems/download/{session_id}/{issued_token}")
    except Exception:
        current_app.logger.exception("PayPal payment verification failed")
        return jsonify(error="Payment verification unavailable; contact support before retrying"), 503


@gems.get("/api/gems/download/<token>/<download_token>")
def download(token, download_token):
    if not enabled():
        return jsonify(error="Special Gems unavailable"), 404
    session = get_session(token)
    expected = session.get("download_token") if session else None
    if (
        not expected
        or session.get("payment_status") != "paid"
        or session.get("download_expires_at").timestamp() <= time.time()
        or not secrets.compare_digest(expected, download_token)
    ):
        return jsonify(error="Paid artwork not found"), 404
    object_name = session["generated_objects"].get(session["selected"])
    if not object_name:
        return jsonify(error="Paid artwork not found"), 404
    image = compose(
        Image.open(io.BytesIO(download_private_image(object_name))),
        session["headline"],
        session["subtext"],
    )
    return send_file(
        io.BytesIO(image),
        mimetype="image/jpeg",
        as_attachment=True,
        download_name="sortedlate-christmas-artwork.jpg",
        max_age=0,
    )
