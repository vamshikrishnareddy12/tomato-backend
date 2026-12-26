"""Run from project root: python -m scripts.create_admin admin@example.com"""
import sys
from getpass import getpass
from app.auth import new_id,password_hash
from app.db import db

if __name__=="__main__":
    email=sys.argv[1].lower()
    password=getpass("Admin password (8+ characters): ")
    if len(password)<8:
        raise SystemExit("Password too short")
    db.start()
    try:
        with db.tx(write=True) as c:
            c.execute("INSERT INTO actors(id,role,name,email,password_hash) VALUES(?,?,?,?,?)",
                    (new_id(),"admin","Admin",email,password_hash(password)))
        print("Admin created; use /api/auth/login")
    finally:
        db.close()
