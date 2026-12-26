"""HTTP integration tests; set TEST_DATABASE_URL to a disposable PostgreSQL database to test row locks."""
import hashlib
import hmac
import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

temp=tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"]=os.environ.get("TEST_DATABASE_URL","sqlite:///"+str(Path(temp.name)/"test.db"))
os.environ["EVAL_ENABLED"]="true"
os.environ["PAYMENT_WEBHOOK_SECRET"]="whsec_aiopen_r2_test"
os.environ["JWT_SECRET"]="test-secret-for-tests-only-32-characters"
os.environ["GEMINI_API_KEY"]=""

import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.db import db
from app import config

@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c

def headers(actor,**extra):
    return {"Authorization":"Bearer "+actor["token"],**extra}

def actors(c,riders=2,capacity=1,customers=2):
    r=c.post("/api/eval/actors",json={"riders":riders,"restaurants":1,"customers":customers,
             "near":{"lat":17.4,"lng":78.5},"rider_capacity":capacity})
    assert r.status_code==200,r.text
    return r.json()

def order(c,a,key,customer=0):
    return c.post("/api/orders",headers=headers(a["customers"][customer],**{"Idempotency-Key":key}),
                  json={"restaurant_id":a["restaurants"][0]["id"],"items":[{"name":"Rice","quantity":2,"price":50}],
                        "pickup":{"lat":17.4,"lng":78.5},"dropoff":{"lat":17.41,"lng":78.51}})

def payment(c,oid,eid,secret=config.PAYMENT_SECRET,stamp=None,amount=100):
    raw=json.dumps({"id":eid,"type":"payment.succeeded","data":{"order_id":oid,"amount":amount}},separators=(",",":")).encode()
    t=int(time.time()) if stamp is None else stamp
    signature=hmac.new(secret.encode(),str(t).encode()+b"."+raw,hashlib.sha256).hexdigest()
    return c.post("/api/payments/webhook",content=raw,headers={"X-Signature":f"t={t},v1={signature}","Content-Type":"application/json"})

def status(c,a,oid,state):
    return c.post(f"/api/orders/{oid}/status",headers=headers(a),json={"status":state})

def ready(c,a,key):
    res=order(c,a,key)
    assert res.status_code==201,res.text
    oid=res.json()["id"]
    assert payment(c,oid,key+"-payment").status_code==200
    for state in ("ACCEPTED","READY"):
        r=status(c,a["restaurants"][0],oid,state)
        assert r.status_code==200,r.text
    return oid

def wait_until(f,timeout=8):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        result=f()
        if result:
            return result
        time.sleep(.05)
    raise AssertionError("Timed out waiting for worker")

def offers(c,r):
    x=c.get(f"/api/riders/{r['id']}/offers",headers=headers(r))
    assert x.status_code==200,x.text
    return x.json()["offers"]

def accept(c,r,offer):
    return c.post(f"/api/riders/{r['id']}/offers/{offer['offer_id']}/accept",headers=headers(r))

def clear():
    with db.tx(write=True) as c:
        for table in ("payment_events","offers","dispatch_jobs","orders","rider_locations","actors"):
            c.execute("DELETE FROM "+table)

@pytest.fixture(autouse=True)
def isolated(client):
    clear()
    yield
    clear()

def test_auth_idempotency_payment_and_transitions(client):
    a=actors(client)
    assert client.get("/api/orders/unknown").status_code==401
    with ThreadPoolExecutor(max_workers=8) as executor:
        responses=list(executor.map(lambda _:order(client,a,"same-key"),range(8)))
    assert all(r.status_code in (200,201) for r in responses)
    assert sum(r.status_code==201 for r in responses)==1
    oid=responses[0].json()["id"]
    assert len({r.json()["id"] for r in responses})==1
    conflict=client.post("/api/orders",headers=headers(a["customers"][0],**{"Idempotency-Key":"same-key"}),
                         json={"restaurant_id":a["restaurants"][0]["id"],"total":111})
    assert conflict.status_code==409
    assert client.get(f"/api/orders/{oid}",headers=headers(a["customers"][1])).status_code==403
    assert status(client,a["restaurants"][0],oid,"ACCEPTED").status_code==409
    assert payment(client,oid,"event1",secret="forged").status_code==401
    assert payment(client,oid,"event1",stamp=int(time.time())-600).status_code==401
    assert payment(client,oid,"event1",amount=99).status_code==409
    assert payment(client,oid,"event1").status_code==200
    assert payment(client,oid,"event1").status_code==409
    assert status(client,a["customers"][0],oid,"ACCEPTED").status_code==403
    assert status(client,a["restaurants"][0],oid,"READY").status_code==409
    assert status(client,a["restaurants"][0],oid,"ACCEPTED").status_code==200
    assert status(client,a["customers"][0],oid,"CANCELLED").status_code==200
    assert status(client,a["restaurants"][0],oid,"READY").status_code==409

