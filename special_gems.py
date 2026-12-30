
from concurrent.futures import ThreadPoolExecutor
import base64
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

from flask import Blueprint, current_app, jsonify, request, send_file, send_from_directory
from google.cloud import firestore, storage
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont
from werkzeug.exceptions import HTTPException

gems = Blueprint("gems", __name__)

THEMES = {
    "victorian_christmas": (
        "A refined Victorian Christmas portrait in a candlelit London parlour with rich period woodwork and evergreen garlands.",
        "Formal portrait beside a candlelit Christmas tree with warm golden rim lighting.",
        "Standing together beside a classic Victorian carriage under gentle falling snow at twilight.",
    ),
    "winter_wonderland": (
        "Photorealistic winter holiday portrait in a softly snowing evergreen garden at dusk with warm golden lighting.",
        "Lantern-lit evergreen pathway at twilight with gentle falling snow and warm bokeh lights.",
        "Warmly lit wooden porch framed by evergreen garlands, glowing lanterns, and soft snow outside.",
    ),
    "christmas_pets": (
        "Heartwarming Christmas portrait with the family pets featured prominently and their exact markings preserved.",
        "Gathered beside a warmly lit decorated Christmas tree and wrapped presents.",
        "Gathered beside a festive wooden sleigh and crackling stone fireplace.",
    ),
    "christmas_blockbuster": (
        "Cinematic Christmas feature-film poster artwork with dramatic festive lighting, strictly no typography or titles.",
        "Heroic snowy rooftop winter adventure overlooking twinkling city lights.",
        "Warm, joyful snowy-street festive comedy scene with glowing shop windows.",
    ),
}

COMPLEXITY_DIRECTIVES = {
    "standard": "Classic, clean holiday portrait composition with balanced natural lighting and an uncluttered background.",
    "detailed": "Richly detailed festive environment with layered seasonal decor, warm practical lights, shallow depth of field, and finely textured winter wardrobe.",
    "bespoke": "Editorial, bespoke fine-art holiday staging with cinematic lighting, intricate custom seasonal styling, and art-directed composition.",
}

MODELS = ("gemini-3-pro-image", "gemini-3.1-flash-image")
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
        active = [ts for ts in attempts if (now - ts).total_seconds() < 86400]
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


def release_customer_attempt(customer, attempt_ts):
    db = firestore_client()
    ref = db.collection("special_gems_customers").document(customer)

    def release(transaction):
        snapshot = ref.get(transaction=transaction)
        if not snapshot.exists:
            return
        attempts = snapshot.to_dict().get("attempts", [])
        removed = False
        remaining = []
        for ts in attempts:
            if not removed and abs((ts - attempt_ts).total_seconds()) < 1:
                removed = True
                continue
            remaining.append(ts)
        if removed:
            transaction.update(ref, {"attempts": remaining})

    try:
        run_transaction(db, release)
    except Exception:
        current_app.logger.exception("Could not refund failed customer attempt")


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
    line_items = [("Two personalised AI previews & one finished download", base)]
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
                "bespoke": "Bespoke art direction",
            }[name]
            line_items.append((f"{label} x {count}", amount))
    return {
        "currency": "GBP",
        "total_pence": sum(amount for _, amount in line_items),
        "line_items": [{"label": label, "amount_pence": amount} for label, amount in line_items],
    }


