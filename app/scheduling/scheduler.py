from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.database.repository import Repository


class ScheduleConflictError(ValueError):
    pass


class InvalidScheduleError(ValueError):
    pass


def parse_custom_schedule(
    raw_text: str,
    default_time: str = "21:00",
    tz_name: str = "Asia/Kolkata",
    now: datetime | None = None,
) -> tuple[str, str, datetime]:
    """Parses 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM' (or 12h AM/PM) in Asia/Kolkata."""
    tz = ZoneInfo(tz_name)
    current = (now or datetime.now(tz)).astimezone(tz)

    m_date = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", raw_text.strip())
    if not m_date:
        raise InvalidScheduleError("Date must be in YYYY-MM-DD format")
    date_str = m_date.group(1)

    time_str = default_time
    m_ampm = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", raw_text, flags=re.IGNORECASE)
    m_24 = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", raw_text)
    if m_ampm:
        hr = int(m_ampm.group(1)) % 12
        if m_ampm.group(3).lower() == "pm":
            hr += 12
        mn = int(m_ampm.group(2) or 0)
        time_str = f"{hr:02d}:{mn:02d}"
    elif m_24:
        time_str = f"{int(m_24.group(1)):02d}:{m_24.group(2)}"

    try:
        dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    except ValueError as exc:
        raise InvalidScheduleError(f"Invalid calendar date/time: {exc}") from exc

    if dt <= current + timedelta(minutes=2):
        raise InvalidScheduleError(f"Requested schedule {dt.isoformat()} is in the past")
    return date_str, time_str, dt


def next_available_slot(
    repo: Repository,
    default_time: str = "21:00",
    tz_name: str = "Asia/Kolkata",
    external_slots: set[str] | None = None,
    now: datetime | None = None,
) -> tuple[str, str, datetime]:
    tz = ZoneInfo(tz_name)
    current = (now or datetime.now(tz)).astimezone(tz)
    hh, mm = map(int, default_time.split(":"))

    candidate = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if current >= candidate:
        candidate += timedelta(days=1)

    taken = repo.get_reserved_slots() | (external_slots or set())
    for _ in range(365):
        slot_key = f"{candidate.strftime('%Y-%m-%d')}T{default_time}"
        if slot_key not in taken:
            return candidate.strftime("%Y-%m-%d"), default_time, candidate
        candidate += timedelta(days=1)
    raise ScheduleConflictError("No available schedule slot found within 365 days")


def reserve_or_raise(
    repo: Repository,
    video_id: str,
    date_str: str,
    time_str: str,
    dt: datetime,
    external_slots: set[str] | None = None,
) -> str:
    slot_key = f"{date_str}T{time_str}"
    if external_slots and slot_key in external_slots:
        raise ScheduleConflictError(f"Schedule slot {slot_key} conflicts with an existing YouTube scheduled video")
    iso_str = dt.isoformat()
    if not repo.reserve_schedule_slot(video_id, slot_key, iso_str):
        raise ScheduleConflictError(f"Schedule slot {slot_key} is already reserved locally")
    return iso_str
