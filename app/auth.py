import hashlib
import hmac
import os
import time
import uuid
import jwt
from functools import lru_cache
from fastapi import Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from . import config
from .db import db
from .errors import APIError

bearer = HTTPBearer(auto_error=False)

def new_id():
    return str(uuid.uuid4())

def password_hash(password, salt=None):
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return salt.hex() + ":" + digest.hex()

def verify_password(password, stored):
    if not stored:
        return False
    return hmac.compare_digest(password_hash(password, bytes.fromhex(stored.split(":")[0])), stored)

def token(actor):
    now = int(time.time())
    return jwt.encode({"sub": actor["id"], "role": actor["role"], "iat": now,
                       "exp": now + 86400}, config.JWT_SECRET, algorithm="HS256")

# Bounded, short-lived cache: JWT signature and expiry are still checked per request.
@lru_cache(maxsize=4096)
def find_actor(actor_id, time_bucket):
    with db.tx() as c:
        return c.one("SELECT id,role,capacity,lat,lng FROM actors WHERE id=?", (actor_id,))

def current_actor(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if not credentials:
        raise APIError(401, "UNAUTHENTICATED", "Bearer token required")
    try:
        claims = jwt.decode(credentials.credentials, config.JWT_SECRET, algorithms=["HS256"],
                            options={"require": ["sub", "role", "exp"]})
    except jwt.PyJWTError:
        raise APIError(401, "INVALID_TOKEN", "Invalid or expired token")
    actor = find_actor(claims["sub"], int(time.time() // 30))
    if not actor or actor["role"] != claims["role"]:
        raise APIError(401, "INVALID_TOKEN", "Unknown actor")
    return actor

def require(actor, *roles):
    if actor["role"] not in roles:
        raise APIError(403, "FORBIDDEN", "Role not permitted")

def rider_self(actor, rider_id):
    if actor["id"] != rider_id or actor["role"] != "rider":
        raise APIError(403, "FORBIDDEN", "Only the rider can perform this action")
