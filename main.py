import os, re, json, secrets, base64, logging, hashlib
from io import BytesIO
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_UP
from typing import Any, Literal
import httpx
import qrcode
from qrcode.constants import ERROR_CORRECT_M
from qrcode.image.svg import SvgPathImage
from google.api_core.exceptions import PreconditionFailed
import firebase_admin
from firebase_admin import credentials, auth, firestore, storage
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("pte-web-payments")
PAYHERO_URL = "https://backend.payhero.co.ke/api/v2"
PAYHERO_AUTH_TOKEN = os.getenv("PAYHERO_AUTH_TOKEN", "").strip()
PAYHERO_API_USERNAME = os.getenv("PAYHERO_API_USERNAME", "").strip()
PAYHERO_API_PASSWORD = os.getenv("PAYHERO_API_PASSWORD", "").strip()
PAYHERO_CHANNEL_ID = os.getenv("PAYHERO_CHANNEL_ID", "").strip()
PAYHERO_CREDENTIAL_ID = os.getenv("PAYHERO_CREDENTIAL_ID", "").strip()
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
PUBLIC_SITE_URL = os.getenv("PUBLIC_SITE_URL", "https://primetips.site").rstrip("/")
FIREBASE_STORAGE_BUCKET = os.getenv("FIREBASE_STORAGE_BUCKET", "time-711de.firebasestorage.app").strip()
WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
WHATSAPP_GRAPH_API_VERSION = os.getenv("WHATSAPP_GRAPH_API_VERSION", "").strip()
WHATSAPP_TEMPLATE_NAME = os.getenv("WHATSAPP_TEMPLATE_NAME", "").strip()
WHATSAPP_TEMPLATE_LANGUAGE = os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "en_US").strip()
CRYPTO_PROOF_MAX_BYTES = 5 * 1024 * 1024
PAYMENT_COLLECTION = "web_payment_orders"
PRIVATE_SETTINGS_COLLECTION = "admin_private_settings"
NOTIFICATION_EVENTS = {
    "payhero_paid",
    "crypto_submitted",
    "crypto_approved",
    "crypto_rejected",
    "payment_attention",
    "renewal",
}
DEFAULT_VIP_PACKAGES = [
    {"name": "Daily VIP", "price": 100, "days": 1, "benefits": ["VIP predictions", "24-hour access"], "active": True},
    {"name": "Weekly VIP", "price": 350, "days": 7, "benefits": ["VIP predictions", "7-day access"], "active": True},
    {"name": "Monthly VIP", "price": 999, "days": 30, "benefits": ["VIP predictions", "30-day access"], "active": True, "recommended": True},
    {"name": "Quarterly VIP", "price": 2499, "days": 90, "benefits": ["VIP predictions", "90-day access"], "active": True},
    {"name": "Yearly VIP", "price": 7999, "days": 365, "benefits": ["VIP predictions", "365-day access"], "active": True},
]
DEFAULT_NOTIFICATION_EVENTS = {event: True for event in NOTIFICATION_EVENTS}
CORS_ORIGINS = [x.strip() for x in os.getenv(
    "CORS_ORIGINS",
    "https://primetips.site,https://www.primetips.site",
).split(",") if x.strip()]

if not firebase_admin._apps:
    raw = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        raise RuntimeError("FIREBASE_SERVICE_ACCOUNT_JSON is required")
    try:
        service_account = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("FIREBASE_SERVICE_ACCOUNT_JSON must be valid JSON") from exc
    firebase_admin.initialize_app(
        credentials.Certificate(service_account),
        {"storageBucket": FIREBASE_STORAGE_BUCKET},
    )
db = firestore.client()
app = FastAPI(title="PRIME TIPS EMPIRE Website Payments", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_credentials=False, allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["Authorization", "Content-Type"])

class CheckoutRequest(BaseModel):
    plan: str = Field(min_length=1, max_length=60)
    phone: str = Field(min_length=9, max_length=16)

class CryptoIntentRequest(BaseModel):
    plan: str = Field(min_length=1, max_length=60)
    currency_id: str = Field(min_length=1, max_length=80)
    phone: str = Field(default="", max_length=32)

class CryptoPaymentSubmitRequest(BaseModel):
    transaction_hash: str = Field(min_length=16, max_length=256)
    proof_path: str = Field(min_length=1, max_length=500)
    phone: str = Field(default="", max_length=32)

class PaymentDecisionRequest(BaseModel):
    action: Literal["approve", "reject", "request_screenshot", "pending"]
    note: str = Field(default="", max_length=2000)

class VipAccessRequest(BaseModel):
    days: int = Field(gt=0, le=36500)

class WhatsAppSettingsRequest(BaseModel):
    recipient_number: str = Field(min_length=8, max_length=24)
    enabled: bool
    events: dict[str, bool]

class AdminVipSettingsRequest(BaseModel):
    packages: list[dict[str, Any]]
    crypto_currencies: list[dict[str, Any]]

def payhero_headers():
    if PAYHERO_API_USERNAME and PAYHERO_API_PASSWORD and not PAYHERO_AUTH_TOKEN:
        raw = f"{PAYHERO_API_USERNAME}:{PAYHERO_API_PASSWORD}".encode()
        auth_header = "Basic " + base64.b64encode(raw).decode()
    else:
        token = re.sub(r"^(basic|bearer)\s+", "", PAYHERO_AUTH_TOKEN, flags=re.I).strip().strip('"').strip("'")
        auth_header = "Basic " + (base64.b64encode(token.encode()).decode() if ":" in token else token)
    return {"Authorization": auth_header, "Content-Type": "application/json"}

def normalize_phone(value: str):
    p = re.sub(r"[\s+()\-]", "", value)
    if p.startswith("254") and len(p) == 12: p = "0" + p[3:]
    elif len(p) == 9 and p[0] in "17": p = "0" + p
    if not re.fullmatch(r"0[17]\d{8}", p): return None
    return "254" + p[1:]

def verify_user(authorization: str | None):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Please sign in first.")
    try: return auth.verify_id_token(authorization[7:])
    except Exception: raise HTTPException(401, "Your session expired. Please sign in again.")

def verify_admin(authorization: str | None):
    user = verify_user(authorization)
    admin = db.collection("admins").document(user["uid"]).get()
    if not admin.exists or (admin.to_dict() or {}).get("active") is not True:
        raise HTTPException(403, "Administrator access required.")
    return user

def site_settings():
    snapshot = db.collection("settings").document("site").get()
    return snapshot.to_dict() or {}

