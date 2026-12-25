"""The trading date of an instant at an outlet: its business time zone and day cutoff.

Instants are stored in UTC. A trading day runs from the outlet's cutoff to the next one, in
the outlet's own time zone: with a 05:00 cutoff in Singapore, 03:30 local on 24 December
still belongs to 23 December. The database derives it the same way
(``datamatic.trading_date``); a test keeps the two equal.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def trading_date(at: datetime, timezone: str, cutoff: time | None) -> date:
    if at.tzinfo is None:
        raise ValueError("an instant needs a time zone")
    local = at.astimezone(ZoneInfo(timezone)).replace(tzinfo=None)
    shift = timedelta(hours=cutoff.hour, minutes=cutoff.minute) if cutoff else timedelta()
    return (local - shift).date()
