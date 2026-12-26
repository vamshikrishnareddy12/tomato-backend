import asyncio
import random
import time
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, Header, Request, Response
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from . import config, orders, dispatch, payments, tracking, support
from .db import db
from .errors import APIError, install
from .auth import current_actor, new_id, token, password_hash, verify_password
from .models import ActorBatch, Register, Login, OrderCreate, StatusChange, Point, SupportQuestion

@asynccontextmanager
async def lifespan(app):
    await asyncio.to_thread(db.start)
    stop=asyncio.Event()
    tasks=[asyncio.create_task(dispatch.worker(stop)) for _ in range(config.WORKERS)]
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*tasks,return_exceptions=True)
        await asyncio.to_thread(db.close)

app=FastAPI(title="Tomato Delivery API",version="3.0",lifespan=lifespan)
install(app)

@app.get("/")
def root():
    return {"service":"Tomato Delivery API","docs":"/docs"}

@app.get("/health")
def health():
    with db.tx() as c:
        c.one("SELECT 1 AS ok")
    return {"status":"ok","version":"3.0","database":"postgresql" if db.postgres else "sqlite"}

@app.post("/api/auth/register",status_code=201)
def register(body:Register):
    actor={"id":new_id(),"role":body.role}
    email=body.email.strip().lower()
    if "@" not in email:
        raise APIError(422,"INVALID_EMAIL","Valid email required")
    loc=body.location
    with db.tx(write=True) as c:
        result=c.execute("""INSERT INTO actors(id,role,name,email,password_hash,capacity,lat,lng)
              VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(email) DO NOTHING""",
              (actor["id"],body.role,body.name,email,password_hash(body.password),
               body.capacity if body.role=="rider" else 0,loc.lat if loc else None,loc.lng if loc else None))
        if result.rowcount!=1:
            raise APIError(409,"EMAIL_EXISTS","Email already registered")
    return {**actor,"token":token(actor)}

@app.post("/api/auth/login")
def login(body:Login):
    with db.tx() as c:
        actor=c.one("SELECT * FROM actors WHERE email=?",(body.email.strip().lower(),))
    if not actor or not verify_password(body.password,actor["password_hash"]):
        raise APIError(401,"INVALID_CREDENTIALS","Incorrect email or password")
    return {"id":actor["id"],"role":actor["role"],"token":token(actor)}

def insert_rows(c, table, columns, rows):
    """Multi-row insert, chunked to stay under SQLite's parameter limits."""
    for start in range(0, len(rows), 100):
        chunk = rows[start:start+100]
        placeholders = ",".join("(" + ",".join("?" for _ in columns) + ")" for _ in chunk)
        args = tuple(value for row in chunk for value in row)
        c.execute(f"INSERT INTO {table}({','.join(columns)}) VALUES {placeholders}", args)

@app.post("/api/eval/actors")
def eval_actors(body:ActorBatch):
    if not config.EVAL_ENABLED:
        raise APIError(404,"NOT_FOUND","Evaluation hooks disabled")
    result={"riders":[],"restaurants":[],"customers":[]}
    actor_rows, location_rows = [], []
    now = time.time()
    for role,n in [("rider",body.riders),("restaurant",body.restaurants),("customer",body.customers)]:
        for i in range(n):
            actor={"id":new_id(),"role":role}
            lat=max(-90,min(90,body.near.lat+random.uniform(-.003,.003)))
            lng=max(-180,min(180,body.near.lng+random.uniform(-.003,.003)))
            cap=body.rider_capacity if role=="rider" else 0
            actor_rows.append((actor["id"],role,f"Eval {role} {i+1}",cap,lat,lng))
            entry={"id":actor["id"],"token":token(actor)}
            if role=="rider":
                entry["capacity"]=cap
                location_rows.append((actor["id"],lat,lng,now))
            result[role+"s"].append(entry)
    with db.tx(write=True) as c:
        insert_rows(c,"actors",("id","role","name","capacity","lat","lng"),actor_rows)
        insert_rows(c,"rider_locations",("rider_id","lat","lng","last_seen"),location_rows)
    return result

@app.post("/api/orders",status_code=201)
def create_order(body:OrderCreate,response:Response,actor=Depends(current_actor),
                 idempotency_key:str|None=Header(default=None,alias="Idempotency-Key")):
    data,created=orders.create(actor,body,idempotency_key)
    if not created:
        response.status_code=200
    return data

@app.get("/api/orders/{id}")
def order_detail(id:str,actor=Depends(current_actor)):
    return orders.read(actor,id)

@app.post("/api/orders/{id}/status")
def change_status(id:str,body:StatusChange,actor=Depends(current_actor)):
    return orders.update(actor,id,body.status)

@app.post("/api/riders/{id}/location")
def rider_location(id:str,body:Point,actor=Depends(current_actor)):
    return dispatch.location(actor,id,body)

@app.get("/api/riders/{id}/offers")
def rider_offers(id:str,actor=Depends(current_actor)):
    return dispatch.list_offers(actor,id)

@app.post("/api/riders/{id}/offers/{offerId}/accept")
def rider_accept(id:str,offerId:str,actor=Depends(current_actor)):
    return dispatch.accept(actor,id,offerId)

@app.post("/api/payments/webhook", openapi_extra={"requestBody":{"required":True,"content":{"application/json":{"schema": {"type":"object","properties":{"id":{"type":"string"},"type":{"type":"string","enum":["payment.succeeded"]},"data":{"type":"object","properties":{"order_id":{"type":"string"},"amount":{"type":"number"}},"required":["order_id","amount"]}},"required":["id","type","data"]}}}}})
async def payment_webhook(request:Request,x_signature:str=Header(default="",alias="X-Signature")):
    body=await request.body()
    if len(body)>65536:
        raise APIError(413,"PAYLOAD_TOO_LARGE","Webhook exceeds size limit")
    return await run_in_threadpool(payments.process,body,x_signature)

@app.get("/api/orders/{id}/track")
async def track(id:str,request:Request,actor=Depends(current_actor)):
    initial=await run_in_threadpool(tracking.snapshot,actor,id)
    return StreamingResponse(tracking.events(request,actor,id,initial),media_type="text/event-stream",
        headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

@app.post("/api/support/ask")
def ask(body:SupportQuestion,actor=Depends(current_actor)):
    return support.ask(actor,body.order_id,body.question)
