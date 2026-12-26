"""Send a signed mock payment webhook. Usage: python scripts/sign_payment.py ORDER_ID AMOUNT."""
import argparse
import hashlib
import hmac
import json
import os
import time
import uuid
import httpx

parser=argparse.ArgumentParser()
parser.add_argument("order_id")
parser.add_argument("amount",type=float)
parser.add_argument("--url",default="http://127.0.0.1:8000")
args=parser.parse_args()
secret=os.getenv("PAYMENT_WEBHOOK_SECRET","whsec_aiopen_r2_test")
raw=json.dumps({"id":str(uuid.uuid4()),"type":"payment.succeeded",
                "data":{"order_id":args.order_id,"amount":args.amount}},separators=(",",":")).encode()
stamp=str(int(time.time()))
sig=hmac.new(secret.encode(),stamp.encode()+b"."+raw,hashlib.sha256).hexdigest()
response=httpx.post(args.url+"/api/payments/webhook",content=raw,
                    headers={"X-Signature":f"t={stamp},v1={sig}","Content-Type":"application/json"},timeout=30,trust_env=False)
print(response.status_code,response.text)
response.raise_for_status()
