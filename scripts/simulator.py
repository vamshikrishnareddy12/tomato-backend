"""Exercise the public HTTP API with moving riders, signed payments and concurrent orders."""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import time
import uuid
import httpx

def auth(a):
    return {"Authorization":"Bearer "+a["token"]}

async def simulate(args):
    near={"lat":17.4,"lng":78.5}
    run=uuid.uuid4().hex
    secret=os.getenv("PAYMENT_WEBHOOK_SECRET","whsec_aiopen_r2_test")
    limits=httpx.Limits(max_connections=80,max_keepalive_connections=40)
    async with httpx.AsyncClient(base_url=args.url,limits=limits,timeout=30,trust_env=False) as client:
        async def request(method,path,**kw):
            response=await client.request(method,path,**kw)
            if response.is_error:
                raise RuntimeError(f"{method} {path}: {response.status_code} {response.text[:300]}")
            return response.json()
        actors=await request("POST","/api/eval/actors",json={"riders":args.riders,"restaurants":5,"customers":20,
                          "near":near,"rider_capacity":2})
        assigned={}
        delivered=set()
        stop=asyncio.Event()
        start=time.monotonic()
        order_sem=asyncio.Semaphore(20)
        async def make(i):
            async with order_sem:
                customer=actors["customers"][i%20]
                restaurant=actors["restaurants"][i%5]
                info=await request("POST","/api/orders",headers={**auth(customer),"Idempotency-Key":f"{run}-{i}"},
                    json={"restaurant_id":restaurant["id"],"total":100,"pickup":near,
                          "dropoff":{"lat":near["lat"]+.01,"lng":near["lng"]+.01}})
                oid=info["id"]
                body=json.dumps({"id":f"{run}-{i}","type":"payment.succeeded","data":{"order_id":oid,"amount":100}},separators=(",",":")).encode()
                stamp=str(int(time.time()))
                sig=hmac.new(secret.encode(),stamp.encode()+b"."+body,hashlib.sha256).hexdigest()
                await request("POST","/api/payments/webhook",content=body,headers={"X-Signature":f"t={stamp},v1={sig}","Content-Type":"application/json"})
                for state in ("ACCEPTED","READY"):
                    await request("POST",f"/api/orders/{oid}/status",headers=auth(restaurant),json={"status":state})
                return oid
        async def rider_loop(rider):
            rid=rider["id"]
            last_ping=0
            active={}
            while not stop.is_set():
                now=time.monotonic()
                if now-last_ping>=5:
                    await request("POST",f"/api/riders/{rid}/location",headers=auth(rider),
                       json={"lat":near["lat"]+random.uniform(-.004,.004),"lng":near["lng"]+random.uniform(-.004,.004)})
                    last_ping=now
                for oid in list(active):
                    if now>=active[oid]:
                        await request("POST",f"/api/orders/{oid}/status",headers=auth(rider),json={"status":"DELIVERED"})
                        delivered.add(oid)
                        del active[oid]
                pending=await request("GET",f"/api/riders/{rid}/offers",headers=auth(rider))
                for offer in pending["offers"]:
                    response=await client.post(f"/api/riders/{rid}/offers/{offer['offer_id']}/accept",headers=auth(rider))
                    if response.status_code==409:
                        continue
                    response.raise_for_status()
                    oid=offer["order_id"]
                    if oid in assigned and assigned[oid]!=rid:
                        raise AssertionError("Double assignment!")
                    assigned[oid]=rid
                    if oid in active or oid in delivered:
                        continue
                    if len(active)>=rider["capacity"]:
                        raise AssertionError("Rider capacity exceeded!")
                    await request("POST",f"/api/orders/{oid}/status",headers=auth(rider),json={"status":"PICKED_UP"})
                    active[oid]=time.monotonic()+2
                await asyncio.sleep(.45+random.random()*.3)
        riders=[asyncio.create_task(rider_loop(r)) for r in actors["riders"]]
        try:
            created=set(await asyncio.gather(*(make(i) for i in range(args.orders))))
            print(f"Created {len(created)} paid READY orders after {time.monotonic()-start:.1f}s",flush=True)
            while time.monotonic()-start<args.timeout and not created.issubset(delivered):
                for task in riders:
                    if task.done():
                        task.result()
                await asyncio.sleep(.3)
            if not created.issubset(delivered):
                raise AssertionError(f"Only {len(created & delivered)}/{len(created)} delivered before timeout")
            print(json.dumps({"orders":len(created),"assigned":len(created & assigned.keys()),"delivered":len(created & delivered),
                              "riders":args.riders,"double_assignments":0,"capacity_violations":0,
                              "seconds":round(time.monotonic()-start,2)},indent=2))
        finally:
            stop.set()
            await asyncio.gather(*riders,return_exceptions=True)

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--url",default="http://127.0.0.1:8000")
    parser.add_argument("--orders",type=int,default=200)
    parser.add_argument("--riders",type=int,default=100)
    parser.add_argument("--timeout",type=float,default=120)
    asyncio.run(simulate(parser.parse_args()))
