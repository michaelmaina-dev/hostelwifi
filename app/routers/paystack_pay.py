import uuid
import hmac
import hashlib
import threading
from datetime import datetime, timedelta, timezone

import requests
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.config import ADMIN_API_KEY
from app.database import get_db
from app import models
from app.services.paystack_service import PaystackService
from app.services.billing import BillingService

router = APIRouter(
    prefix="/paystack",
    tags=["Paystack (backup)"]
)

# One rule only: while a payment for this phone is still pending (a prompt was
# sent in the last couple of minutes), don't send another prompt. Repeat prompts
# are what trigger Paystack's velocity rules and the 24-hour blocks.
PENDING_WINDOW = 120     # seconds

_pay_lock = threading.Lock()   # makes "check, then create payment" atomic (double taps)


def _error(status_code, message, retry_after=None):
    body = {"detail": message}
    if retry_after:
        body["retry_after"] = retry_after
    return JSONResponse(status_code=status_code, content=body)


def make_status_token(payment_id: int) -> str:
    """Per-payment token that the payment page must present to read a
    payment's status. Payment IDs are sequential, so without this anyone
    could count through /paystack/status/1, 2, 3... and collect every
    customer's username and password. The token is an HMAC (one-way), so it
    can't be worked out from the ID. It is deliberately NOT the Paystack
    reference, because the reference is what the webhook trusts."""
    return hmac.new(
        ADMIN_API_KEY.encode(), f"status:{payment_id}".encode(), hashlib.sha256
    ).hexdigest()[:32]


@router.post("/pay")
def initiate_payment(package_id: int, phone_number: str, db: Session = Depends(get_db)):
    phone_number = phone_number.strip()
    if phone_number.startswith("0"):
        phone_number = "254" + phone_number[1:]
    elif phone_number.startswith("+"):
        phone_number = phone_number[1:]

    package = db.query(models.Package).filter(models.Package.id == package_id).first()
    if not package:
        return _error(404, "That package isn't available. Please go back and choose another.")

    with _pay_lock:
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        customer = db.query(models.Customer).filter(models.Customer.phone == phone_number).first()
        if customer:
            cutoff = now - timedelta(seconds=PENDING_WINDOW)
            open_prompt = db.query(models.Payment).filter(
                models.Payment.customer_id == customer.id,
                models.Payment.status == "pending",
                models.Payment.paid_at >= cutoff,
            ).all()
            if open_prompt:
                newest = max(p.paid_at for p in open_prompt)
                wait = max(1, int(PENDING_WINDOW - (now - newest).total_seconds()) + 1)
                return _error(
                    429,
                    "A payment prompt was already sent to this phone. Enter your M-Pesa PIN on it, "
                    f"or wait {wait} seconds before asking for another.",
                    wait,
                )
        else:
            customer = models.Customer(phone=phone_number)
            db.add(customer)
            db.commit()
            db.refresh(customer)

        payment = models.Payment(
            customer_id=customer.id,
            package_id=package_id,
            amount=package.price,
            status="pending"
        )
        db.add(payment)
        db.commit()
        db.refresh(payment)

        # Save the reference BEFORE calling Paystack, so every attempt is
        # traceable even when the call fails.
        reference = f"payment_{payment.id}_{uuid.uuid4().hex[:8]}"
        payment.checkout_request_id = reference
        db.commit()

    try:
        result = PaystackService().charge_mpesa(
            amount=package.price,
            phone_number=phone_number,
            reference=reference
        )
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
        # Outcome unknown: the prompt may still arrive and the webhook can still
        # confirm it, so keep the payment pending.
        print(f"[paystack] no answer from Paystack for payment {payment.id}: {e}")
        return {
            "message": "Request sent. If a prompt appears, enter your M-Pesa PIN.",
            "payment_id": payment.id,
            "status_token": make_status_token(payment.id),
            "status": None
        }
    except Exception as e:
        payment.status = "failed"
        db.commit()
        print(f"[paystack] charge refused for payment {payment.id}: {e}")
        if "Invalid phone number" in str(e):
            return _error(400, "That phone number was not accepted. Enter the number registered for M-Pesa, like 0712345678.")
        return _error(502, "The payment provider couldn't send an M-Pesa prompt to this number just now.")

    return {
        "message": "Check your phone to complete payment",
        "payment_id": payment.id,
        "status_token": make_status_token(payment.id),
        "status": (result.get("data") or {}).get("status")
    }


@router.post("/webhook")
async def paystack_webhook(request: dict, db: Session = Depends(get_db)):
    event = request.get("event")
    data = request.get("data", {})
    reference = data.get("reference")

    payment = db.query(models.Payment).filter(models.Payment.checkout_request_id == reference).first()
    if not payment:
        return {"status": "ignored"}

    if payment.activated:
        return {"status": "already_processed"}

    if event == "charge.success":
        payment.status = "success"
        db.commit()
        billing = BillingService(db)
        billing.activate_payment(payment.id)
    elif event in ("charge.failed",):
        payment.status = "failed"
        db.commit()

    return {"status": "received"}

@router.get("/status/{payment_id}")
def check_status(payment_id: int, t: str = "", db: Session = Depends(get_db)):
    # Same reply as "not found" so a wrong token reveals nothing.
    if not hmac.compare_digest(t.encode(), make_status_token(payment_id).encode()):
        return {"activated": False}

    payment = db.query(models.Payment).filter(models.Payment.id == payment_id).first()
    if not payment:
        return {"activated": False}

    return {
        "activated": payment.activated,
        "username": payment.customer.phone if payment.activated else None,
        "password": payment.hotspot_password if payment.activated else None
    }