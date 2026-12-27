import asyncio
import logging
import math
import os
import time
from uuid import uuid4

from .store import distance, one, order, record, require, transaction

RADIUS = float(os.getenv("RADIUS_METERS", "5000"))
assert 0 < RADIUS <= 100000


def load(db, rid, now):
    return one(db, """SELECT
      (SELECT count(*) FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')) +
      (SELECT count(*) FROM offers WHERE rider_id=? AND state='pending' AND expires>?)""",
               rid,rid,now)[0]


def nearest(db, oid, shop, now):
    # Bounding box first, then great-circle distance. Split at the date line.
    dy = RADIUS/111000
    edge = abs(shop["lat"])+dy
    dx = 180 if edge >= 90 else min(180, dy/math.cos(math.radians(edge)))
    candidates = []
    for center in (shop["lng"], shop["lng"]-360, shop["lng"]+360):
        if center+dx < -180 or center-dx > 180:
            continue
        rows = db.execute("""SELECT a.* FROM geo g CROSS JOIN actors a ON a.pk=g.pk
            WHERE g.north>=? AND g.south<=? AND g.east>=? AND g.west<=? AND seen>?""",
            (shop["lat"]-dy,shop["lat"]+dy,center-dx,center+dx,now-60))
        for r in rows:
            d = distance(shop,r)
            if d <= RADIUS:
                candidates.append((d,r["id"],r["capacity"]))
    fallback = None
    for _, rid, capacity in sorted(candidates):
        if load(db,rid,now) >= capacity:
            continue
        last = one(db,"SELECT max(expires) FROM offers WHERE order_id=? AND rider_id=?",oid,rid)[0]
        if last is None:
            return rid
        if fallback is None or last < fallback[0]:
            fallback = (last,rid)
    return fallback and fallback[1]


def dispatch_one():
    with transaction() as db:
        now = time.time()
        job = one(db,"SELECT order_id FROM queue WHERE due<=? ORDER BY due LIMIT 1",now)
        if not job:
            return False
        oid = job[0]
        row = order(db,oid)
        db.execute("DELETE FROM queue WHERE order_id=?", (oid,))
        if row["status"] != "READY" or row["rider_id"]:
            return True
        db.execute("UPDATE offers SET state='expired' WHERE order_id=? AND state='pending' AND expires<=?",
                   (oid,now))
        shop = one(db,"SELECT * FROM actors WHERE id=?",row["restaurant_id"])
        rid = nearest(db,oid,shop,now)
        due = time.time() + (30 if rid else 2)
        if rid:
            db.execute("INSERT INTO offers VALUES(?,?,?,?,'pending')",(uuid4().hex,oid,rid,due))
        db.execute("INSERT INTO queue VALUES(?,?)",(oid,due))
        return True


def accept(db, rid, offer_id):
    now = time.time()
    offer = one(db,"SELECT * FROM offers WHERE offer_id=? AND rider_id=?",offer_id,rid)
    require(offer,404,"Offer not found")
    require(offer["state"]=="pending" and offer["expires"]>now,409,"Offer closed")
    rider = one(db,"SELECT * FROM actors WHERE id=?",rid)
    require(rider["seen"]>now-60,409,"Rider offline")
    # This pending offer already counts toward load.
    require(load(db,rid,now)<=rider["capacity"],409,"Capacity exceeded")
    oid = offer["order_id"]
    result = db.execute("""UPDATE orders SET rider_id=?, changed=?
        WHERE id=? AND status='READY' AND rider_id IS NULL""",(rid,now,oid))
    require(result.rowcount==1,409,"Order unavailable")
    db.execute("UPDATE offers SET state='accepted' WHERE offer_id=?",(offer_id,))
    db.execute("DELETE FROM queue WHERE order_id=?",(oid,))
    record(db,oid,"READY",now)
    return order(db,oid)


async def worker():
    while True:
        try:
            if not await asyncio.to_thread(dispatch_one):
                await asyncio.sleep(.15)
        except Exception:
            logging.exception("Dispatch failed, job retained")
            await asyncio.sleep(1)
