"""Local multinomial Naive Bayes selects tools. Only templates render facts."""
import math
import re
import time
from collections import Counter

from fastapi import APIRouter, Depends
from pydantic import Field

from .responses import SupportReply
from .auth import Model, allow, identity
from .store import one, order, snapshot, transaction

router = APIRouter()
CORPUS = {
    "track": ["where is my order", "where is my rider", "show me the location",
              "order status", "track delivery", "when will it arrive", "eta please",
              "how far away is my food", "has it been delivered"],
    "delay": ["why is my order late", "why is it late", "what caused the delay",
              "why is delivery delayed", "taking too long", "what is the hold up",
              "still waiting", "reason for being slow"],
}


def tokens(text):
    return re.findall("[a-z]+", text.lower())


COUNTS = {label: Counter(tokens(" ".join(samples))) for label, samples in CORPUS.items()}
VOCAB = set.union(*(set(c) for c in COUNTS.values()))


def intent(question):
    words = [w for w in tokens(question) if w in VOCAB]
    def score(label):
        counts = COUNTS[label]
        return sum(math.log((counts[w]+1)/(counts.total()+len(VOCAB))) for w in words)
    return max(COUNTS, key=score)


class Ask(Model):
    order_id: str = Field(min_length=1, max_length=100)
    question: str = Field(min_length=1, max_length=500, pattern=r"\S")


def get_tracking(db, oid, actor):
    return snapshot(db, order(db, oid, actor))


def classify_delay(db, data):
    status = data["status"]
    age = time.time()-data["changed"]
    if status in ("CANCELLED", "DELIVERED"):
        return "closed"
    if status == "PLACED":
        return "awaiting_restaurant" if data["paid"] else "awaiting_payment"
    if status == "ACCEPTED":
        return "long_preparation" if age > 1200 else "preparing"
    if not data["rider_id"]:
        pending = one(db, """SELECT 1 FROM offers WHERE order_id=?
                      AND state='pending' AND expires>?""", data["id"], time.time())
        return "awaiting_rider_response" if pending else "searching_for_rider"
    if not data["rider_online"]:
        return "stale_rider_location"
    if status == "READY":
        return "long_pickup" if age > 600 else "awaiting_pickup"
    return "long_transit" if age > 1800 else "in_transit"


@router.post("/api/support/ask", response_model=SupportReply)
def ask(body: Ask, actor=Depends(identity)):
    allow(actor, "customer", "admin")
    label = intent(body.question)
    with transaction(False) as db:
        data = get_tracking(db, body.order_id, actor)
        reason = classify_delay(db, data)
    answer = f"Your order is {data['status']}. "
    if label == "delay":
        answer += f"Current signal — {reason.replace('_',' ')}. No further cause is confirmed. "
    if data["rider_online"]:
        location = data["rider_location"]
        answer += f"Last rider position ({location['lat']}, {location['lng']}). "
        answer += f"Estimated arrival in {math.ceil(data['eta_seconds']/60)} minutes."
    elif reason != "closed":
        answer += "No live ETA is available."
    return dict(answer=answer.strip(), intent=label, delay_reason=reason,
                tools=["get_tracking", "classify_delay"], order=data)
