from __future__ import annotations

import json
import zlib
from datetime import date, datetime, timedelta
from typing import Any

from .db import connect, transaction, utc_now


def _encode(payload: Any) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return zlib.compress(raw, level=6)


def _decode(payload: bytes) -> Any:
    return json.loads(zlib.decompress(payload).decode("utf-8"))


def _row_count(payload: Any) -> int:
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        items = payload.get("daily_items") or payload.get("items") or payload.get("rows")
        if isinstance(items, list):
            return len(items)
        if isinstance(items, dict):
            return sum(len(value) if isinstance(value, (dict, list)) else 1 for value in items.values())
    return 0


def save_fetch_snapshot(
    account_id: int,
    dataset: str,
    start: str,
    end: str,
    payload: Any,
    *,
    row_count: int | None = None,
) -> int:
    """Append one immutable copy of an actual API fetch.

    Snapshots are never updated or deleted by the synchronizer.  The current
    per-day cache is stored separately, so retaining audit history does not
    make cache reads slower.
    """

    with transaction() as conn:
        cursor = conn.execute(
            """INSERT INTO api_fetch_snapshots
               (account_id,dataset,source_start,source_end,payload_blob,row_count,fetched_at)
               VALUES(?,?,?,?,?,?,?)""",
            (
                account_id,
                dataset,
                start,
                end,
                _encode(payload),
                _row_count(payload) if row_count is None else int(row_count),
                utc_now(),
            ),
        )
        return int(cursor.lastrowid)


def save_daily_cache(
    account_id: int,
    dataset: str,
    start: str,
    end: str,
    daily_payloads: dict[str, dict[str, Any]],
    full_payload: Any,
) -> dict[str, int]:
    """Append the fetched version and update the latest payload for each day."""

    fetched_at = utc_now()
    with transaction() as conn:
        cursor = conn.execute(
            """INSERT INTO api_fetch_snapshots
               (account_id,dataset,source_start,source_end,payload_blob,row_count,fetched_at)
               VALUES(?,?,?,?,?,?,?)""",
            (
                account_id,
                dataset,
                start,
                end,
                _encode(full_payload),
                _row_count(full_payload),
                fetched_at,
            ),
        )
        for day, payload in daily_payloads.items():
            items = payload.get("items") if isinstance(payload, dict) else None
            count = len(items) if isinstance(items, dict) else 0
            conn.execute(
                """INSERT INTO api_fetch_cache_days
                   (account_id,dataset,cache_date,payload_blob,row_count,source_start,source_end,fetched_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(account_id,dataset,cache_date) DO UPDATE SET
                     payload_blob=excluded.payload_blob,row_count=excluded.row_count,
                     source_start=excluded.source_start,source_end=excluded.source_end,
                     fetched_at=excluded.fetched_at""",
                (
                    account_id,
                    dataset,
                    day,
                    _encode(payload),
                    count,
                    start,
                    end,
                    fetched_at,
                ),
            )
    return {
        "snapshot_id": int(cursor.lastrowid),
        "cached_days": len(daily_payloads),
        "cached_rows": sum(
            len(payload.get("items") or {}) for payload in daily_payloads.values()
        ),
    }


def load_daily_cache(
    account_id: int,
    dataset: str,
    days: list[str],
    *,
    force_refresh: bool = False,
    mutable_days: int = 3,
    today_value: date | None = None,
    required_skus: list[str] | set[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str], list[str]]:
    """Load reusable days and identify dates that should be fetched again.

    Stable history is reused permanently unless ``required_skus`` contains
    catalog SKUs absent from both the cached ``items`` and ``unmatched`` sets
    (for example, products added after the snapshot was saved).  The most
    recent ``mutable_days`` dates may still change because of delayed orders,
    cancellations, returns or advertising attribution, so they are refreshed
    at most once per local day.
    """

    if not days:
        return {}, [], []
    if force_refresh:
        return {}, [], list(days)
    required = {str(sku) for sku in (required_skus or ()) if str(sku)}
    current = today_value or date.today()
    mutable_from = current - timedelta(days=max(0, int(mutable_days)))
    with connect() as conn:
        placeholders = ",".join("?" for _ in days)
        rows = conn.execute(
            f"""SELECT cache_date,payload_blob,fetched_at
                  FROM api_fetch_cache_days
                 WHERE account_id=? AND dataset=?
                   AND cache_date IN ({placeholders})""",
            (account_id, dataset, *days),
        ).fetchall()
    stored = {row["cache_date"]: row for row in rows}
    payloads: dict[str, dict[str, Any]] = {}
    hits: list[str] = []
    missing: list[str] = []
    for day in days:
        row = stored.get(day)
        if row is None:
            missing.append(day)
            continue
        fetched_text = str(row["fetched_at"] or "").replace(" ", "T")
        try:
            fetched_day = datetime.fromisoformat(fetched_text).astimezone().date()
        except (TypeError, ValueError):
            fetched_day = date.min
        stable = date.fromisoformat(day) < mutable_from
        fetched_today = fetched_day >= current
        if not stable and not fetched_today:
            missing.append(day)
            continue
        try:
            payload = _decode(row["payload_blob"])
            if not isinstance(payload, dict):
                raise ValueError("cache payload is not an object")
        except Exception:
            missing.append(day)
            continue
        if required:
            cached_items = payload.get("items")
            item_keys = set(cached_items.keys()) if isinstance(cached_items, dict) else set()
            unmatched_keys = {
                str(item.get("sku") if isinstance(item, dict) else item or "")
                for item in payload.get("unmatched") or []
            }
            if not required.issubset(item_keys | unmatched_keys):
                missing.append(day)
                continue
        payloads[day] = payload
        hits.append(day)
    return payloads, hits, missing

