import asyncio
import json
import math
import time
from . import config
from .db import db
from .orders import get_order, authorize
from .dispatch import distance_km

def snapshot(actor,order_id):
    with db.tx() as c:
        order = get_order(c,order_id)
        authorize(order,actor)
        loc = c.one("SELECT lat,lng,last_seen FROM rider_locations WHERE rider_id=?",(order["rider_id"],)) if order["rider_id"] and order["status"] in ("READY","PICKED_UP") else None
        online = bool(loc and time.time()-loc["last_seen"]<config.OFFLINE_SECONDS)
        eta = None
        if order["status"]=="DELIVERED":
            eta=0
        elif online and order["status"] in ("READY","PICKED_UP"):
            if order["status"]=="READY":
                km = distance_km(loc["lat"],loc["lng"],order["pickup_lat"],order["pickup_lng"])
                km += distance_km(order["pickup_lat"],order["pickup_lng"],order["dropoff_lat"],order["dropoff_lng"])
                extra = 120
            else:
                km = distance_km(loc["lat"],loc["lng"],order["dropoff_lat"],order["dropoff_lng"])
                extra = 0
            # Haversine * road factor / assumed average speed; approximate, no traffic feed.
            eta = math.ceil(km*1.25/25*3600 + extra)
        return {"order_id":order_id,"status":order["status"],"payment_status":order["payment_status"],
                "rider_id":order["rider_id"],"rider_location":loc,"rider_online":online,
                "eta_seconds":eta,"eta_minutes":round(eta/60,1) if eta is not None else None,
                "updated_at":order["updated_at"],"ready_at":order["ready_at"],"assigned_at":order["assigned_at"],
                "created_at":order["created_at"]}

async def events(request,actor,order_id,initial):
    previous = None
    keepalive = time.monotonic()
    data = initial
    while not await request.is_disconnected():
        encoded = json.dumps(data, separators=(",",":"))
        if encoded!=previous:
            yield f"data: {encoded}\n\n"
            previous=encoded
            keepalive=time.monotonic()
        elif time.monotonic()-keepalive>=15:
            yield ": keepalive\n\n"
            keepalive=time.monotonic()
        # End only after sending terminal snapshot. Reconnect returns that snapshot.
        if data["status"] in ("DELIVERED","CANCELLED"):
            break
        await asyncio.sleep(1)
        data = await asyncio.to_thread(snapshot,actor,order_id)