def test_nearest_timeout_offline_and_tracking(client):
    a=actors(client,3)
    r0,r1,r2=a["riders"]
    for r,lat in [(r0,17.4001),(r1,17.402),(r2,17.40001)]:
        assert client.post(f"/api/riders/{r['id']}/location",headers=headers(r),json={"lat":lat,"lng":78.5}).status_code==200
    with db.tx(write=True) as c:
        c.execute("UPDATE rider_locations SET last_seen=? WHERE rider_id=?",(time.time()-61,r2["id"]))
    oid=ready(client,a,"nearest")
    first=wait_until(lambda:offers(client,r0))[0]
    assert first["order_id"]==oid
    assert not offers(client,r2)
    # Fast-forward only persisted expiry; no 30-second wait in the test.
    with db.tx(write=True) as c:
        c.execute("UPDATE offers SET expires_at=? WHERE id=?",(time.time()-1,first["offer_id"]))
        c.execute("UPDATE dispatch_jobs SET available_at=? WHERE order_id=?",(time.time()-1,oid))
    assert accept(client,r0,first).status_code==409
    nxt=wait_until(lambda:offers(client,r1))[0]
    assert accept(client,r1,nxt).status_code==200
    assert accept(client,r0,first).status_code==409
    sup=client.post("/api/support/ask",headers=headers(a["customers"][0]),json={"order_id":oid,"question":"Where is my order?"})
    assert sup.status_code==200 and sup.json()["data"]["rider_id"]==r1["id"]
    assert sup.json()["eta_seconds"]>0
    assert status(client,r1,oid,"PICKED_UP").status_code==200
    assert status(client,a["customers"][0],oid,"CANCELLED").status_code==409
    assert status(client,r1,oid,"DELIVERED").status_code==200
    stream=client.get(f"/api/orders/{oid}/track",headers=headers(a["customers"][0]))
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert json.loads(stream.text.split("data: ",1)[1])["eta_seconds"]==0

def test_parallel_dispatch_capacity(client):
    a=actors(client,4,2)
    with ThreadPoolExecutor(max_workers=8) as ex:
        order_ids=list(ex.map(lambda i:ready(client,a,f"race-{i}"),range(12)))
    def collect():
        pairs=[(r,o) for r in a["riders"] for o in offers(client,r)]
        return pairs if len(pairs)==8 else None
    pairs=wait_until(collect)
    assert len({o["order_id"] for _,o in pairs})==8
    with ThreadPoolExecutor(max_workers=16) as ex:
        results=list(ex.map(lambda p:accept(client,*p),pairs+pairs))
    assert all(r.status_code==200 for r in results),[r.text for r in results]
    with db.tx() as c:
        counts=c.all("SELECT rider_id,COUNT(*) AS n FROM orders WHERE rider_id IS NOT NULL GROUP BY rider_id")
        assert sum(r["n"] for r in counts)==8
        assert all(r["n"]<=2 for r in counts)
        assert c.one("SELECT COUNT(*) AS n FROM offers WHERE status='ACCEPTED'")["n"]==8
    for r,o in pairs:
        assert status(client,r,o["order_id"],"PICKED_UP").status_code==200
        assert status(client,r,o["order_id"],"DELIVERED").status_code==200
    def collect_remaining():
        pending=[(r,o) for r in a["riders"] for o in offers(client,r)]
        return pending if len(pending)==4 else None
    remaining=wait_until(collect_remaining)
    assert {o["order_id"] for _,o in remaining}==set(order_ids)-{o["order_id"] for _,o in pairs}

