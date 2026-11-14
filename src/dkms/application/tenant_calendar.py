"""Today in the tenant time zone, from an injectable clock (design v0.3.0 section 6.5, S11-015e).

The clock is a callable returning an aware datetime, the same injection style as the other
application clocks (``job_gauges``, ``subprocess_parser``). Production uses ``utc_now``; tests pass
a fixed instant. The date arithmetic is pure and lives in ``dkms.domain.currency``.

One zone for the whole deployment: ``DKMS_TENANT_TIMEZONE``. There is no per-tenant zone table.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, tzinfo

from dkms.config import Settings
from dkms.domain.currency import parse_tenant_timezone, tenant_today

__all__ = ["Clock", "TenantCalendar", "utc_now"]

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    """The production clock: the current instant, aware, in UTC."""
    return datetime.now(UTC)


@dataclass(frozen=True)
class TenantCalendar:
    """The calendar date "today" in one zone, from one clock. No I/O."""

    zone: tzinfo
    clock: Clock = field(default=utc_now, compare=False)

    @classmethod
    def from_settings(cls, settings: Settings, *, clock: Clock = utc_now) -> TenantCalendar:
        """The calendar for ``DKMS_TENANT_TIMEZONE``. Settings already validated the name."""
        return cls(zone=parse_tenant_timezone(settings.tenant_timezone), clock=clock)

    @classmethod
    def utc(cls, *, clock: Clock = utc_now) -> TenantCalendar:
        """The default when a service is built without settings (tests, direct construction)."""
        return cls(zone=UTC, clock=clock)

    def today(self) -> date:
        """The date of the clock's instant in the tenant zone."""
        return tenant_today(self.clock(), self.zone)
