"""Five-set batch dispatch with per-set primary/spare positions and idempotent orders."""
from types import SimpleNamespace

from core.errors import DomainError
from domain import allocations
from domain.match_calendar import get
from domain.qualification_jobs import verify_job
from domain.warehouse import lot

SETS_PER_MATCH = 5
PRIMARY = "primary"
SPARE = "spare"
OPEN_STATES = ("gap", "cancelled")


def _order(conn, order_id, *, lock=False):
    query = "SELECT * FROM issue_orders WHERE id=%s"
    if lock:
        query += " FOR UPDATE"
    row = conn.execute(query, (order_id,)).fetchone()
    if row is None:
        raise DomainError(404, "Dispatch order not found")
    return row


def eligible_cans(conn, lot_code, warmup):
    """Certified same-lot match cans, sealed before warm-up and never occupied or issued."""
    return conn.execute(
        """
        SELECT b.*, c.witness_ref, c.witnessed_at
        FROM ball_cans b
        JOIN unopened_certificates c ON c.can_code = b.code
        WHERE b.lot=%s AND b.category='match_stock' AND c.intact=true AND c.witnessed_at<=%s
          AND NOT EXISTS (SELECT 1 FROM can_allocations a WHERE a.can_code=b.code)
          AND NOT EXISTS (SELECT 1 FROM can_occupations o WHERE o.can_code=b.code)
        ORDER BY b.code
        FOR UPDATE OF b
        """, (lot_code, warmup),
    ).fetchall()


def plan_order(conn, body, actor):
    # Serialize dispatch planning against concurrent orders/restocks/cancels so the
    # eligibility check and every occupation insert form one contention-free sequence.
    conn.execute("SELECT pg_advisory_xact_lock(884401)")
    existing = conn.execute(
        "SELECT * FROM issue_orders WHERE order_key=%s FOR UPDATE", (body.order_key,),
    ).fetchone()
    if existing is not None:
        if (existing["match_code"], existing["lot"], existing["prediction_job"]) != (
            body.match_code, body.lot, body.prediction_job
        ):
            raise DomainError(409, "Retrying a dispatch order must keep the same match, lot and qualification job")
        return read_order(conn, existing["id"])

    match = get(conn, body.match_code, lock=True)
    if match["sets"] != SETS_PER_MATCH:
        raise DomainError(409, "A dispatch order requires the five-set match format")
    lot(conn, body.lot, lock=True)
    verify_job(conn, body.prediction_job, body.match_code, body.lot)

    cans = eligible_cans(conn, body.lot, match["warmup_at"])
    if len(cans) < SETS_PER_MATCH:
        raise DomainError(
            409,
            f"Only {len(cans)} certified {body.lot} cans can fill {SETS_PER_MATCH} sets; "
            "an incomplete match is never dispatched as loose cans",
        )

    order = conn.execute(
        """
        INSERT INTO issue_orders(order_key,match_code,lot,prediction_job,status,created_by)
        VALUES (%s,%s,%s,%s,'planned',%s) RETURNING *
        """, (body.order_key, body.match_code, body.lot, body.prediction_job, actor),
    ).fetchone()

    def add_position(set_number, role, can):
        position = conn.execute(
            """
            INSERT INTO set_positions(order_id,match_code,set_number,role,can_code,status)
            VALUES (%s,%s,%s,%s,%s,%s) RETURNING *
            """,
            (order["id"], body.match_code, set_number, role,
             can["code"] if can else None, "reserved" if can else "gap"),
        ).fetchone()
        if can:
            conn.execute(
                "INSERT INTO can_occupations(can_code,position_id,order_id) VALUES (%s,%s,%s)",
                (can["code"], position["id"], order["id"]),
            )
        return position

    for set_number in range(1, SETS_PER_MATCH + 1):
        can = cans[set_number - 1]
        position = add_position(set_number, PRIMARY, can)
        record = allocations.issue(
            conn, body.match_code, set_number,
            SimpleNamespace(can_code=can["code"], prediction_job=body.prediction_job),
            actor, internal=True,
        )
        conn.execute(
            "UPDATE set_positions SET status='issued', allocation_id=%s WHERE id=%s",
            (record["id"], position["id"]),
        )
        # the can is now durably allocated; the planning-time occupation lock is released
        conn.execute("DELETE FROM can_occupations WHERE position_id=%s", (position["id"],))

    for set_number in range(1, SETS_PER_MATCH + 1):
        spare = cans[SETS_PER_MATCH + set_number - 1] if len(cans) >= SETS_PER_MATCH + set_number else None
        add_position(set_number, SPARE, spare)

    return read_order(conn, order["id"])


