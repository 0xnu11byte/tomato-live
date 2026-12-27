import hashlib
import hmac
import os
import re
import time
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, Request
from pydantic import Field, ValidationError
from starlette.concurrency import run_in_threadpool

from .responses import OrderView
from .auth import Model, Point, allow, identity
from .store import one, order, record, require, snapshot, transaction

router = APIRouter(prefix="/api")
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"].encode()
if not WEBHOOK_SECRET:
    raise ValueError("Empty webhook secret")


class Item(Model):
    name: str = Field(min_length=1, max_length=100)
    quantity: int = Field(ge=1, le=1000)
    price: int = Field(gt=0, le=100000000)


class Create(Model):
    restaurant_id: str = Field(min_length=1, max_length=100)
    delivery_location: Point | None = None
    total: int | None = Field(default=None, gt=0, le=10**13)
    items: list[Item] = Field(default_factory=list, max_length=100)


class Change(Model):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class Payment(Model):
    order_id: str = Field(min_length=1, max_length=100)
    amount: int = Field(gt=0, le=10**13)


class Event(Model):
    id: str = Field(min_length=1, max_length=200)
    type: Literal["payment.succeeded"]
    data: Payment


@router.post("/orders", status_code=201, response_model=OrderView)
def create(body: Create, actor=Depends(identity),
           idempotency_key: str = Header(min_length=1, max_length=128, pattern=r"^\S+$")):
    allow(actor, "customer")
    uid = actor["sub"]
    payload = body.model_dump_json()
    amount = sum(i.price*i.quantity for i in body.items) or body.total
    require(amount and body.total in (None, amount), 422, "Missing or inconsistent total")
    with transaction() as db:
        previous = one(db, "SELECT * FROM orders WHERE customer_id=? AND idem=?", uid, idempotency_key)
        if previous:
            require(previous["payload"] == payload, 409, "Key reused with different order")
            return snapshot(db, previous)
        require(one(db, "SELECT 1 FROM actors WHERE id=? AND role='restaurant'", body.restaurant_id),
                404, "Restaurant not found")
        dest = body.delivery_location or Point(**dict(one(db, "SELECT lat,lng FROM actors WHERE id=?", uid)))
        oid, now = uuid4().hex, time.time()
        db.execute("""INSERT INTO orders(id,customer_id,restaurant_id,status,total,lat,lng,
                     created,changed,idem,payload) VALUES(?,?,?,'PLACED',?,?,?,?,?,?,?)""",
                   (oid, uid, body.restaurant_id, amount, dest.lat, dest.lng,
                    now, now, idempotency_key, payload))
        record(db, oid, "PLACED", now)
        return snapshot(db, order(db, oid))


@router.get("/orders/{oid}", response_model=OrderView)
def get_order(oid: str, actor=Depends(identity)):
    with transaction(False) as db:
        return snapshot(db, order(db, oid, actor))


STEPS = {
    "ACCEPTED": ("PLACED", "restaurant"),
    "READY": ("ACCEPTED", "restaurant"),
    "PICKED_UP": ("READY", "rider"),
    "DELIVERED": ("PICKED_UP", "rider"),
}


@router.post("/orders/{oid}/status", response_model=OrderView)
def transition(oid: str, body: Change, actor=Depends(identity)):
    target = body.status
    with transaction() as db:
        row = order(db, oid, actor)
        now = time.time()
        if target == "CANCELLED":
            allow(actor, "customer", "restaurant", "admin")
            allowed = ("PLACED", "ACCEPTED") if actor["role"] == "customer" else ("PLACED", "ACCEPTED", "READY")
            require(row["status"] in allowed, 409, "Too late to cancel")
            db.execute("DELETE FROM queue WHERE order_id=?", (oid,))
            db.execute("UPDATE offers SET state='cancelled' WHERE order_id=? AND state IN ('pending','accepted')", (oid,))
        else:
            source, role = STEPS[target]
            allow(actor, role, "admin")
            require(row["status"] == source, 409, "Illegal transition")
            require(row["paid"], 409, "Payment required")
            if role == "rider":
                require(row["rider_id"], 409, "No rider assigned")
            if target == "READY":
                db.execute("INSERT INTO queue VALUES(?,?)", (oid, now))
        db.execute("UPDATE orders SET status=?,changed=? WHERE id=?", (target, now, oid))
        record(db, oid, target, now)
        return snapshot(db, order(db, oid))


def settle(event):
    with transaction() as db:
        require(not one(db, "SELECT 1 FROM payments WHERE id=?", event.id), 409, "Event replay")
        row = order(db, event.data.order_id)
        require(row["total"] == event.data.amount, 422, "Amount mismatch")
        require(not row["paid"] and row["status"] == "PLACED", 409, "Payment closed")
        db.execute("INSERT INTO payments VALUES(?,?)", (event.id, row["id"]))
        db.execute("UPDATE orders SET paid=1 WHERE id=?", (row["id"],))
        return {"received": True}


@router.post("/payments/webhook", openapi_extra={"requestBody": {
    "required": True, "content": {"application/json": {"schema": {
        "example": {"id": "evt1", "type": "payment.succeeded",
                    "data": {"order_id": "id", "amount": 500}}}}}}})
async def webhook(request: Request, x_signature: str = Header(default="")):
    raw = await request.body()
    match = re.fullmatch(r"t=([0-9]{1,12}),v1=([a-fA-F0-9]{64})", x_signature)
    require(match and abs(time.time()-int(match[1])) <= 300, 401, "Invalid or stale signature")
    digest = hmac.new(WEBHOOK_SECRET, match[1].encode()+b"."+raw, hashlib.sha256)
    require(hmac.compare_digest(digest.hexdigest(), match[2].lower()), 401, "Invalid signature")
    try:
        event = Event.model_validate_json(raw)
    except ValidationError:
        require(False, 422, "Invalid payment event")
    return await run_in_threadpool(settle, event)
