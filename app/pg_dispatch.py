"""Server-side dispatch transaction: one database round trip per job.

The function is VOLATILE, so PostgreSQL READ COMMITTED statements obtain fresh
snapshots. Lock order is identical to the Python accept handler: order, rider.
"""
def install(c, postgis):
    location = "ST_SetSRID(ST_MakePoint(l.lng,l.lat),4326)::geography"
    pickup = "ST_SetSRID(ST_MakePoint(ord.pickup_lng,ord.pickup_lat),4326)::geography"
    if postgis:
        distance = f"ST_Distance({location},{pickup})"
        within = f"ST_DWithin({location},{pickup},p_radius_m)"
    else:
        # PostgreSQL-only test fallback when the spatial extension isn't installed.
        distance = """12742000 * asin(sqrt(least(1.0,greatest(0.0,
            power(sin(radians(l.lat-ord.pickup_lat)/2),2) +
            cos(radians(l.lat))*cos(radians(ord.pickup_lat))*
            power(sin(radians(l.lng-ord.pickup_lng)/2),2)))))"""
        within = f"({distance}) <= p_radius_m"
    c.execute(f"""
    CREATE OR REPLACE FUNCTION tomato_dispatch_one(
        p_offer_id text, p_radius_m double precision,
        p_offline double precision, p_offer_seconds double precision
    ) RETURNS boolean LANGUAGE plpgsql VOLATILE AS $dispatch$
    DECLARE
        ord record;
        candidate record;
        now_ts double precision := extract(epoch from clock_timestamp());
        due_at double precision;
        expiry double precision;
        cap integer;
        active_load bigint;
        seen_ts double precision;
    BEGIN
        SELECT o.* INTO ord FROM dispatch_jobs j JOIN orders o ON o.id=j.order_id
        WHERE j.available_at<=now_ts
        ORDER BY j.available_at,j.order_id LIMIT 1
        FOR UPDATE OF o SKIP LOCKED;
        IF NOT FOUND THEN RETURN false; END IF;

        SELECT j.available_at INTO due_at FROM dispatch_jobs j WHERE j.order_id=ord.id;
        IF NOT FOUND OR due_at>extract(epoch from clock_timestamp()) THEN RETURN false; END IF;
        IF ord.status<>'READY' OR ord.rider_id IS NOT NULL THEN
            DELETE FROM dispatch_jobs j WHERE j.order_id=ord.id;
            RETURN true;
        END IF;

        now_ts := extract(epoch from clock_timestamp());
        UPDATE offers f SET status='EXPIRED' WHERE f.order_id=ord.id
            AND f.status='PENDING' AND f.expires_at<=now_ts;
        SELECT f.expires_at INTO expiry FROM offers f
            WHERE f.order_id=ord.id AND f.status='PENDING';
        IF FOUND THEN
            UPDATE dispatch_jobs j SET available_at=expiry WHERE j.order_id=ord.id;
            RETURN true;
        END IF;

        -- Pre-filter by capacity and radius, but always re-check under the rider lock.
        FOR candidate IN
            SELECT l.rider_id, {distance} AS distance_m
            FROM rider_locations l JOIN actors a ON a.id=l.rider_id
            LEFT JOIN (
                SELECT f.rider_id, max(f.created_at) AS last_offer
                FROM offers f WHERE f.order_id=ord.id GROUP BY f.rider_id
            ) history ON history.rider_id=l.rider_id
            WHERE a.role='rider' AND l.last_seen>now_ts-p_offline
            AND {within}
            AND (history.last_offer IS NULL OR history.last_offer<=now_ts-2*p_offer_seconds)
            AND a.capacity >
                (SELECT count(*) FROM orders o WHERE o.rider_id=a.id AND o.status IN ('READY','PICKED_UP')) +
                (SELECT count(*) FROM offers f WHERE f.rider_id=a.id AND f.status='PENDING' AND f.expires_at>now_ts)
            ORDER BY history.last_offer NULLS FIRST,distance_m,l.rider_id
        LOOP
            SELECT a.capacity INTO cap FROM actors a
                WHERE a.id=candidate.rider_id AND a.role='rider'
                FOR UPDATE SKIP LOCKED;
            IF NOT FOUND THEN CONTINUE; END IF;

            now_ts := extract(epoch from clock_timestamp());
            SELECT l.last_seen INTO seen_ts FROM rider_locations l WHERE l.rider_id=candidate.rider_id;
            IF NOT FOUND OR seen_ts<=now_ts-p_offline THEN CONTINUE; END IF;
            SELECT
                (SELECT count(*) FROM orders o WHERE o.rider_id=candidate.rider_id AND o.status IN ('READY','PICKED_UP')) +
                (SELECT count(*) FROM offers f WHERE f.rider_id=candidate.rider_id AND f.status='PENDING' AND f.expires_at>now_ts)
                INTO active_load;
            IF active_load>=cap THEN CONTINUE; END IF;

            expiry := now_ts+p_offer_seconds;
            INSERT INTO offers(id,order_id,rider_id,status,created_at,expires_at)
                VALUES(p_offer_id,ord.id,candidate.rider_id,'PENDING',now_ts,expiry);
            UPDATE dispatch_jobs j SET available_at=expiry WHERE j.order_id=ord.id;
            RETURN true;
        END LOOP;
        UPDATE dispatch_jobs j SET available_at=extract(epoch from clock_timestamp())+2 WHERE j.order_id=ord.id;
        RETURN true;
    END;
    $dispatch$;
    """)