def configured_packages():
    configured = site_settings().get("packages")
    if not isinstance(configured, list):
        return DEFAULT_VIP_PACKAGES
    legacy_names = {
        str(package.get("name", "")).casefold()
        for package in configured if isinstance(package, dict)
    }
    if legacy_names == {"weekly", "monthly", "quarterly"} and len(configured) == 3:
        return DEFAULT_VIP_PACKAGES
    return configured

def find_package(name: str):
    package = next(
        (
            item for item in configured_packages()
            if isinstance(item, dict)
            and str(item.get("name", "")).casefold() == name.casefold()
        ),
        None,
    )
    if not package or package.get("active", True) is False:
        raise HTTPException(400, "That VIP package is unavailable. Refresh the page and try again.")
    try:
        amount = int(package.get("price", 0))
        days = int(package.get("days", 0))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "Invalid VIP package configuration.") from exc
    if amount < 1 or days < 1 or amount > 1000000 or days > 36500:
        raise HTTPException(400, "Invalid VIP package configuration.")
    return package, amount, days

def as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    if hasattr(value, "to_datetime"):
        converted = value.to_datetime()
        if isinstance(converted, datetime):
            return converted.replace(tzinfo=timezone.utc) if converted.tzinfo is None else converted
    return None

def iso_datetime(value: Any) -> str | None:
    converted = as_datetime(value)
    return converted.isoformat() if converted else None

