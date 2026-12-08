"""Tie a certified can to one set and consume the can exactly once."""
from core.errors import DomainError
from domain.contracts import Category
from domain.match_calendar import get
from domain.qualification_jobs import verify_job
from domain.seal_checks import require_certificate
from domain.warehouse import can


def issue(conn, code, set_number, body, actor, *, previous=None, internal=False):
    match = get(conn, code, lock=True)
    if not 1 <= set_number <= match["sets"]:
        raise DomainError(409, "This set number is outside the match format")
    item = can(conn, body.can_code, lock=True)
    if item["category"] != Category.STOCK:
        raise DomainError(409, "Sacrificial lab cans cannot go to a tournament match")
    require_certificate(conn, item["code"], match["warmup_at"])
    verify_job(conn, body.prediction_job, code, item["lot"])
    if conn.execute("SELECT 1 FROM can_allocations WHERE can_code=%s", (item["code"],)).fetchone():
        raise DomainError(409, "This physical can was already issued")
    if not internal:
        reserved = conn.execute(
            """
            SELECT 1 FROM can_occupations o JOIN set_positions p ON p.id=o.position_id
            WHERE o.can_code=%s AND p.status='reserved'
            """, (item["code"],),
        ).fetchone()
        if reserved is not None:
            raise DomainError(
                409,
                "This certified can is reserved by a dispatch order; use that order's spare replacement flow",
            )
    record = conn.execute(
        """
        INSERT INTO can_allocations(match_code,set_number,can_code,prediction_job,replaces,issued_by)
        VALUES (%s,%s,%s,%s,%s,%s) RETURNING *
        """, (code, set_number, item["code"], body.prediction_job, previous, actor),
    ).fetchone()
    if not internal:
        consume_reservation(conn, record)
    return record


def consume_reservation(conn, record):
    """Promote a reserved spare position to issued and release its occupation lock."""
    conn.execute(
        """
        UPDATE set_positions SET status='issued', allocation_id=%s
        WHERE id=(SELECT position_id FROM can_occupations WHERE can_code=%s)
          AND status='reserved'
        """, (record["id"], record["can_code"]),
    )
    conn.execute("DELETE FROM can_occupations WHERE can_code=%s", (record["can_code"],))


def get_allocation(conn, code, allocation_id):
    row = conn.execute(
        "SELECT * FROM can_allocations WHERE id=%s AND match_code=%s",
        (allocation_id, code),
    ).fetchone()
    if not row:
        raise DomainError(409, "Consumption or replacement must stay inside the same match")
    return row
