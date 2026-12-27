"""Exercise a live SSE connection and optionally wait for actual offer expiry."""
import argparse
import json
import time
from uuid import uuid4

import httpx

from simulate import CENTER, headers, sign


def smoke(url, expire):
    with httpx.Client(base_url=url.rstrip("/")+"/api/", timeout=15, trust_env=False) as client:
        def post(path, actor=None, **kw):
            hdr = kw.pop("headers", {})
            if actor:
                hdr.update(headers(actor))
            return client.post(path, headers=hdr, **kw).raise_for_status().json()

        group = post("eval/actors", json=dict(customers=1, restaurants=1, riders=2,
                                             near=CENTER, rider_capacity=2))
        shop, customer = group["restaurants"][0], group["customers"][0]
        a, b = group["riders"]

        def move(rider, lat):
            post(f"riders/{rider['id']}/location", rider, json=dict(lat=lat,lng=CENTER["lng"]))

        def next_offer(rider):
            for _ in range(50):
                path = f"riders/{rider['id']}/offers"
                offers = client.get(path, headers=headers(rider)).raise_for_status().json()["offers"]
                for offer in offers:
                    if offer["order_id"] == oid:
                        return path+"/"+offer["offer_id"]+"/accept"
                time.sleep(.2)
            raise AssertionError("Expected offer missing. Use a clean evaluation database.")

        move(b,12.99)
        oid = post("orders", customer, headers={"Idempotency-Key":uuid4().hex},
                   json=dict(total=120, restaurant_id=shop["id"]))["id"]
        raw = json.dumps(dict(id=uuid4().hex, type="payment.succeeded",
                              data=dict(order_id=oid, amount=120))).encode()
        post("payments/webhook", content=raw, headers=sign(raw))
        path = "orders/"+oid
        for state in ("ACCEPTED", "READY"):
            post(path+"/status", shop, json=dict(status=state))
        offer = next_offer(a)
        if expire:
            time.sleep(31)
            assert client.post(offer, headers=headers(a)).status_code == 409
            offer, a = next_offer(b), b
            print("Expired offer rejected and reassigned")
        post(offer, a)
        with client.stream("GET", path+"/track", headers=headers(customer)) as stream:
            stream.raise_for_status()
            events = (json.loads(line[6:]) for line in stream.iter_lines() if line.startswith("data: "))
            assert next(events)["status"] == "READY"
            move(a,12.98)
            post(path+"/status", a, json=dict(status="PICKED_UP"))
            picked = next(e for e in events if e["status"] == "PICKED_UP")
            move(a,12.975)
            moved = next(events)
            assert moved["rider_location"]["lat"] == 12.975
            assert moved["eta_seconds"] < picked["eta_seconds"]
            result = post("support/ask", customer, json=dict(order_id=oid, question="Where is my order?"))
            assert result["intent"] == "track" and "PICKED_UP" in result["answer"]
            post(path+"/status", a, json=dict(status="DELIVERED"))
            assert next(events)["status"] == "DELIVERED"
            print("Live SSE, ETA, support and delivery passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--expire", action="store_true")
    opts = parser.parse_args()
    smoke(opts.url, opts.expire)
