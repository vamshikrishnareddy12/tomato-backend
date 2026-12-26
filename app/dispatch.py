"""Durable queue. Every assignment/offer is serialized by order and rider row locks."""
import asyncio
import logging
import math
import time
from . import config
from .auth import new_id, rider_self
from .db import db
from .errors import APIError
from .orders import get_order, public

log = logging.getLogger(__name__)

def distance_km(a, b, x, y):
    p, q = math.radians(a), math.radians(x)
    dlat, dlng = q-p, math.radians(y-b)
    h = math.sin(dlat/2)**2 + math.cos(p)*math.cos(q)*math.sin(dlng/2)**2
    return 6371 * 2 * math.asin(math.sqrt(min(1, max(0,h))))

def location(actor, rider_id, point):
    rider_self(actor, rider_id)
    now = time.time()
    with db.tx() as c:
        c.execute("""INSERT INTO rider_locations(rider_id,lat,lng,last_seen) VALUES(?,?,?,?)
        ON CONFLICT(rider_id) DO UPDATE SET lat=excluded.lat,lng=excluded.lng,last_seen=excluded.last_seen
        WHERE excluded.last_seen >= rider_locations.last_seen""", (rider_id,point.lat,point.lng,now))
    return {"rider_id":rider_id,"lat":point.lat,"lng":point.lng,"last_seen":now}

def load(c, rider_id, now):
    return c.one("""SELECT
        (SELECT COUNT(*) FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')) +
        (SELECT COUNT(*) FROM offers WHERE rider_id=? AND status='PENDING' AND expires_at>?) AS n""",
        (rider_id,rider_id,now))["n"]

def nearest(c, order, now):
    # GEO index and radius query in production; Haversine only for SQLite local demo.
    lat,lng = order["pickup_lat"],order["pickup_lng"]
    # Prefilter full riders in SQL before locking candidates, then recheck under lock.
    eligible = """rider_id IN (
        SELECT a.id FROM actors a WHERE a.role='rider'
        AND a.capacity > (SELECT COUNT(*) FROM orders o WHERE o.rider_id=a.id AND o.status IN ('READY','PICKED_UP'))
                       + (SELECT COUNT(*) FROM offers f WHERE f.rider_id=a.id AND f.status='PENDING' AND f.expires_at>?)
    )"""
    if c.postgres and config.POSTGIS_ENABLED:
        geo = "ST_SetSRID(ST_MakePoint(lng,lat),4326)::geography"
        point = "ST_SetSRID(ST_MakePoint(?,?),4326)::geography"
        return c.all(f"""SELECT rider_id, ST_Distance({geo},{point})/1000 AS distance
              FROM rider_locations WHERE last_seen>? AND ST_DWithin({geo},{point},?) AND {eligible}
              ORDER BY distance, rider_id""", (lng,lat,now-config.OFFLINE_SECONDS,lng,lat,config.RADIUS_KM*1000,now))
    rows = c.all(f"SELECT * FROM rider_locations WHERE last_seen>? AND {eligible}", (now-config.OFFLINE_SECONDS,now))
    for r in rows:
        r["distance"] = distance_km(lat,lng,r["lat"],r["lng"])
    return sorted((r for r in rows if r["distance"]<=config.RADIUS_KM), key=lambda r:(r["distance"],r["rider_id"]))