def positive_decimal(value: Any, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(400, f"Invalid {label} in cryptocurrency configuration.") from exc
    if not result.is_finite() or result <= 0:
        raise HTTPException(400, f"Invalid {label} in cryptocurrency configuration.")
    return result

def normalize_e164(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if not re.fullmatch(r"[1-9]\d{7,14}", digits):
        raise HTTPException(400, "Enter a valid WhatsApp number in international format.")
    return digits

def extend_vip(user_data: dict[str, Any], order: dict[str, Any], reference: str, now: datetime):
    current_until = as_datetime(user_data.get("vipUntil"))
    is_renewal = current_until is not None and current_until > now
    start = current_until if is_renewal and current_until else now
    until = start + timedelta(days=int(order["days"]))
    existing_start = as_datetime(user_data.get("vipSince"))
    vip_since = existing_start if is_renewal and existing_start else start
    user_update = {
        "email": order.get("email", ""),
        "vipSince": vip_since,
        "vipUntil": until,
        "vipPaymentRef": reference,
        "vipPlan": order.get("plan", ""),
    }
    return user_update, start, until, is_renewal

def public_payment_record(reference: str, order: dict[str, Any]):
    return {
        "reference": reference,
        "paymentMethod": order.get("paymentMethod", "PAYHERO"),
        "plan": order.get("plan", ""),
        "amountKsh": order.get("amountKsh", order.get("amount", 0)),
        "amountCrypto": order.get("amountCrypto", ""),
        "currency": order.get("currency", ""),
        "network": order.get("network", ""),
        "transactionHash": order.get("transactionHash", ""),
        "transactionReference": order.get("providerTransactionRef") or order.get("payheroReference", reference),
        "status": order.get("status", "PENDING"),
        "createdAt": iso_datetime(order.get("createdAt")),
        "paidAt": iso_datetime(order.get("paidAt")),
        "vipStartedAt": iso_datetime(order.get("vipStartedAt")),
        "vipExpiresAt": iso_datetime(order.get("vipExpiresAt")),
        "isRenewal": bool(order.get("isRenewal", False)),
        "walletAddress": order.get("walletAddress", ""),
        "instructions": order.get("paymentInstructions", ""),
        "minConfirmations": order.get("minConfirmations", 0),
    }

def payment_records_for_user(uid: str):
    records = []
    for snapshot in db.collection(PAYMENT_COLLECTION).where("uid", "==", uid).stream():
        order = snapshot.to_dict() or {}
        records.append(public_payment_record(snapshot.id, order))
    return sorted(records, key=lambda row: row["createdAt"] or "", reverse=True)

def safe_crypto_options():
    options = site_settings().get("cryptoCurrencies", [])
    return [
        item for item in options
        if isinstance(item, dict)
        and item.get("enabled") is True
        and isinstance(item.get("id"), str)
        and isinstance(item.get("walletAddress"), str)
        and item.get("walletAddress", "").strip()
        and isinstance(item.get("network"), str)
        and item.get("network", "").strip()
    ] if isinstance(options, list) else []

def wallet_qr_svg(wallet_address: str) -> str:
    qr = qrcode.QRCode(error_correction=ERROR_CORRECT_M, box_size=4, border=2)
    qr.add_data(wallet_address)
    qr.make(fit=True)
    image = qr.make_image(image_factory=SvgPathImage)
    output = BytesIO()
    image.save(output)
    return "data:image/svg+xml;base64," + base64.b64encode(output.getvalue()).decode("ascii")

def archive_crypto_proof(reference: str, order: dict[str, Any]) -> str:
    source_path = order.get("cryptoProofPath")
    if not source_path:
        raise HTTPException(409, "The submitted payment screenshot is missing.")
    bucket = storage.bucket()
    source = bucket.blob(source_path)
    if not source.exists():
        raise HTTPException(409, "The submitted payment screenshot is missing.")
    source.reload()
    generation = str(source.generation or "")
    if not generation or generation != str(order.get("cryptoProofGeneration", "")):
        raise HTTPException(409, "The screenshot changed after submission. Ask the customer to resubmit it.")
    archive_path = f"crypto-proof-archives/{reference}/{generation}/receipt"
    try:
        bucket.copy_blob(
            source,
            bucket,
            new_name=archive_path,
            if_source_generation_match=int(generation),
        )
    except PreconditionFailed as exc:
        raise HTTPException(409, "The screenshot changed during review. Ask the customer to resubmit it.") from exc
    return archive_path

def create_vip_activation(
    transaction,
    order_ref: str,
    expected_statuses: set[str],
    order_fields: dict[str, Any] | None = None,
    expected_order_fields: dict[str, Any] | None = None,
):
    order_doc = db.collection(PAYMENT_COLLECTION).document(order_ref)

    @firestore.transactional
    def apply(txn):
        latest = order_doc.get(transaction=txn)
        if not latest.exists:
            raise HTTPException(404, "Payment was not found.")
        order = latest.to_dict() or {}
        if order.get("status") in {"PAID", "APPROVED"}:
            return None
        if order.get("status") not in expected_statuses:
            raise HTTPException(409, "Payment is not in a verifiable state.")
        if expected_order_fields and any(
            order.get(key) != value for key, value in expected_order_fields.items()
        ):
            raise HTTPException(409, "The crypto submission changed during review. Refresh and verify it again.")
        user_ref = db.collection("users").document(order["uid"])
        user_snapshot = user_ref.get(transaction=txn)
        user_data = user_snapshot.to_dict() or {}
        now = datetime.now(timezone.utc)
        user_update, vip_start, vip_until, is_renewal = extend_vip(
            user_data, order, order_ref, now
        )
        txn.set(user_ref, user_update, merge=True)
        update_data = {
            "status": "PAID" if order.get("paymentMethod", "PAYHERO") == "PAYHERO" else "APPROVED",
            "paidAt": firestore.SERVER_TIMESTAMP,
            "vipStartedAt": vip_start,
            "vipExpiresAt": vip_until,
            "isRenewal": is_renewal,
        }
        if order_fields:
            update_data.update(order_fields)
        txn.update(order_doc, update_data)
        return {**order, "isRenewal": is_renewal, "vipStartedAt": vip_start, "vipExpiresAt": vip_until}

    return apply(transaction)

def update_notification_status(reference: str, status: str, message_id: str = "", error: str = ""):
    try:
        db.collection(PAYMENT_COLLECTION).document(reference).update({
            "notificationStatus": status,
            "notificationMessageId": message_id,
            "notificationError": error[:500],
            "notificationUpdatedAt": firestore.SERVER_TIMESTAMP,
        })
    except Exception:
        log.exception("Could not store WhatsApp delivery status for %s", reference)

async def send_admin_notification(order: dict[str, Any], event: str, status: str, force: bool = False):
    reference = str(order.get("externalRef") or order.get("reference") or "")
    def record_delivery(delivery_status: str, message_id: str = "", error: str = ""):
        if reference and not force:
            update_notification_status(reference, delivery_status, message_id, error)

    try:
        snapshot = db.collection(PRIVATE_SETTINGS_COLLECTION).document("whatsapp").get()
        settings = snapshot.to_dict() or {}
    except Exception:
        log.exception("Could not read private WhatsApp notification settings")
        record_delivery("FAILED", error="Could not read private settings.")
        return "FAILED"

    enabled_events = settings.get("events", DEFAULT_NOTIFICATION_EVENTS)
    if not isinstance(enabled_events, dict):
        enabled_events = DEFAULT_NOTIFICATION_EVENTS
    notification_event = "renewal" if order.get("isRenewal") else event
    should_send = force or (
        settings.get("enabled") is True
        and enabled_events.get(notification_event) is True
    )
    if not should_send:
        record_delivery("DISABLED")
        return "DISABLED"
    if not all((settings.get("recipientNumber"), WHATSAPP_ACCESS_TOKEN,
                WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_GRAPH_API_VERSION,
                WHATSAPP_TEMPLATE_NAME)):
        log.warning("WhatsApp notifications are enabled but configuration is incomplete.")
        record_delivery("NOT_CONFIGURED", error="WhatsApp Cloud API credentials or recipient are missing.")
        return "NOT_CONFIGURED"

    recipient = re.sub(r"\D", "", str(settings["recipientNumber"]))
    if not re.fullmatch(r"[1-9]\d{7,14}", recipient):
        record_delivery("FAILED", error="The configured recipient number is invalid.")
        return "FAILED"
    account = " · ".join(filter(None, [
        str(order.get("customerName") or "Customer"),
        str(order.get("email") or ""),
        str(order.get("phone") or ""),
        str(order.get("uid") or ""),
    ]))
    payment_method = "Cryptocurrency" if order.get("paymentMethod") == "CRYPTO" else "PayHero"
    amount = f"KSh {order.get('amountKsh', order.get('amount', 0))}"
    if order.get("paymentMethod") == "CRYPTO":
        amount += f" · {order.get('amountCrypto', '')} {order.get('currency', '')}"
    proof_link = (
        f"{PUBLIC_SITE_URL}/#/admin/payments/{reference}"
        if order.get("paymentMethod") == "CRYPTO"
        and (order.get("cryptoProofArchivePath") or order.get("cryptoProofPath"))
        else "—"
    )
    parameters = [
        str(order.get("customerName") or "Customer"),
        str(order.get("plan") or "VIP"),
        amount,
        payment_method,
        str(order.get("transactionHash") or order.get("payheroReference") or reference),
        status,
        datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        account,
        proof_link,
    ]
    url = (
        f"https://graph.facebook.com/{WHATSAPP_GRAPH_API_VERSION}/"
        f"{WHATSAPP_PHONE_NUMBER_ID}/messages"
    )
    payload = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "template",
        "template": {
            "name": WHATSAPP_TEMPLATE_NAME,
            "language": {"code": WHATSAPP_TEMPLATE_LANGUAGE},
            "components": [{
                "type": "body",
                "parameters": [{"type": "text", "text": value} for value in parameters],
            }],
        },
    }
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.post(
                url,
                headers={"Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}"},
                json=payload,
            )
        if response.status_code >= 400:
            log.error("WhatsApp Cloud API rejected notification with HTTP %s", response.status_code)
            record_delivery("FAILED", error=f"WhatsApp API returned HTTP {response.status_code}.")
            return "FAILED"
        result = response.json()
        if not isinstance(result, dict):
            log.error("WhatsApp Cloud API returned a non-object response.")
            record_delivery("FAILED", error="WhatsApp API returned an invalid response.")
            return "FAILED"
        message_id = str((result.get("messages") or [{}])[0].get("id") or "")
        record_delivery("SENT", message_id=message_id)
        return "SENT"
    except (httpx.HTTPError, ValueError):
        log.exception("WhatsApp Cloud API notification failed for %s", reference)
        record_delivery("FAILED", error="Could not deliver via WhatsApp Cloud API.")
        return "FAILED"

def find_provider_value(payload: Any, wanted_keys: set[str]):
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key.casefold() in wanted_keys and value not in (None, ""):
                return value
        for value in payload.values():
            found = find_provider_value(value, wanted_keys)
            if found not in (None, ""):
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = find_provider_value(value, wanted_keys)
            if found not in (None, ""):
                return found
    return None

def status_value(payload: Any):
    if not isinstance(payload, dict): return ""
    for key in ("status", "Status", "transaction_status", "TransactionStatus"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip(): return val.strip().upper()
    for key in ("response", "data", "result"):
        if isinstance(payload.get(key), dict):
            val = status_value(payload[key])
            if val: return val
    return ""

@app.get("/health")
async def health(): return {"ok": True, "service": "pte-website-payments"}

@app.post("/api/checkout")
async def checkout(body: CheckoutRequest, authorization: str | None = Header(default=None)):
    user = verify_user(authorization)
    if not (PAYHERO_AUTH_TOKEN or (PAYHERO_API_USERNAME and PAYHERO_API_PASSWORD)) or not PAYHERO_CHANNEL_ID.isdigit():
        raise HTTPException(503, "M-Pesa checkout is not configured. Contact support.")
    phone = normalize_phone(body.phone)
    if not phone: raise HTTPException(400, "Enter a valid Kenyan M-Pesa number.")
    plan, amount, days = find_package(body.plan)
    ref = "PTEWEB" + secrets.token_hex(8).upper()
    user_snapshot = db.collection("users").document(user["uid"]).get()
    user_data = user_snapshot.to_dict() or {}
    customer_name = str(user_data.get("name") or user_data.get("displayName") or user.get("name") or user.get("email") or "PRIME TIPS")
    order = {
        "uid": user["uid"], "email": user.get("email", ""), "customerName": customer_name,
        "plan": str(plan.get("name")), "amount": amount, "amountKsh": amount, "days": days,
        "phone": phone, "paymentMethod": "PAYHERO", "status": "PENDING",
        "createdAt": firestore.SERVER_TIMESTAMP, "externalRef": ref,
    }
    order_ref = db.collection(PAYMENT_COLLECTION).document(ref)
    order_ref.create(order)
    payload = {
        "amount": amount, "phone_number": phone, "channel_id": int(PAYHERO_CHANNEL_ID),
        "provider": "m-pesa", "external_reference": ref, "customer_name": customer_name[:40],
        "callback_url": os.getenv("PAYHERO_CALLBACK_URL", PUBLIC_URL + "/payhero/callback"),
    }
    if PAYHERO_CREDENTIAL_ID: payload["credential_id"] = PAYHERO_CREDENTIAL_ID
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.post(PAYHERO_URL + "/payments", headers=payhero_headers(), json=payload)
        data = response.json() if "json" in response.headers.get("content-type", "") else {}
        if response.status_code >= 400 or not data.get("reference"):
            raise RuntimeError("PayHero did not return a payment reference")
        order_ref.update({
            "payheroReference": str(data["reference"]),
            "checkoutId": data.get("CheckoutRequestID") or data.get("checkout_request_id") or "",
        })
        return {"ok": True, "reference": ref}
    except Exception as exc:
        log.exception("Could not start PayHero checkout for %s", ref)
        order_ref.update({"status": "FAILED"})
        await send_admin_notification(order, "payment_attention", "CHECKOUT FAILED")
        raise HTTPException(502, "Could not start M-Pesa checkout. Please try again.") from exc

@app.get("/api/order-status/{reference}")
async def order_status(reference: str, authorization: str | None = Header(default=None)):
    user = verify_user(authorization)
    snap = db.collection(PAYMENT_COLLECTION).document(reference).get()
    if not snap.exists or (snap.to_dict() or {}).get("uid") != user["uid"]:
        raise HTTPException(404, "Order not found.")
    return {"status": (snap.to_dict() or {}).get("status", "PENDING")}

@app.post("/payhero/callback")
async def payhero_callback(request: Request):
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Invalid callback.") from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid callback.")
    data = payload.get("response") if isinstance(payload, dict) and isinstance(payload.get("response"), dict) else payload
    if not isinstance(data, dict): raise HTTPException(400, "Invalid callback")
    ref = data.get("ExternalReference") or data.get("external_reference") or payload.get("external_reference")
    if not ref or not str(ref).startswith("PTEWEB"): return {"ok": True, "ignored": True}
    order_ref = str(ref)
    order_doc = db.collection(PAYMENT_COLLECTION).document(order_ref)
    snap = order_doc.get()
    if not snap.exists: return {"ok": True, "ignored": True}
    order = snap.to_dict() or {}
    if order.get("paymentMethod", "PAYHERO") != "PAYHERO":
        return {"ok": True, "ignored": True}
    if order.get("status") == "PAID": return {"ok": True, "alreadyProcessed": True}
    payhero_ref = order.get("payheroReference") or data.get("reference") or payload.get("reference")
    if not payhero_ref: return {"ok": True, "pending": True}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(PAYHERO_URL + "/transaction-status", headers=payhero_headers(), params={"reference": payhero_ref})
            response.raise_for_status(); verified = response.json()
    except Exception:
        log.exception("PayHero verification failed for %s", order_ref)
        return {"ok": True, "pending": True}
    status = status_value(verified)
    if status in {"SUCCESS", "COMPLETED", "PAID"}:
        verified_ref = find_provider_value(
            verified,
            {"external_reference", "externalreference", "merchant_reference", "merchantreference"},
        )
        if verified_ref and str(verified_ref) != order_ref:
            log.error("PayHero reference mismatch for %s", order_ref)
            return {"ok": True, "pending": True}
        verified_amount = find_provider_value(verified, {"amount", "paid_amount", "paidamount"})
        if verified_amount is not None:
            try:
                if Decimal(str(verified_amount)) != Decimal(str(order.get("amountKsh", order.get("amount")))):
                    log.error("PayHero amount mismatch for %s", order_ref)
                    return {"ok": True, "pending": True}
            except InvalidOperation:
                log.error("Invalid verified PayHero amount for %s", order_ref)
                return {"ok": True, "pending": True}
        transaction = db.transaction()
        newly_paid = create_vip_activation(transaction, order_ref, {"PENDING", "FAILED"})
        if newly_paid:
            order_doc.update({
                "verifiedStatus": status,
                "providerTransactionRef": str(find_provider_value(
                    verified, {"transaction_reference", "transactionreference", "transaction_id", "transactionid"}
                ) or payhero_ref),
            })
            await send_admin_notification(
                {**order, **newly_paid, "externalRef": order_ref},
                "payhero_paid",
                "PAID",
            )
    elif status in {"FAILED", "CANCELLED", "CANCELED", "REJECTED", "EXPIRED"}:
        @firestore.transactional
        def mark_failed(txn):
            latest = order_doc.get(transaction=txn)
            if not latest.exists:
                return None
            current = latest.to_dict() or {}
            if current.get("status") in {"PAID", "APPROVED", "FAILED"}:
                return None
            if current.get("paymentMethod", "PAYHERO") != "PAYHERO":
                return None
            txn.update(order_doc, {"status": "FAILED", "verifiedStatus": status})
            return current

        failed_order = mark_failed(db.transaction())
        if failed_order:
            await send_admin_notification(
                {**failed_order, "externalRef": order_ref},
                "payment_attention",
                status,
            )
    return {"ok": True}

@app.get("/api/vip/catalog")
async def vip_catalog():
    packages = configured_packages()
    active_packages = [
        package for package in packages
        if isinstance(package, dict) and package.get("active", True) is not False
    ]
    currencies = [
        {
            "id": item["id"],
            "name": item.get("name", item["id"]),
            "network": item["network"],
            "walletAddress": item["walletAddress"],
            "rateKsh": str(item.get("rateKsh", "")),
            "decimals": item.get("decimals", 8),
            "instructions": item.get("instructions", ""),
            "minConfirmations": item.get("minConfirmations", 0),
        }
        for item in safe_crypto_options()
    ]
    return {"packages": active_packages, "cryptoCurrencies": currencies}

@app.post("/api/crypto/intent")
async def create_crypto_intent(
    body: CryptoIntentRequest,
    authorization: str | None = Header(default=None),
):
    user = verify_user(authorization)
    plan, amount, days = find_package(body.plan)
    option = next(
        (item for item in safe_crypto_options() if item["id"] == body.currency_id),
        None,
    )
    if not option:
        raise HTTPException(400, "That cryptocurrency payment option is unavailable.")
    rate = positive_decimal(option.get("rateKsh"), "exchange rate")
    try:
        decimals = int(option.get("decimals", 8))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "Invalid cryptocurrency precision configuration.") from exc
    if decimals < 0 or decimals > 18:
        raise HTTPException(400, "Invalid cryptocurrency precision configuration.")
    quantum = Decimal(1).scaleb(-decimals)
    crypto_amount = (Decimal(amount) / rate).quantize(quantum, rounding=ROUND_UP)
    if crypto_amount <= 0:
        raise HTTPException(400, "The configured exchange rate produces an invalid amount.")
    uid = user["uid"]
    profile = db.collection("users").document(uid).get().to_dict() or {}
    customer_name = str(profile.get("name") or profile.get("displayName") or user.get("name") or user.get("email") or "Customer")
    reference = "PTECRYPTO" + secrets.token_hex(8).upper()
    order = {
        "uid": uid,
        "email": user.get("email", ""),
        "customerName": customer_name,
        "phone": normalize_phone(body.phone) or body.phone.strip() if body.phone else "",
        "plan": str(plan.get("name")),
        "amount": amount,
        "amountKsh": amount,
        "amountCrypto": format(crypto_amount, "f"),
        "currency": str(option.get("name") or option["id"]),
        "currencyId": option["id"],
        "network": option["network"],
        "walletAddress": option["walletAddress"],
        "paymentInstructions": option.get("instructions", ""),
        "minConfirmations": int(option.get("minConfirmations", 0)),
        "days": days,
        "paymentMethod": "CRYPTO",
        "status": "PENDING_PROOF",
        "createdAt": firestore.SERVER_TIMESTAMP,
        "externalRef": reference,
    }
    db.collection(PAYMENT_COLLECTION).document(reference).create(order)
    return {
        "reference": reference,
        "status": "PENDING_PROOF",
        "amountKsh": amount,
        "amountCrypto": format(crypto_amount, "f"),
        "currency": order["currency"],
        "network": order["network"],
        "walletAddress": order["walletAddress"],
        "instructions": order["paymentInstructions"],
        "minConfirmations": order["minConfirmations"],
        "qrSvg": wallet_qr_svg(str(option["walletAddress"])),
        "proofPath": f"crypto-proofs/{uid}/{reference}/receipt",
    }