def _load_font(size, bold=False):
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def compose(master, headline, subtext, watermark=False):
    image = master.copy().convert("RGBA")
    w, h = image.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Subtle bottom gradient scrim when text is present so copy stays legible
    if headline or subtext:
        scrim_top = int(h * 0.72)
        scrim_height = max(1, h - scrim_top)
        for y in range(scrim_top, h):
            alpha = int(165 * ((y - scrim_top) / scrim_height) ** 1.4)
            draw.line([(0, y), (w, y)], fill=(12, 18, 28, alpha))

    headline_font = _load_font(max(22, h // 26), bold=True)
    subtext_font = _load_font(max(16, h // 40), bold=False)

    if headline:
        box = draw.textbbox((0, 0), headline, font=headline_font)
        x = max(16, (w - (box[2] - box[0])) // 2)
        y = int(h * 0.82)
        draw.text(
            (x, y),
            headline,
            font=headline_font,
            fill=(255, 250, 240, 255),
            stroke_width=2,
            stroke_fill=(15, 20, 30, 210),
        )

    if subtext:
        box = draw.textbbox((0, 0), subtext, font=subtext_font)
        x = max(16, (w - (box[2] - box[0])) // 2)
        y = int(h * 0.895)
        draw.text(
            (x, y),
            subtext,
            font=subtext_font,
            fill=(242, 224, 186, 255),
            stroke_width=2,
            stroke_fill=(15, 20, 30, 200),
        )

    if watermark:
        wm_font = _load_font(max(18, h // 32), bold=True)
        wm_text = "SORTEDLATE PREVIEW"
        box = draw.textbbox((0, 0), wm_text, font=wm_font)
        x = (w - (box[2] - box[0])) // 2
        y = int(h * 0.48)
        draw.text(
            (x, y),
            wm_text,
            font=wm_font,
            fill=(255, 255, 255, 115),
            stroke_width=1,
            stroke_fill=(20, 20, 20, 95),
        )

    merged = Image.alpha_composite(image, overlay).convert("RGB")
    out = io.BytesIO()
    merged.save(out, "JPEG", quality=92 if not watermark else 84)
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
        if complexity not in COMPLEXITY_DIRECTIVES:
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
        return jsonify(error="Choose a Christmas art direction"), 400
    if not 1 <= len(files) <= 4:
        return jsonify(error="Upload 1 to 4 photographs"), 400
    if len(instruction) > 1000:
        return jsonify(error="Creative instruction must be 1000 characters or less"), 400
    labels = [label.strip() for label in request.form.getlist("labels")]
    if len(labels) != len(files) or any(not label or len(label) > 100 for label in labels):
        return jsonify(error="Provide one subject description per photograph (up to 100 characters)"), 400
    try:
        people = int(request.form.get("people_count", "1"))
        pet_count = int(request.form.get("pet_count", "0"))
        complexity = request.form.get("complexity", "standard")
        if not 1 <= people <= 20 or not 0 <= pet_count <= 20 or complexity not in COMPLEXITY_DIRECTIVES:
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
                with Image.open(io.BytesIO(raw)) as verify_img:
                    verify_img.verify()
                with Image.open(io.BytesIO(raw)) as src_img:
                    rgb = src_img.convert("RGB")
                    rgb.thumbnail((1024, 1024))
                    buf = io.BytesIO()
                    rgb.save(buf, "JPEG", quality=86)
                    images.append(buf.getvalue())
            originals.append((raw, file.mimetype or "application/octet-stream"))
        except Exception:
            return jsonify(error="One of the uploaded files is not a valid JPG, PNG, or WebP photograph"), 400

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
    complexity_note = COMPLEXITY_DIRECTIVES[complexity]

    if pet_count > 0:
        subject_rule = (
            f"Include exactly {people} {'person' if people == 1 else 'people'} "
            f"and {pet_count} {'pet' if pet_count == 1 else 'pets'} from the attached reference photos. "
            "Preserve each pet's exact species, breed, size, face, coat colours, and markings. "
            "Do NOT add any extra animals or livestock."
        )
    else:
        subject_rule = (
            f"Include ONLY the exact {people} {'person' if people == 1 else 'people'} "
            "from the attached reference photos. Strictly NO animals, pets, dogs, cats, cows, livestock, or extra people."
        )

    prompt = (
        "Compose a realistic Christmas holiday portrait placing the exact foreground subjects from the "
        "labelled reference photos below into a new festive scene. "
        f"{subject_rule} "
        "NON-NEGOTIABLE IDENTITY LOCK: Preserve each person's exact face, bone structure, ethnic features, "
        "exact skin undertone and complexion (do NOT lighten or shift skin tone), exact natural hair colour "
        "and texture (do NOT make hair blonder or darker), exact real-world age (do NOT make anyone look younger "
        "or airbrushed), natural body build, and any glasses or facial hair exactly as shown in their reference photo. "
        "Discard all original backgrounds, bystanders, fences, buildings, and unrelated objects from the reference photos. "
        "Match lighting, shadows, scale, and camera perspective naturally to the new festive scene. "
        "Full-bleed 3:4 portrait filling the entire frame edge to edge (no white borders, no empty margins). "
        "Keep the lower 20% of the frame uncluttered and gently darker to leave breathing room for a greeting overlay. "
        "Strictly NO text, letters, numbers, logos, or watermarks inside the image.\n"
        f"Setting: {base or 'Festive Christmas setting matching the custom instruction.'}\n"
        f"Detail Level: {complexity_note}\n"
        f"Pose / Action: {instruction or 'Natural, warm holiday pose looking toward the camera.'}"
    )

    model = os.getenv("GEMINI_IMAGE_MODEL", MODELS[0])
    if model not in MODELS:
        release_customer_attempt(customer, now)
        return jsonify(error="GEMINI_IMAGE_MODEL must be a supported image model"), 503

    image_cost = os.getenv("GEMINI_IMAGE_ESTIMATED_COST_GBP")
    try:
        cost_per_image = Decimal(image_cost) if image_cost is not None else None
        if cost_per_image is not None and (not cost_per_image.is_finite() or cost_per_image < 0):
            raise ValueError
    except (InvalidOperation, ValueError):
        release_customer_attempt(customer, now)
        return jsonify(error="GEMINI_IMAGE_ESTIMATED_COST_GBP must be a non-negative decimal GBP amount"), 503

    token = secrets.token_urlsafe(32)
    expires_at = now + timedelta(seconds=SESSION_TTL)
    session_document = None
    project_id = os.environ["GOOGLE_CLOUD_PROJECT"]
    location = os.getenv("GOOGLE_CLOUD_LOCATION", "global")
    logger = current_app.logger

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
        originals.clear()  # Release raw upload bytes before model calls
        update_document(session_document, {"original_objects": original_objects})

        variants_spec = (
            ("v1", first_scene or instruction),
            ("v2", second_scene or f"{instruction}; a distinctly different framing and lighting composition"),
        )

        def generate_variant(variant, scene):
            client = genai.Client(enterprise=True, project=project_id, location=location)
            parts = [
                f"{prompt}\nComposition: {scene}\n\n"
                "Labelled reference photographs (bind each subject strictly to their corresponding photo):"
            ]
            for idx, (img_bytes, label) in enumerate(zip(images, labels), 1):
                parts.append(f"Reference Photo {idx} — Subject: {label}")
                parts.append(types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"))

            result = client.models.generate_content(
                model=model,
                contents=parts,
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE"],
                    temperature=0.2,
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
                raise ValueError(f"Image model returned no artwork for {variant}")

            with Image.open(io.BytesIO(blob)) as raw_art:
                output = io.BytesIO()
                raw_art.convert("RGB").save(output, "JPEG", quality=90)
                jpeg_bytes = output.getvalue()

            object_name = f"special-gems/{token}/generated/{variant}.jpg"
            upload_private_image(object_name, jpeg_bytes, "image/jpeg")
            usage = getattr(result, "usage_metadata", None)
            logger.info(
                "special_gems_model_usage model=%s variant=%s usage=%s estimated_cost_gbp=%s",
                model,
                variant,
                usage,
                os.getenv("GEMINI_IMAGE_ESTIMATED_COST_GBP", "not-configured"),
            )
            return variant, object_name, str(usage) if usage else None

        generated_objects = {}
        model_usage = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(generate_variant, v, s) for v, s in variants_spec]
            for future in futures:
                variant, object_name, usage_str = future.result()
                generated_objects[variant] = object_name
                model_usage.append(usage_str)

        estimated_cost = format(cost_per_image * len(generated_objects), "f") if cost_per_image is not None else None
        update_document(session_document, {
            "status": "previews",
            "generated_objects": generated_objects,
            "model_usage": model_usage,
            "estimated_cost_gbp": estimated_cost,
        })
        return jsonify(
            session_id=token,
            variants={v: f"/api/gems/preview/{token}/{v}" for v in ("v1", "v2")},
            price=session_price,
            model=model,
            estimated_cost_gbp=estimated_cost,
        )
    except Exception:
        release_customer_attempt(customer, now)
        if session_document is not None:
            try:
                session_document.update({"status": "failed"})
            except Exception:
                current_app.logger.exception("Failed to persist Special Gems generation failure status")
        current_app.logger.exception("Special Gems artwork generation failed")
        return jsonify(error="Image generation could not complete. Your daily attempt was not charged—please try again."), 503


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
    return jsonify(preview_url=f"/api/gems/preview/{token}/{variant}?t={int(time.time() * 1000)}")


@gems.get("/api/gems/preview/<token>/<variant>")
def preview(token, variant):
    if not enabled():
        return jsonify(error="Special Gems unavailable"), 404
    session = get_session(token)
    if not session or variant not in session["generated_objects"]:
        return jsonify(error="Preview not found"), 404
    with Image.open(io.BytesIO(download_private_image(session["generated_objects"][variant]))) as master:
        rendered = compose(master, session["headline"], session["subtext"], watermark=True)
    return send_file(io.BytesIO(rendered), mimetype="image/jpeg", max_age=0)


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
    with Image.open(io.BytesIO(download_private_image(object_name))) as master:
        rendered = compose(master, session["headline"], session["subtext"], watermark=False)
    return send_file(
        io.BytesIO(rendered),
        mimetype="image/jpeg",
        as_attachment=True,
        download_name="sortedlate-christmas-artwork.jpg",
        max_age=0,
    )