def run_one():
    if db.postgres:
        # All locks, spatial filtering and offer writing run in one database statement.
        with db.tx() as c:
            return c.one("SELECT tomato_dispatch_one(?,?,?,?) AS worked",
                (new_id(),config.RADIUS_KM*1000,config.OFFLINE_SECONDS,config.OFFER_SECONDS))["worked"]
    now = time.time()
    with db.tx(write=True) as c:
        jobs = c.all("SELECT order_id FROM dispatch_jobs WHERE available_at<=? ORDER BY available_at,order_id LIMIT 32", (now,))
        for j in jobs:
            oid = j["order_id"]
            # Lock order first everywhere. SKIP LOCKED lets other workers process other orders.
            order = c.lock("SELECT * FROM orders WHERE id=?", (oid,), skip=True)
            if not order:
                continue
            job = c.one("SELECT * FROM dispatch_jobs WHERE order_id=?", (oid,))
            if not job or job["available_at"] > time.time():
                continue
            if order["status"] != "READY" or order["rider_id"]:
                c.execute("DELETE FROM dispatch_jobs WHERE order_id=?", (oid,))
                return True
            now = time.time()
            c.execute("UPDATE offers SET status='EXPIRED' WHERE order_id=? AND status='PENDING' AND expires_at<=?", (oid,now))
            pending = c.one("SELECT * FROM offers WHERE order_id=? AND status='PENDING'", (oid,))
            if pending:
                c.execute("UPDATE dispatch_jobs SET available_at=? WHERE order_id=?", (pending["expires_at"],oid))
                return True
            history = {r["rider_id"]:r["last_offer"] for r in c.all(
                "SELECT rider_id,MAX(created_at) AS last_offer FROM offers WHERE order_id=? GROUP BY rider_id",(oid,))}
            # Never-offered riders first (nearest first), then oldest attempted after cooldown.
            candidates = nearest(c,order,now)
            candidates.sort(key=lambda r:(r["rider_id"] in history, history.get(r["rider_id"],0), r["distance"]))
            for candidate in candidates:
                rid = candidate["rider_id"]
                if rid in history and now-history[rid] < config.OFFER_SECONDS*2:
                    continue
                rider = c.lock("SELECT * FROM actors WHERE id=? AND role='rider'",(rid,),skip=True)
                if not rider:
                    continue
                now = time.time()
                seen = c.one("SELECT last_seen FROM rider_locations WHERE rider_id=?",(rid,))
                if not seen or now-seen["last_seen"]>=config.OFFLINE_SECONDS or load(c,rid,now)>=rider["capacity"]:
                    continue
                expiry = now + config.OFFER_SECONDS
                c.execute("INSERT INTO offers(id,order_id,rider_id,status,created_at,expires_at) VALUES(?,?,?,?,?,?)",
                          (new_id(),oid,rid,"PENDING",now,expiry))
                c.execute("UPDATE dispatch_jobs SET available_at=? WHERE order_id=?",(expiry,oid))
                return True
            c.execute("UPDATE dispatch_jobs SET available_at=? WHERE order_id=?",(now+2,oid))
            return True
    return False

async def worker(stop):
    while not stop.is_set():
        try:
            did_work = await asyncio.to_thread(run_one)
            if not did_work:
                await asyncio.sleep(.25)
            else:
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Dispatch worker error")
            await asyncio.sleep(1)

def list_offers(actor,rider_id):
    rider_self(actor,rider_id)
    with db.tx() as c:
        return {"offers": c.all("""SELECT f.id AS offer_id,f.order_id
            FROM offers f JOIN orders o ON o.id=f.order_id
            WHERE f.rider_id=? AND f.status='PENDING' AND f.expires_at>? AND o.status='READY'
            AND o.rider_id IS NULL ORDER BY f.created_at""",(rider_id,time.time()))}

def accept(actor,rider_id,offer_id):
    rider_self(actor,rider_id)
    if db.postgres:
        with db.tx() as c:
            row=c.one("SELECT tomato_accept(?,?,?) AS result",
                      (rider_id,offer_id,config.OFFLINE_SECONDS))["result"]
        if "error" in row:
            code=row["error"]
            raise APIError(404 if code=="OFFER_NOT_FOUND" else 409,code,code.replace("_"," ").capitalize())
        return public(row)
    with db.tx(write=True) as c:
        offer = c.one("SELECT * FROM offers WHERE id=? AND rider_id=?",(offer_id,rider_id))
        if not offer:
            raise APIError(404,"OFFER_NOT_FOUND","Offer not found")
        order = get_order(c,offer["order_id"],lock=True)
        rider = c.lock("SELECT * FROM actors WHERE id=?",(rider_id,))
        offer = c.one("SELECT * FROM offers WHERE id=?",(offer_id,))
        now = time.time()
        if offer["status"]=="ACCEPTED" and order["rider_id"]==rider_id:
            return public(order)
        if offer["status"]!="PENDING" or offer["expires_at"]<=now:
            raise APIError(409,"OFFER_EXPIRED","Offer is no longer valid")
        if order["status"]!="READY" or order["rider_id"]:
            raise APIError(409,"ORDER_UNAVAILABLE","Order is no longer available")
        loc = c.one("SELECT last_seen FROM rider_locations WHERE rider_id=?",(rider_id,))
        if not loc or now-loc["last_seen"]>=config.OFFLINE_SECONDS:
            raise APIError(409,"RIDER_OFFLINE","Send a location ping first")
        # The pending offer already counts as one reservation; converting it cannot exceed capacity.
        if load(c,rider_id,now)>rider["capacity"]:
            raise APIError(409,"CAPACITY_EXCEEDED","Rider has no capacity")
        updated = c.one("UPDATE orders SET rider_id=?,assigned_at=?,updated_at=? WHERE id=? RETURNING *",(rider_id,now,now,order["id"]))
        c.execute("UPDATE offers SET status='ACCEPTED' WHERE id=?",(offer_id,))
        c.execute("DELETE FROM dispatch_jobs WHERE order_id=?",(order["id"],))
        return public(updated)