@app.get("/api/crypto/intent/{reference}")
async def get_crypto_intent(
    reference: str,
    authorization: str | None = Header(default=None),
):
    user = verify_user(authorization)
    snapshot = db.collection(PAYMENT_COLLECTION).document(reference).get()
    order = snapshot.to_dict() or {}
    if not snapshot.exists or order.get("uid") != user["uid"]:
        raise HTTPException(404, "Payment was not found.")
    if order.get("paymentMethod") != "CRYPTO" or order.get("status") not in {"PENDING_PROOF", "PENDING_VERIFY"}:
        raise HTTPException(409, "This cryptocurrency payment is no longer open.")
    return {
        "reference": reference,
        "status": order.get("status"),
        "plan": order.get("plan", ""),
        "amountKsh": order.get("amountKsh", order.get("amount", 0)),
        "amountCrypto": order.get("amountCrypto", ""),
        "currency": order.get("currency", ""),
        "network": order.get("network", ""),
        "walletAddress": order.get("walletAddress", ""),
        "instructions": order.get("paymentInstructions", ""),
        "minConfirmations": order.get("minConfirmations", 0),
        "transactionHash": order.get("transactionHash", ""),
        "qrSvg": wallet_qr_svg(str(order.get("walletAddress", ""))),
        "proofPath": f"crypto-proofs/{user['uid']}/{reference}/receipt",
    }

