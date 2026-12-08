from fastapi import Request
from fastapi.responses import JSONResponse
from psycopg.errors import ForeignKeyViolation, UniqueViolation

from core.errors import DomainError


async def domain_error(_request: Request, exc: DomainError):
    return JSONResponse(status_code=exc.status, content={"detail": exc.detail})


async def write_conflict(_request: Request, exc: Exception):
    if isinstance(exc, ForeignKeyViolation):
        detail = "A referenced record changed"
    elif getattr(exc, "constraint_name", "") == "one_live_slot":
        detail = "This set already has a live primary or spare slot; release it before redispatch"
    elif getattr(exc, "table_name", "") == "can_occupations":
        detail = "This certified can is already occupied by another set position"
    elif getattr(exc, "table_name", "") == "can_allocations":
        detail = "This physical can was already issued"
    else:
        detail = "Record already exists"
    return JSONResponse(status_code=409, content={"detail": detail})


def install(app):
    app.add_exception_handler(DomainError, domain_error)
    app.add_exception_handler(ForeignKeyViolation, write_conflict)
    app.add_exception_handler(UniqueViolation, write_conflict)
