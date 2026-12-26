"""Small SQL adapter: PostgreSQL for deployment; SQLite for local learning/tests."""
import sqlite3
from contextlib import contextmanager
from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS actors (
 id TEXT PRIMARY KEY, role TEXT NOT NULL, name TEXT NOT NULL,
 email TEXT UNIQUE, password_hash TEXT, capacity INTEGER NOT NULL DEFAULT 0,
 lat DOUBLE PRECISION, lng DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS rider_locations (
 rider_id TEXT PRIMARY KEY REFERENCES actors(id),
 lat DOUBLE PRECISION NOT NULL, lng DOUBLE PRECISION NOT NULL,
 last_seen DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS locations_seen ON rider_locations(last_seen);
CREATE TABLE IF NOT EXISTS orders (
 id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES actors(id),
 restaurant_id TEXT NOT NULL REFERENCES actors(id),
 rider_id TEXT REFERENCES actors(id), status TEXT NOT NULL,
 payment_status TEXT NOT NULL DEFAULT 'PENDING',
 total NUMERIC NOT NULL CHECK(total > 0), items TEXT NOT NULL,
 pickup_lat DOUBLE PRECISION NOT NULL, pickup_lng DOUBLE PRECISION NOT NULL,
 dropoff_lat DOUBLE PRECISION NOT NULL, dropoff_lng DOUBLE PRECISION NOT NULL,
 idem_key TEXT NOT NULL, request_hash TEXT NOT NULL,
 created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
 ready_at DOUBLE PRECISION, assigned_at DOUBLE PRECISION,
 UNIQUE(customer_id, idem_key)
);
CREATE INDEX IF NOT EXISTS orders_rider ON orders(rider_id, status);
CREATE TABLE IF NOT EXISTS offers (
 id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
 rider_id TEXT NOT NULL REFERENCES actors(id), status TEXT NOT NULL,
 created_at DOUBLE PRECISION NOT NULL, expires_at DOUBLE PRECISION NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_offer ON offers(order_id) WHERE status='PENDING';
CREATE UNIQUE INDEX IF NOT EXISTS one_accepted_offer ON offers(order_id) WHERE status='ACCEPTED';
CREATE INDEX IF NOT EXISTS offers_rider ON offers(rider_id, status, expires_at);
CREATE INDEX IF NOT EXISTS offers_order ON offers(order_id, created_at);
CREATE TABLE IF NOT EXISTS dispatch_jobs (
 order_id TEXT PRIMARY KEY REFERENCES orders(id), available_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_due ON dispatch_jobs(available_at);
CREATE TABLE IF NOT EXISTS payment_events (
 id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
 amount NUMERIC NOT NULL, received_at DOUBLE PRECISION NOT NULL
);
"""

class DB:
    def __init__(self, url):
        self.postgres = not url.startswith("sqlite:///")
        self.url = url
        self.pool = None
        if self.postgres:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            self.pool = ConnectionPool(url, min_size=1, max_size=15,
                                       kwargs={"row_factory": dict_row, "autocommit": True}, open=False)
        else:
            self.path = url.removeprefix("sqlite:///")

    def start(self):
        if not self.postgres:
            with sqlite3.connect(self.path, timeout=15) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
        if self.pool:
            self.pool.open(wait=True)
        with self.tx(write=True) as c:
            if self.postgres and config.POSTGIS_ENABLED:
                c.execute("CREATE EXTENSION IF NOT EXISTS postgis")
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    c.execute(stmt)
            if self.postgres and config.POSTGIS_ENABLED:
                c.execute("""CREATE INDEX IF NOT EXISTS locations_geo ON rider_locations
                    USING GIST ((ST_SetSRID(ST_MakePoint(lng, lat),4326)::geography))""")
            if self.postgres:
                from .pg_dispatch import install
                install(c, config.POSTGIS_ENABLED)
                from . import pg_actions
                pg_actions.install(c)

    def close(self):
        if self.pool:
            self.pool.close()

    @contextmanager
    def tx(self, write=False):
        if self.postgres:
            with self.pool.connection() as conn:
                if write:
                    with conn.transaction():
                        yield Session(conn, True)
                else:
                    yield Session(conn, True)
        else:
            conn = sqlite3.connect(self.path, timeout=15)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA foreign_keys=ON")
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                else:
                    conn.execute("BEGIN")
                yield Session(conn, False)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

class Session:
    def __init__(self, conn, postgres):
        self.conn = conn
        self.postgres = postgres

    def execute(self, sql, args=()):
        if self.postgres:
            sql = sql.replace("?", "%s")
        return self.conn.execute(sql, args)

    def one(self, sql, args=()):
        row = self.execute(sql, args).fetchone()
        return dict(row) if row is not None else None

    def all(self, sql, args=()):
        return [dict(row) for row in self.execute(sql, args).fetchall()]

    def lock(self, sql, args=(), skip=False):
        return self.one(sql + (" FOR UPDATE" + (" SKIP LOCKED" if skip else "") if self.postgres else ""), args)

db = DB(config.DATABASE_URL)
