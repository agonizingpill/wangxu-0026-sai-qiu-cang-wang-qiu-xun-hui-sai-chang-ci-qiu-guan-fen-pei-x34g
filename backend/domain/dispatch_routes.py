"""Admin batch dispatch orders, restock, cancellation and per-set read-back."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import dispatch
from domain.contracts import DispatchOrderInput

router = APIRouter(tags=["五盘批量排单与备用"])


@router.post("/dispatch-orders", status_code=201)
def plan(body: DispatchOrderInput, actor=Depends(allow("admin"))):
    # READ COMMITTED plus FOR UPDATE row locks and unique indexes serialize concurrent
    # orders without raising serialization failures to the caller.
    with transaction() as conn:
        return dispatch.plan_order(conn, body, actor["username"])


@router.get("/dispatch-orders/{order_id}")
def read_back(order_id: int, _actor=Depends(allow())):
    with transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return dispatch.read_order(conn, order_id)


@router.post("/dispatch-orders/{order_id}/restock", status_code=200)
def restock(order_id: int, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return dispatch.restock(conn, order_id, actor["username"])


@router.post("/dispatch-orders/{order_id}/cancel", status_code=200)
def cancel(order_id: int, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return dispatch.cancel(conn, order_id, actor["username"])
