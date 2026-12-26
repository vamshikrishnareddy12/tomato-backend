"""Single-round-trip PostgreSQL transactions for the high-volume endpoints."""
import json
from .auth import new_id
from .db import db
from .errors import APIError

def install(c):
    c.execute("""
    CREATE OR REPLACE FUNCTION tomato_pay(eid text, oid text, amount_due numeric)
    RETURNS text LANGUAGE plpgsql VOLATILE AS $$
    DECLARE
        ord record;
        ts double precision;
    BEGIN
        SELECT * INTO ord FROM orders WHERE id=oid FOR UPDATE;
        IF NOT FOUND THEN RETURN 'ORDER_NOT_FOUND'; END IF;
        IF ord.total<>amount_due THEN RETURN 'AMOUNT_MISMATCH'; END IF;
        IF ord.status='CANCELLED' THEN RETURN 'ORDER_CANCELLED'; END IF;
        IF ord.payment_status='PAID' THEN
            IF EXISTS(SELECT 1 FROM payment_events WHERE id=eid) THEN RETURN 'REPLAYED_EVENT'; END IF;
            RETURN 'ALREADY_PAID';
        END IF;
        ts:=extract(epoch FROM clock_timestamp());
        INSERT INTO payment_events(id,order_id,amount,received_at)
        VALUES(eid,oid,amount_due,ts) ON CONFLICT(id) DO NOTHING;
        IF NOT FOUND THEN RETURN 'REPLAYED_EVENT'; END IF;
        UPDATE orders SET payment_status='PAID',updated_at=ts WHERE id=oid;
        RETURN 'OK';
    END; $$;
    """)
    c.execute("""
    CREATE OR REPLACE FUNCTION tomato_accept(rid text, fid text, silence double precision)
    RETURNS jsonb LANGUAGE plpgsql VOLATILE AS $$
    DECLARE
        ord record;
        offer record;
        cap integer;
        oid text;
        ts double precision;
        slots bigint;
    BEGIN
        SELECT order_id INTO oid FROM offers WHERE id=fid AND rider_id=rid;
        IF NOT FOUND THEN RETURN jsonb_build_object('error','OFFER_NOT_FOUND'); END IF;
        SELECT * INTO ord FROM orders WHERE id=oid FOR UPDATE;
        SELECT capacity INTO cap FROM actors WHERE id=rid AND role='rider' FOR UPDATE;
        IF NOT FOUND THEN RETURN jsonb_build_object('error','OFFER_NOT_FOUND'); END IF;
        SELECT * INTO offer FROM offers WHERE id=fid;
        IF offer.status='ACCEPTED' AND ord.rider_id=rid THEN RETURN to_jsonb(ord); END IF;
        ts:=extract(epoch FROM clock_timestamp());
        IF offer.status<>'PENDING' OR offer.expires_at<=ts THEN
            RETURN jsonb_build_object('error','OFFER_EXPIRED');
        END IF;
        IF ord.status<>'READY' OR ord.rider_id IS NOT NULL THEN
            RETURN jsonb_build_object('error','ORDER_UNAVAILABLE');
        END IF;
        IF NOT EXISTS(SELECT 1 FROM rider_locations WHERE rider_id=rid AND last_seen>ts-silence)
            THEN RETURN jsonb_build_object('error','RIDER_OFFLINE'); END IF;
        SELECT (SELECT count(*) FROM orders WHERE rider_id=rid AND status IN ('READY','PICKED_UP'))+
               (SELECT count(*) FROM offers WHERE rider_id=rid AND status='PENDING' AND expires_at>ts)
               INTO slots;
        IF slots>cap THEN RETURN jsonb_build_object('error','CAPACITY_EXCEEDED'); END IF;
        UPDATE orders SET rider_id=rid,assigned_at=ts,updated_at=ts WHERE id=oid RETURNING * INTO ord;
        UPDATE offers SET status='ACCEPTED' WHERE id=fid;
        DELETE FROM dispatch_jobs WHERE order_id=oid;
        RETURN to_jsonb(ord);
    END; $$;
    """)

def create(actor,body,key,digest):
    """Use the unique customer/key constraint as the concurrency guard."""
    with db.tx() as c:
        row=c.one("""
        INSERT INTO orders(id,customer_id,restaurant_id,status,total,items,
           pickup_lat,pickup_lng,dropoff_lat,dropoff_lng,idem_key,request_hash,created_at,updated_at)
        SELECT ?,?,a.id,'PLACED',?,?,
           COALESCE(?::float8,a.lat),COALESCE(?::float8,a.lng),?::float8,?::float8,?,?,
           extract(epoch FROM statement_timestamp()),extract(epoch FROM statement_timestamp())
        FROM actors a WHERE a.id=? AND a.role='restaurant'
           AND (a.lat IS NOT NULL OR ?::boolean) AND (a.lng IS NOT NULL OR ?::boolean)
        ON CONFLICT(customer_id,idem_key) DO NOTHING RETURNING *
        """,(new_id(),actor['id'],body.total,json.dumps([i.model_dump(mode='json') for i in body.items]),
             body.pickup.lat if body.pickup else None,body.pickup.lng if body.pickup else None,
             body.dropoff.lat if body.dropoff else actor['lat'],body.dropoff.lng if body.dropoff else actor['lng'],
             key,digest,body.restaurant_id,bool(body.pickup),bool(body.pickup)))
        if row:
            return row,True
        row=c.one("SELECT * FROM orders WHERE customer_id=? AND idem_key=?",(actor['id'],key))
        if row:
            if row['request_hash']!=digest:
                raise APIError(409,'IDEMPOTENCY_CONFLICT','Key already used for a different request')
            return row,False
        if not c.one("SELECT id FROM actors WHERE id=? AND role='restaurant'",(body.restaurant_id,)):
            raise APIError(404,'RESTAURANT_NOT_FOUND','Restaurant not found')
        raise APIError(422,'LOCATION_REQUIRED','Pickup coordinates required')

def transition(actor,oid,desired,previous):
    # Conditional UPDATE takes the row lock and rechecks the predicate after waiting.
    # Unmatched requests go through the original detailed error checks in orders.py.
    restaurant=desired in ('ACCEPTED','READY')
    role='restaurant' if restaurant else 'rider'
    if actor['role'] not in (role,'admin'):
        return None
    owner='restaurant_id' if restaurant else 'rider_id'
    with db.tx() as c:
        return c.one(f"""
        WITH changed AS (
          UPDATE orders SET status=?,updated_at=extract(epoch FROM statement_timestamp()),
             ready_at=CASE WHEN ?='READY' THEN extract(epoch FROM statement_timestamp()) ELSE ready_at END
          WHERE id=? AND status=? AND payment_status='PAID' AND {owner} IS NOT NULL
            AND ({owner}=? OR ?::boolean) RETURNING *
        ), queued AS (
          INSERT INTO dispatch_jobs(order_id,available_at)
          SELECT id,ready_at FROM changed WHERE status='READY'
          ON CONFLICT(order_id) DO NOTHING
        ) SELECT * FROM changed
        """,(desired,desired,oid,previous,actor['id'],actor['role']=='admin'))
