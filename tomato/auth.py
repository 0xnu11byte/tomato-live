import os
import time
from collections import deque
from threading import Lock
from typing import Literal
from uuid import uuid4

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from .store import require

SECRET = os.environ["JWT_SECRET"]
if len(SECRET) < 32:
    raise ValueError("JWT_SECRET must be at least 32 characters")

Role = Literal["customer", "restaurant", "rider", "admin"]
bearer = HTTPBearer(auto_error=False)
windows = {}
lock = Lock()


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Point(Model):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class Actor(Model):
    role: Role
    near: Point
    capacity: int = Field(default=2, ge=1, le=20)


def issue(role, uid):
    now = int(time.time())
    return jwt.encode(dict(sub=uid, role=role, iat=now, exp=now+86400,
                           iss="tomato", aud="tomato-api"), SECRET, algorithm="HS256")


def provision(db, actor):
    uid = uuid4().hex
    near = actor.near
    rider = actor.role == "rider"
    db.execute("INSERT INTO actors(id,role,capacity,lat,lng,seen) VALUES(?,?,?,?,?,?)",
               (uid, actor.role, actor.capacity if rider else 0, near.lat, near.lng, None))
    result = dict(id=uid, token=issue(actor.role, uid))
    if rider:
        result["capacity"] = actor.capacity
        ping(db, uid, near)
    return result


def ping(db, uid, p):
    pk = db.execute("""UPDATE actors SET lat=?,lng=?,seen=?
        WHERE id=? AND role='rider' RETURNING pk""",
        (p.lat, p.lng, time.time(), uid)).fetchone()
    require(pk, 404, "Rider not found")
    db.execute("INSERT OR REPLACE INTO geo VALUES(?,?,?,?,?)",
               (pk[0], p.lat, p.lat, p.lng, p.lng))


def limit(key, maximum=1200):
    with lock:
        now = time.monotonic()
        if len(windows) > 10000:
            for k in list(windows):
                if windows[k][-1] <= now-60:
                    del windows[k]
        hits = windows.setdefault(key, deque())
        while hits and hits[0] <= now-60:
            hits.popleft()
        require(len(hits) < maximum, 429, "Rate limit exceeded")
        hits.append(now)


async def identity(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    require(credentials, 401, "Bearer token required")
    try:
        actor = jwt.decode(credentials.credentials, SECRET, algorithms=["HS256"],
                           issuer="tomato", audience="tomato-api",
                           options={"require": ["exp", "iat", "sub", "role"]})
    except jwt.InvalidTokenError:
        require(False, 401, "Invalid or expired token")
    limit(actor["sub"])
    return actor


def allow(actor, *roles):
    require(actor["role"] in roles, 403, "Role forbidden")


def own(actor, rid):
    allow(actor, "rider")
    require(actor["sub"] == rid, 403, "Wrong rider")


if __name__ == "__main__":
    print(issue("admin", uuid4().hex))
