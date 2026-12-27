import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

os.environ.update(JWT_SECRET=uuid4().hex, ENABLE_EVAL="1",
                  WEBHOOK_SECRET="whsec_aiopen_r2_test")
from fastapi.testclient import TestClient

from simulate import CENTER, headers, sign
from tomato.main import app
from tomato.store import transaction
from tomato.auth import issue
from tomato.tracking import read_state


class LiveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(folder.cleanup)
        os.environ["DB_PATH"] = folder.name+"/test.db"
        self.api = self.enterContext(TestClient(app))
        group = self.api.post("/api/eval/actors", json=dict(customers=2, restaurants=1,
                              riders=2, rider_capacity=1, near=CENTER)).json()
        self.a, self.b = group["riders"]
        self.shop = group["restaurants"][0]
        self.c, self.other = group["customers"]
        self.loc(self.b, 13.00)

    def loc(self, rider, lat):
        r = self.api.post(f"/api/riders/{rider['id']}/location", headers=headers(rider),
                          json=dict(lat=lat, lng=CENTER["lng"]))
        self.assertEqual(r.status_code, 200)

    def create(self, key="first", total=200):
        return self.api.post("/api/orders", headers={**headers(self.c), "Idempotency-Key": key},
                             json={"restaurant_id": self.shop["id"], "total": total})

    def status(self, oid, status, actor=None):
        return self.api.post(f"/api/orders/{oid}/status", headers=headers(actor or self.shop),
                             json={"status": status})

    def payment(self, oid, amount=200, ts=None, corrupt=False):
        raw = json.dumps(dict(type="payment.succeeded", id="event"+oid,
                             data=dict(order_id=oid, amount=amount))).encode()
        return self.api.post("/api/payments/webhook", content=raw+(b" " if corrupt else b""),
                             headers=sign(raw,ts))

    def ready(self, key="first"):
        oid = self.create(key).json()["id"]
        self.assertEqual(self.payment(oid).status_code, 200)
        for state in ("ACCEPTED", "READY"):
            self.assertEqual(self.status(oid, state).status_code, 200)
        return oid

    def inbox(self, rider):
        return self.api.get(f"/api/riders/{rider['id']}/offers",
                            headers=headers(rider)).json()["offers"]

    def wait_offer(self, rider):
        for _ in range(100):
            found = self.inbox(rider)
            if found:
                return found[0]
            time.sleep(.05)
        self.fail("Missing offer")

    def accept(self, rider, offer):
        return self.api.post(f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                             headers=headers(rider))

    def test_payment_and_identity(self):
        with ThreadPoolExecutor(8) as pool:
            ids = {r.json()["id"] for r in pool.map(lambda _: self.create(), range(16))}
        self.assertEqual(len(ids), 1)
        oid = ids.pop()
        self.assertEqual(self.create(total=201).status_code, 409)
        path = "/api/orders/"+oid
        self.assertEqual(self.api.get(path).status_code, 401)
        self.assertEqual(self.api.get(path, headers=headers(self.other)).status_code, 403)
        self.assertEqual(self.status(oid,"ACCEPTED").status_code, 409)
        self.assertEqual(self.payment(oid, corrupt=True).status_code, 401)
        self.assertEqual(self.payment(oid, ts=1).status_code, 401)
        self.assertEqual(self.payment(oid, amount=20).status_code, 422)
        self.assertEqual(self.payment(oid).status_code, 200)
        self.assertEqual(self.payment(oid).status_code, 409)
        self.assertEqual(self.status(oid,"READY").status_code, 409)
        self.assertEqual(self.status(oid,"CANCELLED",self.c).status_code, 200)
        self.assertEqual(self.status(oid,"ACCEPTED").status_code, 409)

    def test_race_capacity_eta_and_delivery(self):
        oid = self.ready()
        offer = self.wait_offer(self.a)
        self.assertEqual(offer["order_id"], oid)
        self.ready("next")
        self.assertEqual(len(self.inbox(self.a)), 1)
        self.assertTrue(self.wait_offer(self.b))
        with ThreadPoolExecutor(10) as pool:
            codes = list(pool.map(lambda _: self.accept(self.a,offer).status_code, range(20)))
        self.assertEqual(codes.count(200), 1)
        self.assertEqual(codes.count(409), 19)
        self.assertEqual(self.status(oid,"PICKED_UP",self.b).status_code,403)
        self.status(oid,"PICKED_UP",self.a)
        self.loc(self.a,12.99)
        actor = {"sub":self.c["id"],"role":"customer"}
        first, events = read_state(oid,actor,0)
        self.loc(self.a,12.98)
        second, _ = read_state(oid,actor,events[-1]["seq"])
        self.assertLess(second["eta_seconds"],first["eta_seconds"])
        self.assertEqual(self.status(oid,"CANCELLED").status_code,409)
        self.assertEqual(self.status(oid,"DELIVERED",self.a).status_code,200)
        stream = self.api.get(f"/api/orders/{oid}/track",headers=headers(self.c))
        self.assertEqual(json.loads(stream.text[6:])["status"],"DELIVERED")

    def test_timeout_reassign(self):
        oid = self.ready()
        old = self.wait_offer(self.a)
        self.assertAlmostEqual(old["expires"]-time.time(),30,delta=2)
        with transaction() as db:
            db.execute("UPDATE offers SET expires=?", (time.time()-.1,))
            db.execute("UPDATE queue SET due=1")
        self.assertEqual(self.accept(self.a,old).status_code,409)
        new = self.wait_offer(self.b)
        self.assertEqual(new["order_id"],oid)
        self.assertEqual(self.status(oid,"CANCELLED").status_code,200)
        self.assertEqual(self.accept(self.b,new).status_code,409)

    def test_offline_radius_support(self):
        with transaction() as db:
            db.execute("UPDATE actors SET seen=? WHERE id=?", (time.time()-61,self.a["id"]))
        self.loc(self.b,14)
        oid = self.ready()
        time.sleep(.4)
        self.assertFalse(self.inbox(self.a) or self.inbox(self.b))
        def ask(user):
            return self.api.post("/api/support/ask", headers=headers(user),
                                 json={"order_id":oid,"question":"why is it late?"})
        self.assertEqual(ask(self.other).status_code,403)
        result = ask(self.c).json()
        self.assertEqual(result["delay_reason"],"searching_for_rider")
        self.assertEqual(result["intent"],"delay")
        self.assertIn("READY",result["answer"])
        self.loc(self.a,12.97)
        self.assertTrue(self.wait_offer(self.a))

    def test_validation_admin_and_docs(self):
        admin = {"token":issue("admin",uuid4().hex)}
        data = dict(role="customer", near=CENTER)
        for actor,code in [(self.c,403),(admin,200)]:
            self.assertEqual(self.api.post("/api/admin/actors", headers=headers(actor),
                                           json=data).status_code,code)
        self.assertIn("error",self.create(total=-2).json())
        self.assertEqual(self.api.get("/docs").status_code,200)
        self.assertIn("/api/support/ask",self.api.get("/openapi.json").json()["paths"])

    def test_batched_route_and_rate_limit(self):
        with transaction() as db:
            db.execute("UPDATE actors SET capacity=2 WHERE id=?", (self.a["id"],))
        ids = {self.ready(), self.ready("second")}
        for _ in range(2):
            self.assertEqual(self.accept(self.a, self.wait_offer(self.a)).status_code, 200)
        path = f"/api/riders/{self.a['id']}/route"
        stops = self.api.get(path, headers=headers(self.a)).json()["stops"]
        self.assertEqual(len(stops),3)
        self.assertEqual(set(stops[0]["order_ids"]),ids)
        self.assertEqual({s["order_ids"][0] for s in stops[1:]},ids)
        from tomato.auth import limit, windows
        for _ in range(1200 - len(windows[self.a["id"]])):
            limit(self.a["id"])
        self.assertEqual(self.api.get(path, headers=headers(self.a)).status_code,429)