@app.post("/api/crypto/submit")
async def submit_crypto_payment(
    body: CryptoPaymentSubmitRequest,
    authorization: str | None = Header(default=None),
):
    user = verify_user(authorization)
    reference = body.proof_path.split("/")[2] if body.proof_path.count("/") == 3 else ""
    expected_path = f"crypto-proofs/{user['uid']}/{reference}/receipt"
    if not reference.startswith("PTECRYPTO") or body.proof_path != expected_path:
        raise HTTPException(400, "The uploaded payment proof does not match this payment.")
    if not re.fullmatch(r"[A-Za-z0-9:_-]{16,256}", body.transaction_hash):
        raise HTTPException(400, "Enter a valid cryptocurrency transaction hash.")
    proof = storage.bucket().blob(expected_path)
    if not proof.exists():
        raise HTTPException(400, "Upload a payment screenshot before submitting.")
    proof.reload()
    if proof.size is None or proof.size < 1 or proof.size > CRYPTO_PROOF_MAX_BYTES:
        raise HTTPException(400, "The payment screenshot must be smaller than 5 MB.")
    if proof.content_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise HTTPException(400, "Upload a JPG, PNG, or WebP payment screenshot.")
    signature = proof.download_as_bytes(start=0, end=11)
    valid_signature = (
        (proof.content_type == "image/jpeg" and signature.startswith(b"\xff\xd8\xff"))
        or (proof.content_type == "image/png" and signature.startswith(b"\x89PNG\r\n\x1a\n"))
        or (
            proof.content_type == "image/webp"
            and len(signature) >= 12
            and signature[:4] == b"RIFF"
            and signature[8:12] == b"WEBP"
        )
    )
    if not valid_signature:
        raise HTTPException(400, "The uploaded file is not a valid JPG, PNG, or WebP image.")

    order_doc = db.collection(PAYMENT_COLLECTION).document(reference)
    hash_value = body.transaction_hash.lower() if re.fullmatch(r"(?i)0x[0-9a-f]+", body.transaction_hash) else body.transaction_hash
    hash_digest = hashlib.sha256(hash_value.encode("utf-8")).hexdigest()
    hash_doc = db.collection("crypto_transaction_hashes").document(hash_digest)
    transaction = db.transaction()

    @firestore.transactional
    def reserve_hash(txn):
        current_snapshot = order_doc.get(transaction=txn)
        hash_snapshot = hash_doc.get(transaction=txn)
        if not current_snapshot.exists or (current_snapshot.to_dict() or {}).get("uid") != user["uid"]:
            raise HTTPException(404, "Payment was not found.")
        current = current_snapshot.to_dict() or {}
        if current.get("paymentMethod") != "CRYPTO":
            raise HTTPException(400, "This is not a cryptocurrency payment.")
        if current.get("status") not in {"PENDING_PROOF", "PENDING_VERIFY"}:
            raise HTTPException(409, "This payment can no longer be submitted.")
        if hash_snapshot.exists and (hash_snapshot.to_dict() or {}).get("reference") != reference:
            raise HTTPException(409, "That transaction hash has already been submitted.")
        txn.set(hash_doc, {
            "reference": reference,
            "uid": user["uid"],
            "transactionHash": body.transaction_hash,
            "createdAt": firestore.SERVER_TIMESTAMP,
        }, merge=True)
        txn.update(order_doc, {
            "status": "PENDING_VERIFY",
            "transactionHash": body.transaction_hash,
            "hashDigest": hash_digest,
            "cryptoProofPath": expected_path,
            "cryptoProofGeneration": str(proof.generation or ""),
            "cryptoSubmittedAt": firestore.SERVER_TIMESTAMP,
            "phone": body.phone.strip() or current.get("phone", ""),
        })
        return {**current, "externalRef": reference, "transactionHash": body.transaction_hash,
                "cryptoProofPath": expected_path, "status": "PENDING_VERIFY"}

    submitted_order = reserve_hash(transaction)
    await send_admin_notification(submitted_order, "crypto_submitted", "PENDING VERIFICATION")
    return {"ok": True, "status": "PENDING_VERIFY", "reference": reference}

