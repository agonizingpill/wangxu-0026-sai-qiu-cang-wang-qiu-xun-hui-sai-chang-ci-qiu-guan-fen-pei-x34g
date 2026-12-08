-- Batch dispatch orders: five-set planning, per-set primary/spare positions,
-- can occupation, idempotent retries and cancellation of unissued positions.
CREATE TABLE issue_orders (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_key text NOT NULL UNIQUE,
    match_code text NOT NULL REFERENCES tournament_matches(code),
    lot text NOT NULL REFERENCES ball_lots(code),
    prediction_job bigint NOT NULL REFERENCES jobs(id),
    status text NOT NULL CHECK (status IN ('planned','cancelled')),
    created_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE set_positions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id bigint NOT NULL REFERENCES issue_orders(id),
    match_code text NOT NULL REFERENCES tournament_matches(code),
    set_number integer NOT NULL CHECK (set_number BETWEEN 1 AND 5),
    role text NOT NULL CHECK (role IN ('primary','spare')),
    can_code text REFERENCES ball_cans(code),
    status text NOT NULL CHECK (status IN ('reserved','issued','cancelled','gap')),
    allocation_id bigint REFERENCES can_allocations(id)
);
-- Only one live slot per set/role; cancelled orders free the slot for re-dispatch.
CREATE UNIQUE INDEX one_live_slot ON set_positions(match_code,set_number,role)
    WHERE status IN ('reserved','issued','gap');
CREATE INDEX positions_by_order ON set_positions(order_id);
CREATE TABLE can_occupations (
    can_code text PRIMARY KEY REFERENCES ball_cans(code),
    position_id bigint NOT NULL REFERENCES set_positions(id),
    order_id bigint NOT NULL REFERENCES issue_orders(id),
    occupied_at timestamptz NOT NULL DEFAULT now()
);
