import math
import os
import sqlite3
from queue import LifoQueue, Empty, Full
import threading
import time
from contextlib import contextmanager

from fastapi import HTTPException

SCHEMA = """
CREATE TABLE IF NOT EXISTS actors(
 pk INTEGER PRIMARY KEY, id TEXT UNIQUE, role TEXT, capacity INTEGER,
 lat REAL, lng REAL, seen REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS geo USING rtree(pk,south,north,west,east);
CREATE TABLE IF NOT EXISTS orders(
 id TEXT PRIMARY KEY, customer_id TEXT, restaurant_id TEXT, rider_id TEXT,
 status TEXT, total INTEGER, paid INTEGER DEFAULT 0, lat REAL, lng REAL,
 created REAL, changed REAL, idem TEXT, payload TEXT,
 UNIQUE(customer_id,idem));
CREATE INDEX IF NOT EXISTS load ON orders(rider_id,status);
CREATE TABLE IF NOT EXISTS payments(id TEXT PRIMARY KEY, order_id TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS queue(order_id TEXT PRIMARY KEY, due REAL);
CREATE INDEX IF NOT EXISTS schedule ON queue(due);
CREATE TABLE IF NOT EXISTS offers(
 offer_id TEXT PRIMARY KEY, order_id TEXT, rider_id TEXT, expires REAL, state TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS exclusive ON offers(order_id)
 WHERE state IN ('pending','accepted');
CREATE INDEX IF NOT EXISTS inbox ON offers(rider_id,state,expires);
CREATE INDEX IF NOT EXISTS attempts ON offers(order_id,rider_id,expires);
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY, order_id TEXT, status TEXT, at REAL);
CREATE INDEX IF NOT EXISTS history ON events(order_id,seq);
"""
lock = threading.Lock()
pool = LifoQueue(maxsize=40)


def connect():
    db = sqlite3.connect(os.getenv("DB_PATH", "tomato.db"), timeout=10,
                         check_same_thread=False, isolation_level=None, cached_statements=64)
    db.row_factory = sqlite3.Row
    return db


def drain():
    while True:
        try:
            pool.get_nowait().close()
        except Empty:
            return


def initialize():
    drain()
    db = connect()
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
    finally:
        db.close()


@contextmanager
def transaction(write=True):
    from contextlib import nullcontext
    with lock if write else nullcontext():
        try:
            db = pool.get_nowait()
        except Empty:
            db = connect()
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.rollback()
            try:
                pool.put_nowait(db)
            except Full:
                db.close()


def one(db, sql, *args):
    return db.execute(sql, args).fetchone()


def require(ok, code, message):
    if not ok:
        raise HTTPException(code, message)


def order(db, oid, actor=None):
    row = one(db, "SELECT * FROM orders WHERE id=?", oid)
    require(row, 404, "Order not found")
    if actor and actor["role"] != "admin":
        require(row[actor["role"] + "_id"] == actor["sub"], 403, "Access denied")
    return row


def record(db, oid, status, now):
    db.execute("INSERT INTO events(order_id,status,at) VALUES(?,?,?)", (oid,status,now))


def distance(a, b):
    x, y = math.radians(a["lat"]), math.radians(b["lat"])
    delta = math.radians(a["lng"] - b["lng"])
    h = math.sin((x-y)/2)**2 + math.cos(x)*math.cos(y)*math.sin(delta/2)**2
    return 12742000 * math.asin(math.sqrt(min(1,h)))


def point(row):
    return dict(lat=row["lat"], lng=row["lng"])


def snapshot(db, row):
    data = {k: row[k] for k in ("id","customer_id","restaurant_id","status",
                               "rider_id","total","created","changed")}
    data.update(paid=bool(row["paid"]), delivery_location=point(row),
                rider_location=None, eta_seconds=None, rider_online=False)
    if row["rider_id"] and row["status"] in ("READY","PICKED_UP"):
        rider = one(db, "SELECT * FROM actors WHERE id=?", row["rider_id"])
        data["rider_online"] = rider["seen"] > time.time()-60
        data["rider_location"] = dict(**point(rider), seen_at=rider["seen"])
        if data["rider_online"]:
            from .routes import plan
            previous = rider
            meters = 0
            for stop in plan(db, row["rider_id"]):
                meters += distance(previous, stop["location"])
                if stop["action"] == "pickup":
                    meters += 300  # 75 seconds pickup time
                elif row["id"] in stop["order_ids"]:
                    break
                else:
                    meters += 120  # 30 seconds at an earlier delivery
                previous = stop["location"]
            data["eta_seconds"] = math.ceil(meters*1.25/5)
    elif row["status"] == "DELIVERED":
        data["eta_seconds"] = 0
    return data
