"""India + US festival/holiday lookup. This is what lets the event-selection
skill give cultural moments (Diwali, Dussehra, Eid, Independence Day,
Republic Day, Thanksgiving, Christmas, Labor Day, Presidents Day, ...)
precedence over ordinary trending news (sports, finance, policy) when
"today" or "tomorrow" is one of them.

Sources, in order:
  1. The editable event list: a YAML file in S3 (EVENTS_S3_BUCKET /
     EVENTS_S3_KEY, re-read every EVENTS_REFRESH_MINUTES), so next year's
     dates or new events can be added without a code change. If S3 can't
     be reached or the file is invalid, the copy bundled with the code
     (prompts/festivals_static.yaml, same format) is used instead.
  2. The `holidays` PyPI package (India's Hindu/Islamic festival
     categories when the installed version has them, plus the US federal
     calendar), for dates the list doesn't name.

Caveat: Eid al-Fitr and Eid al-Adha follow the lunar Hijri calendar, so
their Gregorian dates shift every year — the event list needs a yearly
review.
"""
import os
import time
from datetime import date, timedelta

import yaml

from ibex_api.modules.ad_studio.core.config import settings

_STATIC_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "prompts", "festivals_static.yaml")

# The last list read from S3 and when; reused until EVENTS_REFRESH_MINUTES pass.
_cache = {"table": None, "loaded_at": 0.0}


class EventListError(ValueError):
    pass


def parse_event_table(text: str) -> dict:
    """Parses and checks an event list: {"YYYY-MM-DD": [{country, name}, ...]}.
    Raises EventListError naming the first bad entry, so one typo can't
    silently drop events."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise EventListError(f"not valid YAML: {e}")
    if not isinstance(data, dict):
        raise EventListError("the file must be a list of dates, one per line")
    table = {}
    for key, entries in data.items():
        day = key.isoformat() if isinstance(key, date) else str(key)
        try:
            date.fromisoformat(day)
        except ValueError:
            raise EventListError(f"{day!r} is not a date in YYYY-MM-DD form")
        if not isinstance(entries, list) or not entries:
            raise EventListError(f"{day}: expected a list like [{{country: \"US\", name: \"...\"}}]")
        for entry in entries:
            if not isinstance(entry, dict) or not str(entry.get("name") or "").strip():
                raise EventListError(f"{day}: every event needs a name")
        table[day] = [{"country": str(e.get("country") or "US"), "name": str(e["name"]).strip()} for e in entries]
    return table


def _read_bundled_table() -> dict:
    try:
        with open(_STATIC_PATH, "r", encoding="utf-8") as f:
            return parse_event_table(f.read())
    except (FileNotFoundError, EventListError) as e:
        print(f"[festival] bundled event list unusable: {e}")
        return {}


def _read_s3_table():
    """The S3 event list, or None when it isn't configured, can't be read
    or is invalid (the caller then uses the bundled copy)."""
    if not settings.events_s3_bucket or not settings.events_s3_key:
        return None
    location = f"s3://{settings.events_s3_bucket}/{settings.events_s3_key}"
    try:
        from ibex_api.modules.ad_studio.tools.secrets_tool import aws_client

        obj = aws_client("s3").get_object(Bucket=settings.events_s3_bucket, Key=settings.events_s3_key)
        table = parse_event_table(obj["Body"].read().decode("utf-8"))
        print(f"[festival] loaded {len(table)} event dates from {location}")
        return table
    except EventListError as e:
        print(f"[festival] {location} is invalid ({e}) — using the bundled list")
    except Exception as e:
        print(f"[festival] could not read {location} ({e}) — using the bundled list")
    return None


def load_event_table() -> dict:
    """The current event list: S3 if available (cached for
    EVENTS_REFRESH_MINUTES), else the bundled copy."""
    if _cache["table"] is not None and time.time() - _cache["loaded_at"] < settings.events_refresh_minutes * 60:
        return _cache["table"]
    table = _read_s3_table()
    if table is None:
        table = _read_bundled_table()
    _cache["table"], _cache["loaded_at"] = table, time.time()
    return table


def _from_holidays_package(check_date: date):
    try:
        import holidays
    except ImportError:
        return None

    hits = []

    try:
        in_categories = getattr(holidays, "HINDU", None), getattr(holidays, "ISLAMIC", None)
        in_categories = tuple(c for c in in_categories if c)
        india = holidays.India(years=check_date.year, categories=in_categories) if in_categories else holidays.India(years=check_date.year)
    except TypeError:
        india = holidays.India(years=check_date.year)
    except Exception:
        india = {}

    try:
        us = holidays.US(years=check_date.year)
    except Exception:
        us = {}

    if check_date in india:
        hits.append(("India", india.get(check_date)))
    if check_date in us:
        hits.append(("US", us.get(check_date)))

    return hits or None


def _from_event_table(check_date: date):
    entries = load_event_table().get(check_date.isoformat(), [])
    return [(e["country"], e["name"]) for e in entries] or None


def get_festival_for_date(check_date: date):
    """Returns a list of (country, festival_name) tuples for the given
    date, or None if it isn't a tracked festival/holiday. The editable
    event list wins, so an edit there always takes effect."""
    return _from_event_table(check_date) or _from_holidays_package(check_date)


def get_upcoming_festival():
    """Checks today, then tomorrow, for a tracked India/US festival or
    national holiday. Returns a dict {when, country, name} for the first
    match found, or None if neither day has one."""
    today = date.today()
    for label, d in (("today", today), ("tomorrow", today + timedelta(days=1))):
        hits = get_festival_for_date(d)
        if hits:
            country, name = hits[0]
            return {"when": label, "date": d.isoformat(), "country": country, "name": name}
    return None