@app.get("/api/me/vip")
async def my_vip(authorization: str | None = Header(default=None)):
    user = verify_user(authorization)
    profile = db.collection("users").document(user["uid"]).get().to_dict() or {}
    now = datetime.now(timezone.utc)
    expires = as_datetime(profile.get("vipUntil"))
    active = expires is not None and expires > now
    remaining_seconds = int((expires - now).total_seconds()) if expires else 0
    remaining_seconds = remaining_seconds if remaining_seconds > 0 else 0
    return {
        "package": profile.get("vipPlan", ""),
        "status": "ACTIVE" if active else ("EXPIRED" if expires else "INACTIVE"),
        "startDate": iso_datetime(profile.get("vipSince")),
        "expiryDate": expires.isoformat() if expires else None,
        "remainingSeconds": remaining_seconds,
        "payments": payment_records_for_user(user["uid"]),
    }

@app.get("/api/admin/vip/settings")
async def admin_vip_settings(authorization: str | None = Header(default=None)):
    verify_admin(authorization)
    current = site_settings()
    private = db.collection(PRIVATE_SETTINGS_COLLECTION).document("whatsapp").get().to_dict() or {}
    private_events = private.get("events")
    if not isinstance(private_events, dict):
        private_events = {}
    return {
        "packages": configured_packages(),
        "cryptoCurrencies": current.get("cryptoCurrencies", []),
        "whatsapp": {
            "recipientNumber": private.get("recipientNumber", ""),
            "enabled": private.get("enabled", False),
            "events": {**DEFAULT_NOTIFICATION_EVENTS, **private_events},
        },
    }

@app.post("/api/admin/vip/settings")
async def save_admin_vip_settings(
    body: AdminVipSettingsRequest,
    authorization: str | None = Header(default=None),
):
    verify_admin(authorization)
    names: set[str] = set()
    packages = []
    if not body.packages or len(body.packages) > 25:
        raise HTTPException(400, "Provide between 1 and 25 VIP packages.")
    for incoming in body.packages:
        name = str(incoming.get("name", "")).strip()
        if not name or len(name) > 60 or name.casefold() in names:
            raise HTTPException(400, "Package names must be unique and between 1 and 60 characters.")
        names.add(name.casefold())
        try:
            price = int(incoming.get("price", 0))
            days = int(incoming.get("days", 0))
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "Package prices and durations must be whole numbers.") from exc
        if price < 1 or price > 1000000 or days < 1 or days > 36500:
            raise HTTPException(400, "Package price or duration is outside the allowed range.")
        benefits = incoming.get("benefits", [])
        if not isinstance(benefits, list) or len(benefits) > 20:
            raise HTTPException(400, "Each package may have at most 20 benefits.")
        if not all(isinstance(item, str) and len(item) <= 160 for item in benefits):
            raise HTTPException(400, "Package benefits must be short text values.")
        if not isinstance(incoming.get("active", True), bool):
            raise HTTPException(400, "Package availability must be enabled or disabled.")
        packages.append({
            "name": name,
            "price": price,
            "days": days,
            "benefits": benefits,
            "active": incoming.get("active", True),
            "recommended": incoming.get("recommended") is True,
        })
    currency_ids: set[str] = set()
    currencies = []
    if len(body.crypto_currencies) > 30:
        raise HTTPException(400, "You may configure at most 30 cryptocurrency options.")
    for incoming in body.crypto_currencies:
        currency_id = str(incoming.get("id", "")).strip().lower()
        name = str(incoming.get("name", "")).strip()
        network = str(incoming.get("network", "")).strip()
        wallet_address = str(incoming.get("walletAddress", "")).strip()
        if not re.fullmatch(r"[a-z0-9_-]{1,80}", currency_id) or currency_id in currency_ids:
            raise HTTPException(400, "Cryptocurrency IDs must be unique lowercase identifiers.")
        currency_ids.add(currency_id)
        if not name or len(name) > 80 or not network or len(network) > 100:
            raise HTTPException(400, "Provide a cryptocurrency name and network.")
        if not wallet_address or len(wallet_address) > 256:
            raise HTTPException(400, "Provide a valid public receiving wallet address.")
        rate = positive_decimal(incoming.get("rateKsh"), "exchange rate")
        try:
            decimals = int(incoming.get("decimals", 8))
            confirmations = int(incoming.get("minConfirmations", 0))
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "Invalid cryptocurrency precision or confirmation setting.") from exc
        if decimals < 0 or decimals > 18 or confirmations < 0 or confirmations > 100000:
            raise HTTPException(400, "Cryptocurrency precision or confirmations are outside the allowed range.")
        if not isinstance(incoming.get("enabled", True), bool):
            raise HTTPException(400, "Cryptocurrency availability must be enabled or disabled.")
        instructions = str(incoming.get("instructions", "")).strip()
        currencies.append({
            "id": currency_id,
            "name": name,
            "network": network,
            "walletAddress": wallet_address,
            "rateKsh": str(rate),
            "decimals": decimals,
            "instructions": instructions[:2000],
            "minConfirmations": confirmations,
            "enabled": incoming.get("enabled", True),
        })
    db.collection("settings").document("site").set({
        "packages": packages,
        "cryptoCurrencies": currencies,
    }, merge=True)
    return {"ok": True, "packages": packages, "cryptoCurrencies": currencies}

