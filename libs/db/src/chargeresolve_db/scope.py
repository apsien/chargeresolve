"""Tenant (merchant) scope for ChargeResolve's database sessions.

Every statement run through a session from `sessions()` needs a scope, set by the caller for
the work it does:
- `tenant_scope(tenant_id)`: selects, updates, and deletes see only that tenant's rows (a
  row of another tenant, even looked up by its id, doesn't exist), and new rows must be
  that tenant's;
- `system_scope()`: every tenant's rows, for the few places that work across tenants on
  purpose (listing every pending approval; looking up which tenant a record belongs to,
  before working in that tenant's scope).

Without one, the statement raises NoTenantScope: a forgotten scope fails instead of
reading every tenant's rows. The scope is a context variable, so it follows the code that
set it, including tasks it starts, and concurrent requests each have their own.
"""

import functools
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria

from chargeresolve_db.models import Base


class NoTenantScope(Exception):
    """A database statement ran outside tenant_scope and system_scope."""


class WrongTenant(Exception):
    """A row was about to be written for a tenant other than the current scope's."""


class _System:
    def __repr__(self) -> str:
        return "<system scope>"


SYSTEM: Final = _System()
_scope: ContextVar[str | _System | None] = ContextVar("tenant_scope", default=None)

# Every table with a tenant_id column (merchants have none of their own: their id is the tenant).
TENANT_OWNED: Final = tuple(
    mapper.class_ for mapper in Base.registry.mappers if "tenant_id" in mapper.columns
)


@contextmanager
def tenant_scope(tenant_id: str) -> Iterator[None]:
    token = _scope.set(tenant_id)
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def system_scope() -> Iterator[None]:
    token = _scope.set(SYSTEM)
    try:
        yield
    finally:
        _scope.reset(token)


def current_scope() -> str | _System:
    """The tenant id, or SYSTEM. Raises NoTenantScope outside both."""
    scope = _scope.get()
    if scope is None:
        raise NoTenantScope("No tenant scope: use tenant_scope() or system_scope()")
    return scope


def current_tenant() -> str | None:
    """The tenant id in a tenant's scope, else None (for the logs)."""
    scope = _scope.get()
    return scope if isinstance(scope, str) else None


def require_tenant(tenant_id: str) -> None:
    """Raises WrongTenant unless the current scope is this tenant's."""
    scope = current_scope()
    if scope != tenant_id:
        raise WrongTenant(f"Working on {tenant_id}'s data in the scope of {scope!r}")


class TenantSession(Session):
    """A session whose statements are scoped (see the module docstring)."""


@event.listens_for(TenantSession, "do_orm_execute")
def _scope_statement(state: ORMExecuteState) -> None:
    scope = current_scope()
    if isinstance(scope, _System) or not (state.is_select or state.is_update or state.is_delete):
        return
    state.statement = state.statement.options(*_criteria(scope))


@functools.lru_cache(maxsize=1024)
def _criteria(tenant_id: str) -> tuple[Any, ...]:
    """A tenant's criteria, one per tenant-owned table, made once: making them for every
    statement was a tenth of a service's CPU under load."""
    return tuple(
        with_loader_criteria(owned, lambda cls: cls.tenant_id == tenant_id, include_aliases=True)
        for owned in TENANT_OWNED
    )


@event.listens_for(TenantSession, "before_flush")
def _check_new_rows(session: Session, flush_context: Any, instances: Any) -> None:
    scope = current_scope()
    if isinstance(scope, _System):
        return
    for row in session.new:
        if isinstance(row, TENANT_OWNED) and row.tenant_id != scope:
            raise WrongTenant(f"A {type(row).__name__} for {row.tenant_id} in the scope of {scope}")


def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Scoped sessions; objects stay readable after commit."""
    return async_sessionmaker(engine, expire_on_commit=False, sync_session_class=TenantSession)
