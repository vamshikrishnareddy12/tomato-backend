import hashlib
import hmac
import time
from decimal import Decimal
from pydantic import ValidationError
from . import config
from .db import db
from .errors import APIError
from .models import PaymentEvent
from .orders import get_order

def verify(raw, header):
    if not config.PAYMENT_SECRET:
        raise APIError(503,"PAYMENT_NOT_CONFIGURED","Webhook secret not configured")
    try:
        pairs = dict(part.strip().split("=",1) for part in header.split(","))
        stamp = int(pairs["t"])
        signature = pairs["v1"]
    except (ValueError,KeyError,AttributeError):
        raise APIError(401,"INVALID_SIGNATURE","Malformed signature")
    if abs(time.time()-stamp)>300:
        raise APIError(401,"STALE_SIGNATURE","Webhook timestamp outside five-minute window")
    expected = hmac.new(config.PAYMENT_SECRET.encode(), str(stamp).encode()+b"."+raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected,signature):
        raise APIError(401,"INVALID_SIGNATURE","Webhook signature mismatch")

def process(raw,signature):
    verify(raw,signature)
    try:
        event = PaymentEvent.model_validate_json(raw)
    except ValidationError:
        raise APIError(422,"INVALID_PAYMENT","Invalid payment payload")
    if db.postgres:
        with db.tx() as c:
            code=c.one("SELECT tomato_pay(?,?,?) AS result",
                       (event.id,event.data.order_id,event.data.amount))["result"]
        if code!="OK":
            raise APIError(404 if code=="ORDER_NOT_FOUND" else 409,code,code.replace("_"," ").capitalize())
        return {"received":True,"order_id":event.data.order_id,"payment_status":"PAID"}
    with db.tx(write=True) as c:
        order = get_order(c,event.data.order_id,lock=True)
        if Decimal(str(order["total"]))!=event.data.amount:
            raise APIError(409,"AMOUNT_MISMATCH","Payment amount does not match order total")
        if order["status"]=="CANCELLED":
            raise APIError(409,"ORDER_CANCELLED","Cannot pay a cancelled order")
        inserted = c.execute("""INSERT INTO payment_events(id,order_id,amount,received_at)
                VALUES(?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                (event.id,order["id"],str(event.data.amount),time.time()))
        if inserted.rowcount!=1:
            raise APIError(409,"REPLAYED_EVENT","Payment event already processed")
        if order["payment_status"]=="PAID":
            raise APIError(409,"ALREADY_PAID","Order has already been paid")
        c.execute("UPDATE orders SET payment_status='PAID',updated_at=? WHERE id=?",(time.time(),order["id"]))
    return {"received":True,"order_id":order["id"],"payment_status":"PAID"}