@app.post("/api/admin/vip/whatsapp")
async def save_whatsapp_settings(
    body: WhatsAppSettingsRequest,
    authorization: str | None = Header(default=None),
):
    verify_admin(authorization)
    recipient = normalize_e164(body.recipient_number)
    unknown_events = set(body.events) - NOTIFICATION_EVENTS
    if unknown_events:
        raise HTTPException(400, "Unknown WhatsApp notification event.")
    event_settings = {event: body.events.get(event, False) for event in NOTIFICATION_EVENTS}
    db.collection(PRIVATE_SETTINGS_COLLECTION).document("whatsapp").set({
        "recipientNumber": recipient,
        "enabled": body.enabled,
        "events": event_settings,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    }, merge=True)
    return {"ok": True}

@app.post("/api/admin/vip/whatsapp/test")
async def test_whatsapp_notification(authorization: str | None = Header(default=None)):
    admin = verify_admin(authorization)
    result = await send_admin_notification({
        "reference": "",
        "externalRef": "",
        "uid": admin["uid"],
        "customerName": "WhatsApp configuration test",
        "email": admin.get("email", ""),
        "plan": "Test",
        "amountKsh": 0,
        "paymentMethod": "PAYHERO",
        "payheroReference": "TEST",
    }, "payment_attention", "TEST", force=True)
    if result != "SENT":
        raise HTTPException(502, f"WhatsApp test notification failed: {result}.")
    return {"ok": True, "status": result}

@app.get("/api/admin/payments")
async def admin_payments(
    status: str = Query(default="", max_length=40),
    search: str = Query(default="", max_length=120),
    authorization: str | None = Header(default=None),
):
    verify_admin(authorization)
    rows = []
    search_term = search.casefold().strip()
    for snapshot in db.collection(PAYMENT_COLLECTION).stream():
        order = snapshot.to_dict() or {}
        if status and str(order.get("status", "")).upper() != status.upper():
            continue
        searchable = " ".join(str(order.get(field, "")) for field in (
            "customerName", "email", "phone", "plan", "externalRef",
            "payheroReference", "transactionHash",
        )).casefold()
        if search_term and search_term not in searchable:
            continue
        rows.append({
            **public_payment_record(snapshot.id, order),
            "uid": order.get("uid", ""),
            "customerName": order.get("customerName", ""),
            "email": order.get("email", ""),
            "phone": order.get("phone", ""),
            "walletAddress": order.get("walletAddress", ""),
            "paymentInstructions": order.get("paymentInstructions", ""),
            "minConfirmations": order.get("minConfirmations", 0),
            "cryptoProofPath": order.get("cryptoProofPath", ""),
            "cryptoProofArchivePath": order.get("cryptoProofArchivePath", ""),
            "internalNote": order.get("internalNote", ""),
            "notificationStatus": order.get("notificationStatus", ""),
            "notificationError": order.get("notificationError", ""),
            "payheroReference": order.get("payheroReference", ""),
            "providerTransactionRef": order.get("providerTransactionRef", ""),
            "createdAt": iso_datetime(order.get("createdAt")),
            "cryptoSubmittedAt": iso_datetime(order.get("cryptoSubmittedAt")),
        })
    return sorted(rows, key=lambda row: row["createdAt"] or "", reverse=True)

@app.get("/api/admin/payments/{reference}/proof")
async def admin_payment_proof(
    reference: str,
    authorization: str | None = Header(default=None),
):
    verify_admin(authorization)
    order_snapshot = db.collection(PAYMENT_COLLECTION).document(reference).get()
    order = order_snapshot.to_dict() or {}
    path = order.get("cryptoProofArchivePath") or order.get("cryptoProofPath")
    if not order_snapshot.exists or not path:
        raise HTTPException(404, "Payment proof was not found.")
    proof = storage.bucket().blob(path)
    if not proof.exists():
        raise HTTPException(404, "Payment proof was not found in storage.")
    url = proof.generate_signed_url(expiration=timedelta(minutes=5), method="GET", version="v4")
    return {"url": url, "expiresInSeconds": 300}

@app.post("/api/admin/payments/{reference}/decision")
async def decide_crypto_payment(
    reference: str,
    body: PaymentDecisionRequest,
    authorization: str | None = Header(default=None),
):
    admin = verify_admin(authorization)
    order_doc = db.collection(PAYMENT_COLLECTION).document(reference)
    snapshot = order_doc.get()
    if not snapshot.exists:
        raise HTTPException(404, "Payment was not found.")
    order = snapshot.to_dict() or {}
    if order.get("paymentMethod") != "CRYPTO":
        raise HTTPException(400, "Only cryptocurrency payments require manual review.")
    if body.action == "approve":
        if not order.get("transactionHash") or not order.get("cryptoProofPath"):
            raise HTTPException(409, "A transaction hash and payment screenshot are required before approval.")
        archive_path = archive_crypto_proof(reference, order)
        activated = create_vip_activation(
            db.transaction(),
            reference,
            {"PENDING_VERIFY"},
            {
                "reviewedBy": admin["uid"],
                "internalNote": body.note.strip(),
                "reviewedAt": firestore.SERVER_TIMESTAMP,
                "cryptoProofArchivePath": archive_path,
            },
            {
                "cryptoProofGeneration": order.get("cryptoProofGeneration"),
                "transactionHash": order.get("transactionHash"),
            },
        )
        if not activated:
            return {"ok": True, "status": order.get("status", "APPROVED"), "alreadyProcessed": True}
        await send_admin_notification(
            {**order, **activated, "externalRef": reference},
            "crypto_approved",
            "APPROVED",
        )
        return {"ok": True, "status": "APPROVED"}
    if order.get("status") not in {"PENDING_PROOF", "PENDING_VERIFY"}:
        raise HTTPException(409, "This payment is no longer awaiting review.")
    if body.action == "reject":
        new_status = "REJECTED"
    elif body.action == "request_screenshot":
        new_status = "PENDING_PROOF"
    else:
        new_status = "PENDING_VERIFY"
    archive_path = (
        archive_crypto_proof(reference, order)
        if body.action == "reject" and order.get("cryptoProofPath")
        else ""
    )
    update_fields = {
        "status": new_status,
        "reviewedBy": admin["uid"],
        "internalNote": body.note.strip(),
        "reviewedAt": firestore.SERVER_TIMESTAMP,
        **({"cryptoProofPath": firestore.DELETE_FIELD} if body.action == "request_screenshot" else {}),
        **({"cryptoProofArchivePath": archive_path} if archive_path else {}),
        **({"cryptoProofGeneration": firestore.DELETE_FIELD} if body.action == "request_screenshot" else {}),
    }

    @firestore.transactional
    def apply_review(txn):
        latest = order_doc.get(transaction=txn)
        if not latest.exists:
            raise HTTPException(404, "Payment was not found.")
        current = latest.to_dict() or {}
        if current.get("paymentMethod") != "CRYPTO":
            raise HTTPException(400, "Only cryptocurrency payments require manual review.")
        if current.get("status") not in {"PENDING_PROOF", "PENDING_VERIFY"}:
            raise HTTPException(409, "This payment is no longer awaiting review.")
        if archive_path and any(
            current.get(key) != order.get(key)
            for key in ("cryptoProofGeneration", "transactionHash")
        ):
            raise HTTPException(409, "The crypto submission changed during review. Refresh and verify it again.")
        txn.update(order_doc, update_fields)
        return current

    reviewed_order = apply_review(db.transaction())
    if body.action == "reject":
        await send_admin_notification(
            {**reviewed_order, "externalRef": reference},
            "crypto_rejected",
            "REJECTED",
        )
    elif body.action == "request_screenshot":
        await send_admin_notification(
            {**reviewed_order, "externalRef": reference},
            "payment_attention",
            "ADDITIONAL SCREENSHOT REQUIRED",
        )
    return {"ok": True, "status": new_status}

