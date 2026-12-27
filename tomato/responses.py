"""Wire models for Swagger and runtime response validation."""
from pydantic import BaseModel

from .auth import Point


class Location(Point):
    seen_at: float


class OrderView(BaseModel):
    id: str
    customer_id: str
    restaurant_id: str
    status: str
    rider_id: str | None
    total: int
    paid: bool
    created: float
    changed: float
    delivery_location: Point
    rider_location: Location | None
    rider_online: bool
    eta_seconds: int | None


class Offer(BaseModel):
    offer_id: str
    order_id: str
    expires: float


class Inbox(BaseModel):
    offers: list[Offer]


class Credentials(BaseModel):
    id: str
    token: str


class Rider(Credentials):
    capacity: int


class Actors(BaseModel):
    riders: list[Rider]
    customers: list[Credentials]
    restaurants: list[Credentials]


class SupportReply(BaseModel):
    answer: str
    intent: str
    delay_reason: str
    tools: list[str]
    order: OrderView


class Problem(BaseModel):
    code: int
    message: str


class Failure(BaseModel):
    error: Problem
