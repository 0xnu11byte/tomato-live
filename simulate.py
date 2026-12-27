"""Run against an isolated evaluation database. All operations use public HTTP endpoints."""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import time
from collections import Counter
from uuid import uuid4

import httpx

CENTER = {"lat": 12.9716, "lng": 77.5946}


def sign(body, timestamp=None):
    ts = str(timestamp or int(time.time()))
    key = os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test").encode()
    digest = hmac.new(key, ts.encode()+b"."+body, hashlib.sha256).hexdigest()
    return {"X-Signature": f"t={ts},v1={digest}", "Content-Type": "application/json"}


def headers(actor):
    return {"Authorization": "Bearer "+actor["token"]}


async def simulate(args):
    started = time.monotonic()
    assigned, completed, created = set(), set(), set()
    active = Counter()
    peak = Counter()
    gate = asyncio.Semaphore(32)
    async with httpx.AsyncClient(base_url=args.url.rstrip("/")+"/api/", timeout=30, trust_env=False) as client:
        async def call(path, actor=None, method="POST", conflict=False, **kwargs):
            hdr = kwargs.pop("headers", {})
            if actor:
                hdr.update(headers(actor))
            async with gate:
                res = await client.request(method, path, headers=hdr, **kwargs)
            if conflict and res.status_code == 409:
                return None
            if res.is_error:
                raise RuntimeError((path, res.status_code, res.text[:300]))
            return res.json()

        group = await call("eval/actors", json=dict(riders=100, restaurants=5,
                           customers=100, near=CENTER, rider_capacity=2))

        async def place(i):
            shop = group["restaurants"][i%5]
            customer = group["customers"][i%100]
            row = await call("orders", customer, headers={"Idempotency-Key": uuid4().hex},
                             json=dict(restaurant_id=shop["id"], total=500,
                                       delivery_location={"lat": 12.99, "lng": 77.61}))
            oid = row["id"]
            assert oid not in created
            created.add(oid)
            raw = json.dumps(dict(id=uuid4().hex, type="payment.succeeded",
                             data=dict(order_id=oid, amount=row["total"]))).encode()
            await call("payments/webhook", content=raw, headers=sign(raw))
            for status in ("ACCEPTED", "READY"):
                await call(f"orders/{oid}/status", shop, json={"status": status})

        async def deliver(actor, offer):
            rid, oid = actor["id"], offer["order_id"]
            path = f"riders/{rid}/offers/{offer['offer_id']}/accept"
            results = await asyncio.gather(*(call(path, actor, conflict=True)
                                             for _ in range(2 if args.race else 1)))
            winners = [r for r in results if r]
            assert len(winners) == 1 and winners[0]["rider_id"] == rid
            assert oid in created and oid not in assigned and winners[0]["id"] == oid
            assigned.add(oid)
            active[rid] += 1
            peak[rid] = max(peak[rid], active[rid])
            assert active[rid] <= actor["capacity"]
            await asyncio.sleep(.5)
            for status in ("PICKED_UP", "DELIVERED"):
                result = await call(f"orders/{oid}/status", actor, json={"status": status})
                assert result["status"] == status
            active[rid] -= 1
            completed.add(oid)

        async def move(actor):
            loc = dict(CENTER)
            while len(completed) < args.orders:
                for k in loc:
                    loc[k] += random.uniform(-.001, .001)
                await call(f"riders/{actor['id']}/location", actor, json=loc)
                await asyncio.sleep(5)

        async def ride(actor):
            while len(completed) < args.orders:
                inbox = await call(f"riders/{actor['id']}/offers", actor, "GET")
                await asyncio.gather(*(deliver(actor, x) for x in inbox["offers"]))
                await asyncio.sleep(.6)

        async with asyncio.timeout(args.timeout):
            await asyncio.gather(*(move(a) for a in group["riders"]),
                                 *(ride(a) for a in group["riders"]),
                                 *(place(i) for i in range(args.orders)))
        assert created == assigned == completed and not any(active.values())
        print(f"{len(completed)} delivered, {len(assigned)} unique assignments, "
              f"peak load {max(peak.values())}, elapsed {time.monotonic()-started:.2f}s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--race", action="store_true")
    parser.add_argument("--timeout", type=int, default=120)
    asyncio.run(simulate(parser.parse_args()))