@app.get("/api/admin/vip/subscribers")
async def admin_vip_subscribers(
    status: str = Query(default="", max_length=20),
    authorization: str | None = Header(default=None),
):
    verify_admin(authorization)
    now = datetime.now(timezone.utc)
    rows = []
    for snapshot in db.collection("users").stream():
        user = snapshot.to_dict() or {}
        expires = as_datetime(user.get("vipUntil"))
        active = expires is not None and expires > now
        if status.casefold() == "active" and not active:
            continue
        if status.casefold() == "expired" and (expires is None or expires > now):
            continue
        if not expires:
            continue
        rows.append({
            "uid": snapshot.id,
            "name": user.get("name") or user.get("displayName") or "",
            "email": user.get("email", ""),
            "phone": user.get("phone", ""),
            "package": user.get("vipPlan", ""),
            "startDate": iso_datetime(user.get("vipSince")),
            "expiryDate": expires.isoformat(),
            "status": "ACTIVE" if active else "EXPIRED",
        })
    return sorted(rows, key=lambda row: row["expiryDate"], reverse=True)

@app.post("/api/admin/vip/subscribers/{uid}/access")
async def grant_manual_vip_access(
    uid: str,
    body: VipAccessRequest,
    authorization: str | None = Header(default=None),
):
    admin = verify_admin(authorization)
    user_ref = db.collection("users").document(uid)
    transaction = db.transaction()

    @firestore.transactional
    def extend_access(txn):
        snapshot = user_ref.get(transaction=txn)
        if not snapshot.exists:
            raise HTTPException(404, "Customer account was not found.")
        profile = snapshot.to_dict() or {}
        now = datetime.now(timezone.utc)
        current_until = as_datetime(profile.get("vipUntil"))
        active = current_until is not None and current_until > now
        start = current_until if active and current_until else now
        end = start + timedelta(days=body.days)
        updated = {
            "vipSince": (as_datetime(profile.get("vipSince")) or start) if active else start,
            "vipUntil": end,
            "vipPlan": "Manual admin access",
            "vipPaymentRef": f"ADMIN:{admin['uid']}",
        }
        txn.set(user_ref, updated, merge=True)
        return end

    expiry = extend_access(transaction)
    return {"ok": True, "expiryDate": expiry.isoformat()}

@app.get("/api/admin/vip/analytics")
async def admin_vip_analytics(authorization: str | None = Header(default=None)):
    verify_admin(authorization)
    now = datetime.now(timezone.utc)
    total_ksh = 0
    payhero_ksh = 0
    crypto_ksh = 0
    crypto_by_currency: dict[str, Decimal] = {}
    package_sales: dict[str, int] = {}
    daily = weekly = monthly = 0
    pending = failed = rejected = 0
    for snapshot in db.collection(PAYMENT_COLLECTION).stream():
        order = snapshot.to_dict() or {}
        state = str(order.get("status", "")).upper()
        if state.startswith("PENDING"):
            pending += 1
        if state == "FAILED":
            failed += 1
        if state == "REJECTED":
            rejected += 1
        if state not in {"PAID", "APPROVED"}:
            continue
        amount = int(order.get("amountKsh", order.get("amount", 0)) or 0)
        paid_at = as_datetime(order.get("paidAt")) or as_datetime(order.get("createdAt"))
        method = order.get("paymentMethod", "PAYHERO")
        if method == "PAYHERO":
            payhero_ksh += amount
        elif method == "CRYPTO":
            crypto_ksh += amount
            currency = str(order.get("currency") or "Unknown")
            crypto_by_currency[currency] = crypto_by_currency.get(currency, Decimal(0)) + Decimal(str(order.get("amountCrypto", 0) or 0))
        else:
            continue
        total_ksh += amount
        package = str(order.get("plan") or "Unknown")
        package_sales[package] = package_sales.get(package, 0) + 1
        if paid_at:
            age = now - paid_at
            if timedelta(0) <= age <= timedelta(days=1):
                daily += amount
            if timedelta(0) <= age <= timedelta(days=7):
                weekly += amount
            if timedelta(0) <= age <= timedelta(days=30):
                monthly += amount
    active_subscribers = sum(
        1 for snapshot in db.collection("users").stream()
        if (expires := as_datetime((snapshot.to_dict() or {}).get("vipUntil"))) is not None and expires > now
    )
    return {
        "totalRevenueKsh": total_ksh,
        "payheroRevenueKsh": payhero_ksh,
        "cryptoRevenueKsh": crypto_ksh,
        "cryptoRevenue": {currency: format(value, "f") for currency, value in crypto_by_currency.items()},
        "dailyRevenueKsh": daily,
        "weeklyRevenueKsh": weekly,
        "monthlyRevenueKsh": monthly,
        "activeSubscribers": active_subscribers,
        "mostPopularPackage": max(package_sales, key=lambda package: package_sales[package]) if package_sales else "",
        "pendingPayments": pending,
        "failedPayments": failed,
        "rejectedPayments": rejected,
    }
