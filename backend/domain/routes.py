"""Mount stock, court and consumption APIs."""
from fastapi import APIRouter

from domain import courtside_routes, dispatch_routes, event_routes, warehouse_routes

router = APIRouter()
for module in (warehouse_routes, event_routes, dispatch_routes, courtside_routes):
    router.include_router(module.router)
