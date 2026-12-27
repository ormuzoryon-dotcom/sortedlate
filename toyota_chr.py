import os
import re
import secrets
import urllib.parse
import urllib.request
from decimal import Decimal
import stripe
from flask import Blueprint, jsonify, request, send_from_directory
from special_gems import paypal_api

chr_bp = Blueprint("toyota_chr", __name__)

BASE_PRICE_GBP = Decimal("12.00")
EXTRA_MILE_GBP = Decimal("2.00")
ALLOWED_IMAGES = {
    "rear": "toyota_chr_rear_blurred.png",
    "night": "toyota_chr_night_blurred.png",
    "carpark": "toyota_chr_carpark_blurred.png",
}


def _get_stripe():
    key = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
    if not key:
        raise RuntimeError("STRIPE_SECRET_KEY is not configured")
    stripe.api_key = key
    return stripe


def public_base_url():
    proto = request.headers.get("X-Forwarded-Proto", "https").split(",")[0].strip()
    return f"{proto}://{request.host}".rstrip("/")


def is_valid_order_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value))


def send_booking_alert(order_id, capture_id, amount, currency, pickup, dropoff, item):
    alert_url = os.getenv("CHR_ALERT_URL", "").strip()
    if not alert_url:
        return
    body = (
        f"PAID: £{amount} {currency}\n"
        f"Route: {pickup} -> {dropoff}\n"
        f"Item: {item}\n"
        f"Order: {order_id}\n"
        f"Capture: {capture_id}"
    ).encode("utf-8")
    req = urllib.request.Request(
        alert_url,
        data=body,
        headers={
            "Title": f"New N8 Drop: £{amount} ({pickup} -> {dropoff})",
            "Priority": "high",
            "Tags": "car,moneybag",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8):
        pass


@chr_bp.get("/toyota-chr")
def chr_page():
    return send_from_directory(".", "toyota-chr.html")


@chr_bp.get("/toyota-chr/img/<name>")
def chr_image(name):
    filename = ALLOWED_IMAGES.get(name)
    if not filename or not os.path.exists(filename):
        return jsonify(error="Image not found"), 404
    return send_from_directory(".", filename)


@chr_bp.post("/api/chr/create-stripe-session")
def chr_create_stripe_session():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON"), 400

    pickup = str(data.get("pickup", "")).strip()[:20]
    dropoff = str(data.get("dropoff", "")).strip()[:20]
    item = str(data.get("item", "")).strip()[:120]
    if not pickup or not dropoff or not item:
        return jsonify(error="Pickup postcode, dropoff postcode, and item are required."), 400

    try:
        extra_miles = int(data.get("extra_miles", 0))
        if extra_miles < 0 or extra_miles > 25:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify(error="Extra miles must be between 0 and 25."), 400

    total = BASE_PRICE_GBP + (EXTRA_MILE_GBP * extra_miles)
    amount_pence = int(total * 100)
    booking_ref = f"CHR-{secrets.token_hex(4).upper()}"

    base_url = str(data.get("return_base") or public_base_url()).rstrip("/")
    if not (base_url.endswith(".run.app") or base_url.endswith("sortedlate.com")):
        base_url = "https://sortedlate-git-2mptmvd3qa-ew.a.run.app"

    try:
        s = _get_stripe()
        session = s.checkout.Session.create(
            mode="payment",
            line_items=[{
                "price_data": {
                    "currency": "gbp",
                    "unit_amount": amount_pence,
                    "product_data": {
                        "name": f"Urgent Local Drop ({pickup} -> {dropoff})",
                        "description": f"{item} · Light goods only · Curbside-to-curbside",
                    },
                },
                "quantity": 1,
            }],
            metadata={
                "booking_ref": booking_ref,
                "pickup": pickup,
                "dropoff": dropoff,
                "item": item,
                "extra_miles": str(extra_miles),
            },
            success_url=f"{base_url}/toyota-chr?stripe_session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{base_url}/toyota-chr?cancelled=1&ref={booking_ref}",
        )
        return jsonify(checkout_url=session.url, session_id=session.id, booking_ref=booking_ref)
    except Exception:
        return jsonify(error="Stripe checkout unavailable. Check Cloud Run logs."), 503


@chr_bp.post("/api/chr/verify-stripe")
def chr_verify_stripe():
    data = request.get_json(silent=True) or {}
    session_id = str(data.get("session_id", "")).strip()
    if not session_id or not is_valid_order_id(session_id):
        return jsonify(error="Invalid session_id"), 400

    try:
        s = _get_stripe()
        session = s.checkout.Session.retrieve(session_id)
        if session.payment_status != "paid":
            return jsonify(error="Payment not completed yet."), 402

        meta = session.metadata or {}
        pickup = meta.get("pickup", "Not provided")
        dropoff = meta.get("dropoff", "Not provided")
        item = meta.get("item", "Not provided")
        amount = f"{(session.amount_total or 0) / 100:.2f}"
        currency = (session.currency or "gbp").upper()
        capture_id = session.payment_intent or session.id

        try:
            send_booking_alert(session.id, capture_id, amount, currency, pickup, dropoff, item)
        except Exception:
            pass

        return jsonify(
            status="COMPLETED",
            order_id=session.id,
            capture_id=capture_id,
            amount=amount,
            currency=currency,
        )
    except Exception:
        return jsonify(error="Could not verify Stripe payment. Check Cloud Run logs."), 503


@chr_bp.post("/api/chr/create-order")
def chr_create_order():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON"), 400

    pickup = str(data.get("pickup", "")).strip()[:20]
    dropoff = str(data.get("dropoff", "")).strip()[:20]
    item = str(data.get("item", "")).strip()[:120]
    if not pickup or not dropoff or not item:
        return jsonify(error="Pickup postcode, dropoff postcode, and item are required."), 400

    try:
        extra_miles = int(data.get("extra_miles", 0))
        if extra_miles < 0 or extra_miles > 25:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify(error="Extra miles must be between 0 and 25."), 400

    total = BASE_PRICE_GBP + (EXTRA_MILE_GBP * extra_miles)
    amount = f"{total:.2f}"
    base_url = public_base_url()
    booking_ref = f"CHR-{secrets.token_hex(4).upper()}"

    query = urllib.parse.urlencode({
        "ref": booking_ref,
        "pickup": pickup,
        "dropoff": dropoff,
        "item": item,
    })

    try:
        result = paypal_api(
            "/v2/checkout/orders",
            {
                "intent": "CAPTURE",
                "purchase_units": [{
                    "description": f"SortedLate N8 Run ({pickup} to {dropoff}): {item[:60]}",
                    "custom_id": booking_ref,
                    "amount": {"currency_code": "GBP", "value": amount},
                }],
                "application_context": {
                    "brand_name": "SortedLate N8 Urgent Drop",
                    "user_action": "PAY_NOW",
                    "return_url": f"{base_url}/toyota-chr?{query}",
                    "cancel_url": f"{base_url}/toyota-chr?cancelled=1&ref={booking_ref}",
                },
            },
            request_id=booking_ref,
        )
        order_id = result.get("id")
        approve_url = next(
            (link["href"] for link in result.get("links", []) if link.get("rel") == "approve"),
            None,
        )
        if not is_valid_order_id(order_id) or not approve_url:
            raise ValueError("PayPal did not return an approval link")
        return jsonify(order_id=order_id, approve_url=approve_url, booking_ref=booking_ref, amount=amount)
    except Exception:
        return jsonify(error="PayPal checkout unavailable. Check Cloud Run logs."), 503


@chr_bp.post("/api/chr/capture")
def chr_capture():
    data = request.get_json(silent=True) or {}
    order_id = data.get("order_id", "")
    if not is_valid_order_id(order_id):
        return jsonify(error="Invalid order ID"), 400

    pickup = str(data.get("pickup", "Not provided")).strip()[:20]
    dropoff = str(data.get("dropoff", "Not provided")).strip()[:20]
    item = str(data.get("item", "Not provided")).strip()[:120]

    try:
        result = paypal_api(f"/v2/checkout/orders/{order_id}/capture", {})
        status = result.get("status")
        if status != "COMPLETED":
            return jsonify(error=f"Payment status is {status or 'unknown'}"), 402
        unit = (result.get("purchase_units") or [{}])[0]
        capture = ((unit.get("payments") or {}).get("captures") or [{}])[0]
        amount = (capture.get("amount") or {}).get("value")
        currency = (capture.get("amount") or {}).get("currency_code", "GBP")
        capture_id = capture.get("id")

        try:
            send_booking_alert(order_id, capture_id, amount, currency, pickup, dropoff, item)
        except Exception:
            pass

        return jsonify(
            status="COMPLETED",
            order_id=order_id,
            capture_id=capture_id,
            amount=amount,
            currency=currency,
        )
    except Exception:
        return jsonify(error="Could not capture PayPal payment. Check Cloud Run logs."), 503

