"""Full HTTP delivery test, including actor setup, with a hard total deadline."""
import argparse
import asyncio
from collections import defaultdict
import hashlib
import hmac
import json
import math
import os
import random
import time
import uuid

import httpx


def auth(actor):
    return {"Authorization": "Bearer " + actor["token"]}


async def simulate(args):
    near = {"lat": args.lat, "lng": args.lng}
    run = uuid.uuid4().hex
    secret = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
    limits = httpx.Limits(max_connections=35, max_keepalive_connections=35, keepalive_expiry=30)
    # Bound background polling so status changes and payment requests can progress.
    polls = asyncio.Semaphore(7)
    pings = asyncio.Semaphore(6)
    producers = asyncio.Semaphore(20)
    timings = defaultdict(list)
    created, ready, delivered = set(), set(), set()
    assigned = {}
    active = defaultdict(set)
    stats = {"double_assignments": 0, "capacity_violations": 0,
             "connect_retries": 0, "other_offers": 0, "expired_offers": 0}
    tasks = set()
    failed = asyncio.get_running_loop().create_future()
    done = asyncio.Event()
    start = time.monotonic()
    deadline = start + args.timeout

    def report():
        print(f"{time.monotonic()-start:.1f}s  created={len(created)} ready={len(ready)} "
              f"assigned={len(assigned)} delivered={len(delivered)}", flush=True)

    def spawn(coro):
        task = asyncio.create_task(coro)
        tasks.add(task)
        def finished(t):
            tasks.discard(t)
            if not t.cancelled() and t.exception() and not failed.done():
                failed.set_result(t.exception())
                done.set()
        task.add_done_callback(finished)

    async with httpx.AsyncClient(base_url=args.url.rstrip("/"), limits=limits,
                                 timeout=httpx.Timeout(30,connect=8), trust_env=False) as client:
        async def request(label, method, path, **kw):
            started = time.monotonic()
            for attempt in range(3):
                try:
                    response = await client.request(method, path, **kw)
                    break
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    # Only connection establishment failed. Never retry ambiguous writes.
                    if attempt == 2:
                        raise
                    stats["connect_retries"] += 1
                    await asyncio.sleep(.15 * (attempt+1) + random.random()*.2)
            timings[label].append(time.monotonic()-started)
            if label == "accept" and response.status_code == 409:
                code = response.json().get("error",{}).get("code")
                if code == "OFFER_EXPIRED":
                    stats["expired_offers"] += 1
                    return None
                if code == "CAPACITY_EXCEEDED":
                    stats["capacity_violations"] += 1
            if response.is_error:
                raise RuntimeError(f"{label} HTTP {response.status_code}: {response.text[:240]}")
            return response.json()

        async def status(oid, actor, state):
            data = await request(state,"POST",f"/api/orders/{oid}/status",
                                 headers=auth(actor),json={"status":state})
            if data["id"] != oid or data["status"] != state:
                raise AssertionError(f"Unexpected status for {oid}: {data['status']}")

        async def make(i):
            async with producers:
                customer = actors["customers"][i%20]
                restaurant = actors["restaurants"][i%5]
                data = await request("create","POST","/api/orders",
                    headers={**auth(customer),"Idempotency-Key":f"{run}-{i}"},
                    json={"restaurant_id":restaurant["id"],"total":100,"pickup":near,
                          "dropoff":{"lat":near["lat"]+.01,"lng":near["lng"]+.01}})
                oid = data["id"]
                if oid in created:
                    raise AssertionError("Duplicate order ID for distinct keys")
                created.add(oid)
                raw = json.dumps({"id":f"{run}-{i}","type":"payment.succeeded",
                      "data":{"order_id":oid,"amount":100}},separators=(",",":")).encode()
                stamp = str(int(time.time()))
                sig = hmac.new(secret.encode(),stamp.encode()+b"."+raw,hashlib.sha256).hexdigest()
                await request("payment","POST","/api/payments/webhook",content=raw,
                        headers={"X-Signature":f"t={stamp},v1={sig}","Content-Type":"application/json"})
                await status(oid,restaurant,"ACCEPTED")
                await status(oid,restaurant,"READY")
                ready.add(oid)
                if len(ready)==args.orders:
                    report()
                    if len(delivered)==args.orders:
                        done.set()

        async def gps(rider):
            # Eval seeds the initial location. Stagger subsequent pings every 5s.
            next_ping = time.monotonic()+random.uniform(0,5)
            while True:
                await asyncio.sleep(max(0,next_ping-time.monotonic()))
                async with pings:
                    await request("location","POST",f"/api/riders/{rider['id']}/location",
                        headers=auth(rider),json={k:v+random.uniform(-.004,.004) for k,v in near.items()})
                next_ping = max(next_ping+5,time.monotonic())

        async def finish_delivery(rider, oid):
            await status(oid,rider,"PICKED_UP")
            await asyncio.sleep(2)
            await status(oid,rider,"DELIVERED")
            active[rider["id"]].remove(oid)
            delivered.add(oid)
            if len(delivered)==args.orders and len(ready)==args.orders:
                done.set()

        async def driver(rider):
            rid = rider["id"]
            await asyncio.sleep(random.uniform(0,1))
            while True:
                async with polls:
                    offers = await request("offers","GET",f"/api/riders/{rid}/offers",headers=auth(rider))
                for offer in offers["offers"]:
                    oid = offer["order_id"]
                    if oid not in created:
                        # A previous incomplete run may still have queued work.
                        stats["other_offers"] += 1
                        continue
                    data = await request("accept","POST",
                        f"/api/riders/{rid}/offers/{offer['offer_id']}/accept",headers=auth(rider))
                    if data is None:
                        continue
                    if data["id"]!=oid or data["rider_id"]!=rid or assigned.get(oid,rid)!=rid:
                        stats["double_assignments"] += 1
                        raise AssertionError("Conflicting order assignment")
                    if oid in assigned:
                        continue
                    if len(active[rid]) >= rider["capacity"]:
                        # A prior delivery may have committed while its HTTP response is in flight.
                        prior = list(active[rid])
                        states = await asyncio.gather(*(request("verify","GET",f"/api/orders/{o}",
                                                                headers=auth(rider)) for o in prior))
                        if sum(s["status"] in ("READY","PICKED_UP") for s in states)>=rider["capacity"]:
                            stats["capacity_violations"] += 1
                            raise AssertionError("Rider over capacity")
                    assigned[oid] = rid
                    active[rid].add(oid)
                    spawn(finish_delivery(rider,oid))
                await asyncio.sleep(random.uniform(1.6,2.4))

        async def progress():
            while True:
                await asyncio.sleep(10)
                report()

        passed = False
        try:
            async with asyncio.timeout_at(asyncio.get_running_loop().time()+max(0,deadline-time.monotonic())):
                actors = await request("actors","POST","/api/eval/actors",
                   json={"riders":args.riders,"restaurants":5,"customers":20,"near":near,"rider_capacity":2})
                if len(actors["riders"])!=args.riders:
                    raise AssertionError("Incorrect rider count")
                for rider in actors["riders"]:
                    spawn(gps(rider))
                    spawn(driver(rider))
                for i in range(args.orders):
                    spawn(make(i))
                spawn(progress())
                await done.wait()
                if failed.done():
                    raise failed.result()
                passed = (time.monotonic()<=deadline and len(created)==args.orders and
                          created==ready==set(assigned)==delivered)
        except TimeoutError:
            print("Hard deadline reached.",flush=True)
        finally:
            elapsed = time.monotonic()-start
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            print(json.dumps({"passed":passed,"orders":args.orders,"riders":args.riders,
                "created":len(created),"ready":len(ready),"assigned":len(assigned),
                "delivered":len(delivered),"seconds":round(elapsed,2),**stats,
                "p95_ms":{k:round(sorted(v)[math.ceil(.95*len(v))-1]*1000) for k,v in timings.items()}},indent=2))
        if not passed:
            raise SystemExit(1)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--url",default="http://127.0.0.1:8000")
    parser.add_argument("--orders",type=int,default=200)
    parser.add_argument("--riders",type=int,default=100)
    parser.add_argument("--timeout",type=float,default=120)
    parser.add_argument("--lat",type=float,default=17.4)
    parser.add_argument("--lng",type=float,default=78.5)
    asyncio.run(simulate(parser.parse_args()))