def test_live_sse_updates(client):
    a=actors(client,1)
    rider=a["riders"][0]
    oid=ready(client,a,"sse")
    offer=wait_until(lambda:offers(client,rider))[0]
    assert accept(client,rider,offer).status_code==200
    assert status(client,rider,oid,"PICKED_UP").status_code==200
    with ThreadPoolExecutor(max_workers=1) as ex:
        stream=ex.submit(client.get,f"/api/orders/{oid}/track",headers=headers(a["customers"][0]))
        try:
            time.sleep(1.2)
            assert client.post(f"/api/riders/{rider['id']}/location",headers=headers(rider),
                               json={"lat":17.409,"lng":78.509}).status_code==200
            time.sleep(1.2)
        finally:
            assert status(client,rider,oid,"DELIVERED").status_code==200
        response=stream.result(timeout=5)
    events=[json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[0]["status"]=="PICKED_UP"
    assert any(e["rider_location"]["lat"]==17.409 and e["status"]=="PICKED_UP" for e in events)
    assert events[-1]["status"]=="DELIVERED"

def test_gemini_tool_grounding(client,monkeypatch):
    a=actors(client)
    oid=order(client,a,"support-ai").json()["id"]
    from app import support
    class FakeResponse:
        def raise_for_status(self): pass
        def json(self):
            return {"candidates":[{"content":{"parts":[{"functionCall":{"name":"get_order_status","args":{"order_id":oid}}}]}}]}
    monkeypatch.setattr(config,"GEMINI_API_KEY","mock-key")
    monkeypatch.setattr(support.httpx,"post",lambda *args,**kwargs:FakeResponse())
    result=client.post("/api/support/ask",headers=headers(a["customers"][0]),
                       json={"order_id":oid,"question":"Where is my order?"})
    assert result.status_code==200
    assert result.json()["mode"]=="gemini_tool_call"
    assert result.json()["status"]=="PLACED" and result.json()["delay_reason"]=="PAYMENT_PENDING"
    assert client.post("/api/support/ask",headers=headers(a["customers"][1]),
                       json={"order_id":oid,"question":"Where is my order?"}).status_code==403

def test_payment_race_and_duplicate_ready(client):
    a = actors(client, 1)
    oid = order(client, a, "race-payment").json()["id"]
    restaurant = a["restaurants"][0]
    with ThreadPoolExecutor(max_workers=8) as ex:
        paid = list(ex.map(lambda i: payment(client, oid, "pay-" + str(i)), range(8)))
    assert sorted(r.status_code for r in paid) == [200] + [409]*7
    assert status(client, restaurant, oid, "ACCEPTED").status_code == 200
    with ThreadPoolExecutor(max_workers=8) as ex:
        marked = list(ex.map(lambda _: status(client, restaurant, oid, "READY"), range(8)))
    assert sorted(r.status_code for r in marked) == [200] + [409]*7
    with db.tx() as c:
        assert c.one("SELECT count(*) AS n FROM payment_events WHERE order_id=?", (oid,))["n"] == 1
        assert c.one("SELECT count(*) AS n FROM dispatch_jobs WHERE order_id=?", (oid,))["n"] == 1

def test_fallback_coordinates_and_wrong_rider(client):
    a = actors(client, 2)
    result = client.post("/api/orders",headers=headers(a["customers"][0],**{"Idempotency-Key":"coords"}),
                         json={"restaurant_id":a["restaurants"][0]["id"],"total":12.50})
    assert result.status_code == 201, result.text
    assert abs(result.json()["pickup_lat"]-17.4) < .004
    oid = ready(client,a,"wrong-rider")
    def find_offer():
        return next(((r, o) for r in a["riders"] for o in offers(client,r) if o["order_id"]==oid), None)
    rider, offer = wait_until(find_offer)
    other = next(r for r in a["riders"] if r!=rider)
    assert accept(client, other, offer).status_code == 404
    assert status(client, a["customers"][0], oid, "CANCELLED").status_code == 200
    assert accept(client,rider,offer).status_code == 409