def restock(conn, order_id, actor):
    """Assign newly arrived certified cans only to still-unissued spare positions."""
    conn.execute("SELECT pg_advisory_xact_lock(884401)")
    order = _order(conn, order_id, lock=True)
    if order["status"] != "planned":
        raise DomainError(409, "A cancelled dispatch order cannot accept restock")
    match = get(conn, order["match_code"], lock=True)
    open_positions = conn.execute(
        """
        SELECT * FROM set_positions
        WHERE order_id=%s AND role=%s AND status IN ('gap','cancelled')
        ORDER BY set_number FOR UPDATE
        """, (order_id, SPARE),
    ).fetchall()
    if not open_positions:
        raise DomainError(409, "Every spare position is already filled; restock has no open slot")

    candidates = conn.execute(
        """
        SELECT b.*, c.witness_ref, c.witnessed_at
        FROM ball_cans b
        JOIN unopened_certificates c ON c.can_code = b.code
        WHERE b.lot=%s AND b.category='match_stock' AND c.intact=true AND c.witnessed_at<=%s
          AND NOT EXISTS (SELECT 1 FROM can_allocations a WHERE a.can_code=b.code)
          AND NOT EXISTS (SELECT 1 FROM can_occupations o WHERE o.can_code=b.code)
          AND NOT EXISTS (
              SELECT 1 FROM set_positions p
              WHERE p.match_code=%s AND p.can_code=b.code
                AND p.status IN ('reserved','issued')
          )
        ORDER BY b.code
        FOR UPDATE OF b
        """, (order["lot"], match["warmup_at"], order["match_code"]),
    ).fetchall()

    filled = []
    for position, can in zip(open_positions, candidates):
        conn.execute(
            "UPDATE set_positions SET can_code=%s, status='reserved' WHERE id=%s",
            (can["code"], position["id"]),
        )
        conn.execute(
            "INSERT INTO can_occupations(can_code,position_id,order_id) VALUES (%s,%s,%s)",
            (can["code"], position["id"], order_id),
        )
        filled.append({"set_number": position["set_number"], "can_code": can["code"],
                       "factory_seal": can["factory_seal"], "witness_ref": can["witness_ref"]})
    if not filled:
        raise DomainError(
            409,
            "Restock found no intact, pre-warmup certified, unoccupied cans for this lot; "
            "open spare positions stay as gaps",
        )
    return {"order_id": order_id, "restocked_by": actor, "filled": filled,
            "remaining_open_spare_sets": len(open_positions) - len(filled),
            "order": read_order(conn, order_id)}


def cancel(conn, order_id, actor):
    """Release every unissued position; umpire-held issued cans stay on their original match."""
    conn.execute("SELECT pg_advisory_xact_lock(884401)")
    order = _order(conn, order_id, lock=True)
    positions = conn.execute(
        "SELECT * FROM set_positions WHERE order_id=%s AND status IN ('reserved','gap','cancelled') FOR UPDATE",
        (order_id,),
    ).fetchall()
    released = []
    for position in positions:
        if position["can_code"] is not None and position["status"] == "reserved":
            conn.execute("DELETE FROM can_occupations WHERE position_id=%s", (position["id"],))
            released.append({"set_number": position["set_number"], "role": position["role"],
                             "can_code": position["can_code"]})
        conn.execute("UPDATE set_positions SET status='cancelled' WHERE id=%s", (position["id"],))
    return {"order_id": order_id, "cancelled_by": actor, "released": released,
            "order": read_order(conn, order_id)}


def read_order(conn, order_id):
    order = _order(conn, order_id)
    rows = conn.execute(
        """
        SELECT p.id,p.set_number,p.role,p.status,p.can_code,p.allocation_id,
               b.factory_seal,c.witness_ref,c.witnessed_at,
               w.opened_at,w.umpire_ref
        FROM set_positions p
        LEFT JOIN ball_cans b ON b.code=p.can_code
        LEFT JOIN unopened_certificates c ON c.can_code=p.can_code
        LEFT JOIN opening_witnesses w ON w.allocation_id=p.allocation_id
        WHERE p.order_id=%s ORDER BY p.set_number,p.role
        """, (order_id,),
    ).fetchall()
    sets = []
    for set_number in range(1, SETS_PER_MATCH + 1):
        pair = {row["role"]: row for row in rows if row["set_number"] == set_number}
        sets.append({"set_number": set_number, **_slot(pair.get(PRIMARY)), **_slot(pair.get(SPARE), "spare")})
    issued = sum(1 for row in rows if row["role"] == PRIMARY and row["status"] == "issued")
    reserved_spares = sum(1 for row in rows if row["role"] == SPARE and row["status"] == "reserved")
    open_spares = sum(1 for row in rows if row["role"] == SPARE and row["status"] in OPEN_STATES)
    return {"order": order, "sets": sets,
            "summary": {"primary_issued": issued, "spares_reserved": reserved_spares,
                        "spare_gaps": open_spares,
                        "spare_gap_sets": [row["set_number"] for row in rows
                                           if row["role"] == SPARE and row["status"] in OPEN_STATES]}}


def _slot(row, prefix="primary"):
    if row is None:
        return {prefix: None, f"{prefix}_gap": True}
    gap = row["status"] in OPEN_STATES or row["can_code"] is None
    return {
        prefix: None if row["can_code"] is None else {
            "can_code": row["can_code"],
            "factory_seal": row["factory_seal"],
            "witness_ref": row["witness_ref"],
            "witnessed_at": row["witnessed_at"],
            "position_status": row["status"],
            "allocation_id": row["allocation_id"],
            "opened_at": row["opened_at"],
            "umpire_ref": row["umpire_ref"],
        },
        f"{prefix}_gap": gap,
    }
