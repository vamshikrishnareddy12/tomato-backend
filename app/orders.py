import hashlib
import json
import time
from decimal import Decimal
from .db import db
from .auth import new_id, require
from .errors import APIError

ACTIVE = ("READY", "PICKED_UP")
NEXT = {"PLACED": "ACCEPTED", "ACCEPTED": "READY", "READY": "PICKED_UP", "PICKED_UP": "DELIVERED"}

def get_order(c, order_id, lock=False):
    query = "SELECT * FROM orders WHERE id=?"
    order = (c.lock if lock else c.one)(query, (order_id,))
    if not order:
        raise APIError(404, "ORDER_NOT_FOUND", "Order not found")
    return order

def authorize(order, actor):
    if actor["role"] == "admin":
        return
    field = {"customer":"customer_id", "restaurant":"restaurant_id", "rider":"rider_id"}.get(actor["role"])
    if not field or order[field] != actor["id"]:
        raise APIError(403, "FORBIDDEN", "Not a participant in this order")

def public(order):
    return {**{k: v for k, v in order.items() if k not in ("request_hash", "idem_key", "items", "total")},
            "total": float(order["total"]), "items": json.loads(order["items"])}

def create(actor, body, key):
    require(actor, "customer")
    if not key or not key.strip() or len(key) > 200:
        raise APIError(400, "IDEMPOTENCY_KEY_REQUIRED", "Provide a nonempty Idempotency-Key (max 200 characters)")
    digest = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    if db.postgres and (body.dropoff or None not in (actor["lat"],actor["lng"])):
        from . import pg_actions
        row,created=pg_actions.create(actor,body,key,digest)
        return public(row),created
    with db.tx(write=True) as c:
        existing = c.one("SELECT * FROM orders WHERE customer_id=? AND idem_key=?", (actor["id"], key))
        if not existing:
            restaurant = c.one("SELECT * FROM actors WHERE id=? AND role='restaurant'", (body.restaurant_id,))
            if not restaurant:
                raise APIError(404, "RESTAURANT_NOT_FOUND", "Restaurant not found")
            pickup = (body.pickup.lat, body.pickup.lng) if body.pickup else (restaurant["lat"], restaurant["lng"])
            dropoff = (body.dropoff.lat, body.dropoff.lng) if body.dropoff else (actor["lat"], actor["lng"])
            if None in (*pickup, *dropoff):
                raise APIError(422, "LOCATION_REQUIRED", "Pickup and dropoff coordinates are required")
            now = time.time()
            inserted = c.one("""INSERT INTO orders(id,customer_id,restaurant_id,status,total,items,
                pickup_lat,pickup_lng,dropoff_lat,dropoff_lng,idem_key,request_hash,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(customer_id,idem_key) DO NOTHING RETURNING *""",
                (new_id(),actor["id"],body.restaurant_id,"PLACED",str(body.total),
                 json.dumps([i.model_dump(mode="json") for i in body.items]),*pickup,*dropoff,key,digest,now,now))
            created = inserted is not None
            existing = inserted or c.one("SELECT * FROM orders WHERE customer_id=? AND idem_key=?", (actor["id"],key))
        else:
            created = False
        if existing["request_hash"] != digest:
            raise APIError(409, "IDEMPOTENCY_CONFLICT", "Key already used for a different request")
        return public(existing), created

def update(actor, order_id, desired):
    if db.postgres and desired in NEXT.values():
        from . import pg_actions
        previous=next(k for k,v in NEXT.items() if v==desired)
        row=pg_actions.transition(actor,order_id,desired,previous)
        if row:
            return public(row)
    with db.tx(write=True) as c:
        order = get_order(c, order_id, lock=True)
        authorize(order, actor)
        old = order["status"]
        if desired == "CANCELLED":
            require(actor, "customer", "restaurant", "admin")
            if old not in ("PLACED", "ACCEPTED", "READY"):
                raise APIError(409, "ILLEGAL_TRANSITION", "Cannot cancel after pickup or terminal state")
            c.execute("UPDATE offers SET status='CANCELLED' WHERE order_id=? AND status='PENDING'", (order_id,))
            c.execute("DELETE FROM dispatch_jobs WHERE order_id=?", (order_id,))
        else:
            if NEXT.get(old) != desired:
                raise APIError(409, "ILLEGAL_TRANSITION", f"Cannot transition from {old} to {desired}")
            if desired in ("ACCEPTED", "READY"):
                require(actor, "restaurant", "admin")
                if order["payment_status"] != "PAID":
                    raise APIError(409, "PAYMENT_REQUIRED", "Order must be paid first")
            else:
                require(actor, "rider", "admin")
                if not order["rider_id"]:
                    raise APIError(409, "RIDER_REQUIRED", "Order must have an assigned rider")
        now = time.time()
        updated = c.one("""UPDATE orders SET status=?,updated_at=?,
            ready_at=CASE WHEN ?='READY' THEN ? ELSE ready_at END WHERE id=? RETURNING *""",
            (desired,now,desired,now,order_id))
        if desired == "READY":
            # Transactional outbox: the READY state and queue job commit together.
            c.execute("INSERT INTO dispatch_jobs(order_id,available_at) VALUES(?,?) ON CONFLICT(order_id) DO NOTHING", (order_id,now))
        return public(updated)

def read(actor, order_id):
    with db.tx() as c:
        order = get_order(c, order_id)
        authorize(order, actor)
        return public(order)
