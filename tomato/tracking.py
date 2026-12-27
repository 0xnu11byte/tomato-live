import asyncio
import json
import time

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from .auth import allow, identity
from .store import order, snapshot, transaction

router = APIRouter()


def read_state(oid, actor, cursor):
    with transaction(False) as db:
        data = snapshot(db, order(db, oid, actor))
        changes = [dict(r) for r in db.execute(
            "SELECT seq,status,at FROM events WHERE order_id=? AND seq>? ORDER BY seq",
            (oid, cursor))]
        return data, changes


@router.get("/api/orders/{oid}/track", response_class=StreamingResponse,
            responses={200: {"content": {"text/event-stream": {}}}})
async def track(oid: str, actor=Depends(identity)):
    allow(actor, "customer", "admin")
    first = await asyncio.to_thread(read_state, oid, actor, 0)

    async def stream():
        previous = None
        data, changes = first
        cursor = 0
        heartbeat = time.monotonic()
        while time.time() < actor["exp"]:
            if changes or previous != data:
                if changes:
                    cursor = changes[-1]["seq"]
                yield "data: " + json.dumps(dict(**data, changes=changes)) + "\n\n"
                previous = data
                heartbeat = time.monotonic()
            elif time.monotonic()-heartbeat >= 15:
                yield ": keepalive\n\n"
                heartbeat = time.monotonic()
            if data["status"] in ("DELIVERED", "CANCELLED"):
                return
            await asyncio.sleep(.5)
            data, changes = await asyncio.to_thread(read_state, oid, actor, cursor)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store, no-transform",
                                      "X-Accel-Buffering": "no"})
