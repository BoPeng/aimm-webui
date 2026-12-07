"""The Listings view: the tenants' evaluations, filtered and sorted, and their CSV export."""

from __future__ import annotations

import csv
import io
import time
from typing import Any, Dict, Iterable, Iterator, List

from ai_marketplace_monitor.engine import Engine
from ai_marketplace_monitor.evaluations import EXCLUDED, NOTIFIED, REJECTED, iter_evaluations

STAGES = (EXCLUDED, REJECTED, NOTIFIED)
SORT_KEYS = ("time", "rating")
# the API never returns more rows than this, whatever ``limit`` asks for
MAX_LIMIT = 2000
CSV_COLUMNS = [
    "time",
    "tenant",
    "item",
    "marketplace",
    "stage",
    "rating",
    "reason",
    "ai_comment",
    "title",
    "price",
    "previous_price",
    "state",
    "location",
    "seller",
    "condition",
    "url",
]
# leading characters a spreadsheet may read as a formula
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def records(engine: Engine, tenants: Iterable[str]) -> List[Dict[str, Any]]:
    """The evaluations of the tenants, each a dict with its ``tenant``."""
    found = []
    for name in tenants:
        tenant = engine.tenants[name]
        for record in iter_evaluations(tenant.store, days=tenant.days):
            found.append({**record.to_dict(), "tenant": name})
    return found


def _searchable(record: Dict[str, Any]) -> str:
    keys = ("title", "seller", "location", "reason", "ai_comment", "price")
    return " ".join(str(record.get(k) or "") for k in keys).lower()


def select(
    found: Iterable[Dict[str, Any]],
    *,
    since: float | None = None,
    item: str | None = None,
    stage: str | None = None,
    min_rating: int | None = None,
    text: str | None = None,
    sort: str = "time",
    descending: bool = True,
) -> List[Dict[str, Any]]:
    """The matching records, sorted by ``sort`` ("time" or "rating"), newest first by default.

    ``text`` matches title, seller, location, price, reason and AI comment, ignoring case.
    Sorting by rating puts unrated listings last either way, and orders equal ratings
    newest first.
    """
    needle = (text or "").strip().lower()
    matched = [
        r
        for r in found
        if (since is None or r["time"] >= since)
        and (item is None or r["item"] == item)
        and (stage is None or r["stage"] == stage)
        and (min_rating is None or (r["rating"] is not None and r["rating"] >= min_rating))
        and (not needle or needle in _searchable(r))
    ]
    matched.sort(key=lambda r: r["time"], reverse=sort == "rating" or descending)
    if sort == "rating":
        # stable sorts: rated before unrated, then by rating, newest first among equals
        matched.sort(key=lambda r: r["rating"] or 0, reverse=descending)
        matched.sort(key=lambda r: r["rating"] is None)
    return matched


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


def iter_csv(found: Iterable[Dict[str, Any]]) -> Iterator[str]:
    """The records as CSV, a row at a time (header first), the time in local time."""
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=CSV_COLUMNS, extrasaction="ignore")

    def drain() -> str:
        text = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate()
        return text

    writer.writeheader()
    yield drain()
    for record in found:
        row = {key: _cell(value) for key, value in record.items()}
        row["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record["time"]))
        writer.writerow(row)
        yield drain()
