import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager, suppress

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.exceptions import HTTPException

from . import dispatch, orders, support, tracking, routes
from .responses import OrderView, Actors, Inbox, Failure
from .auth import Actor, Model, Point, allow, identity, limit, own, ping, provision
from .store import drain, initialize, require, snapshot, transaction


@asynccontextmanager
async def lifespan(app):
    initialize()
    task = asyncio.create_task(dispatch.worker())
    app.state.worker = task
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        drain()


app = FastAPI(title="Tomato Live", version="1.0", lifespan=lifespan,
              responses={code: {"model": Failure} for code in (401, 403, 404, 409, 422, 429)})
for module in (orders, tracking, support, routes):
    app.include_router(module.router)


def error(code, message):
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=code)


@app.exception_handler(HTTPException)
async def http_error(request, exc):
    return error(exc.status_code, exc.detail)


@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    problem = exc.errors()[0]
    return error(422, ".".join(map(str, problem["loc"])) + " — " + problem["msg"])


@app.exception_handler(Exception)
async def unexpected(request, exc):
    logging.exception("Unhandled error")
    return error(500, "Internal error")


@app.get("/health")
def health(request: Request):
    with transaction(False) as db:
        db.execute("SELECT 1 FROM queue LIMIT 1")
    require(not request.app.state.worker.done(), 503, "Worker stopped")
    return {"ok": True}


class Seed(Model):
    riders: int = Field(ge=0, le=500)
    customers: int = Field(ge=0, le=500)
    restaurants: int = Field(ge=0, le=500)
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=20)


@app.post("/api/eval/actors", response_model=Actors)
def seed(body: Seed):
    require(os.getenv("ENABLE_EVAL") == "1", 404, "Not found")
    limit("eval", 60)
    with transaction() as db:
        return {role+"s": [provision(db, Actor(role=role, near=body.near,
                                               capacity=body.rider_capacity))
                           for _ in range(getattr(body, role+"s"))]
                for role in ("customer", "restaurant", "rider")}


@app.post("/api/admin/actors")
def add_actor(body: Actor, actor=Depends(identity)):
    allow(actor, "admin")
    with transaction() as db:
        return provision(db, body)


@app.post("/api/riders/{rid}/location")
def location(rid: str, body: Point, actor=Depends(identity)):
    own(actor, rid)
    with transaction() as db:
        ping(db, rid, body)
    return {"ok": True}


@app.get("/api/riders/{rid}/offers", response_model=Inbox)
def offers(rid: str, actor=Depends(identity)):
    own(actor, rid)
    with transaction(False) as db:
        rows = db.execute("""SELECT offer_id,order_id,expires FROM offers
              WHERE rider_id=? AND state='pending' AND expires>? ORDER BY expires""",
              (rid, time.time()))
        return {"offers": [dict(r) for r in rows]}


@app.post("/api/riders/{rid}/offers/{offer_id}/accept", response_model=OrderView)
def accept(rid: str, offer_id: str, actor=Depends(identity)):
    own(actor, rid)
    with transaction() as db:
        return snapshot(db, dispatch.accept(db, rid, offer_id))
