"""Group co-located pickups and visit the closer of two drops first."""
from fastapi import APIRouter, Depends

from .auth import identity, own
from .store import distance, one, point, transaction

router = APIRouter()


def plan(db, rid):
    rows = db.execute("""SELECT * FROM orders WHERE rider_id=?
        AND status IN ('READY','PICKED_UP') ORDER BY changed,id""", (rid,)).fetchall()
    rider = one(db, "SELECT * FROM actors WHERE id=?", rid)
    steps = []
    current = rider
    while rows:
        first = rows.pop(0)
        pair = [first]
        shop = one(db, "SELECT * FROM actors WHERE id=?", first["restaurant_id"])
        for other in rows:
            if (first["restaurant_id"] == other["restaurant_id"]
                    and first["status"] == other["status"]
                    and distance(first, other) <= 2000):
                pair.append(other)
                rows.remove(other)
                break
        if first["status"] == "READY":
            steps.append(dict(action="pickup", location=point(shop),
                              order_ids=[r["id"] for r in pair]))
            current = shop
        for row in sorted(pair, key=lambda r: distance(current, r)):
            steps.append(dict(action="deliver", location=point(row), order_ids=[row["id"]]))
            current = row
    return steps


@router.get("/api/riders/{rid}/route")
def route(rid: str, actor=Depends(identity)):
    own(actor, rid)
    with transaction(False) as db:
        return {"stops": plan(db, rid)}
