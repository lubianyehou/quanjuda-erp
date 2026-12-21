from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date, datetime, timedelta
from typing import Any, Callable

from .collectors import CollectorError, collect_kaspi, collect_ozon, collect_wb
from .costs import recalculate_metric
from .db import auto_enable_managed_on_sale, connect, transaction, utc_now
from .fetch_cache import load_daily_cache, save_daily_cache
from .financial import sync_wb_financial_accounts
from .rates import ensure_daily_rates_fresh


_SYNC_LOCK = threading.Lock()
DAILY_CACHE_MUTABLE_DAYS = 3


def _days(start: str, end: str) -> list[str]:
    first = date.fromisoformat(start)
    last = date.fromisoformat(end)
    if last < first:
        raise ValueError("结束日期不能早于开始日期")
    if (last - first).days > 90:
        raise ValueError("单次最多补采91天")
    return [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]


def _day_ranges(days: list[str], max_days: int = 7) -> list[tuple[str, str, list[str]]]:
    if not days:
        return []
    ordered = sorted(date.fromisoformat(day) for day in set(days))
    ranges: list[tuple[str, str, list[str]]] = []
    group: list[date] = [ordered[0]]
    for current in ordered[1:]:
        contiguous = current == group[-1] + timedelta(days=1)
        if contiguous and len(group) < max_days:
            group.append(current)
            continue
        values = [item.isoformat() for item in group]
        ranges.append((values[0], values[-1], values))
        group = [current]
    values = [item.isoformat() for item in group]
    ranges.append((values[0], values[-1], values))
    return ranges


def _record_cache_stats(
    details: dict[str, Any],
    account: dict[str, Any],
    hit_days: list[str],
    fetched_days: list[str],
) -> None:
    details.setdefault("cache", []).append(
        {
            "account_id": account["id"],
            "store_name": account["name"],
            "dataset": f"{account['platform']}_daily",
            "cache_hit_days": len(hit_days),
            "fetched_days": len(fetched_days),
            "mutable_days": DAILY_CACHE_MUTABLE_DAYS,
        }
    )


def _daily_payload(
    collected: dict[str, Any], day: str, items: dict[str, Any]
) -> dict[str, Any]:
    return {
        "identity": collected.get("identity"),
        "items": items,
        "unmatched": collected.get("unmatched") or [],
        "rate_limited_skus": collected.get("rate_limited_skus") or [],
        "sales_rate_limited": bool(collected.get("sales_rate_limited")),
        "raw_summary": collected.get("raw_summary") or {},
        "daily_summary": (collected.get("daily_summary") or {}).get(day) or {},
        "ads_state": collected.get("ads_state"),
        "ads_error": collected.get("ads_error"),
        "ads_report_uuid": collected.get("ads_report_uuid"),
    }


def _sku_rows(
    conn: sqlite3.Connection,
    account_id: int,
    day: str,
    managed_only: bool = True,
) -> list[dict[str, Any]]:
    managed_clause = "AND s.managed=1" if managed_only else ""
    rows = conn.execute(
        f"""SELECT s.*,a.name AS store_name,a.identity_expected,a.settlement_currency
           FROM skus s JOIN accounts a ON a.id=s.account_id
           WHERE a.id=? AND a.enabled=1 {managed_clause}
             AND (s.effective_from IS NULL OR s.effective_from<=?)
             AND (s.effective_to IS NULL OR s.effective_to>=?)
           ORDER BY s.id""",
        (account_id, day, day),
    ).fetchall()
    return [dict(row) for row in rows]


def _ozon_bindings(conn: sqlite3.Connection, sku_ids: list[int]) -> list[dict[str, Any]]:
    if not sku_ids:
        return []
    placeholders = ",".join("?" for _ in sku_ids)
    rows = conn.execute(
        f"""SELECT b.campaign_id,b.allocation_mode,s.platform_sku,s.external_id
            FROM ad_bindings b JOIN skus s ON s.id=b.sku_id
            WHERE b.enabled=1 AND b.sku_id IN ({placeholders})""",
        sku_ids,
    ).fetchall()
    return [dict(row) for row in rows]


def _ensure_discovered_kaspi(
    conn: sqlite3.Connection,
    account_id: int,
    discovered: dict[str, dict[str, Any]],
) -> None:
    for code, item in discovered.items():
        has_sale = (
            float(item.get("units") or 0) > 0
            or float(item.get("orders") or 0) > 0
            or float(item.get("sales") or 0) > 0
        )
        conn.execute(
            """INSERT OR IGNORE INTO skus
               (account_id,internal_sku,platform_sku,name,operator,managed,note)
               VALUES(?,?,?,?,?,?,?)""",
            (
                account_id,
                code,
                code,
                item.get("name") or code,
                None,
                1 if has_sale else 0,
                "有销售自动纳入统计，等待分配运营" if has_sale else "自动发现，等待确认是否属于本运营",
            ),
        )


def _upsert_metric(
    conn: sqlite3.Connection,
    day: str,
    sku: dict[str, Any],
    item: dict[str, Any],
) -> int:
    conn.execute(
        """INSERT INTO daily_metrics
           (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,source_status,source_note)
           VALUES(?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(date,sku_id) DO UPDATE SET
             units=excluded.units,
             orders=excluded.orders,
             sales=excluded.sales,
             sales_currency=excluded.sales_currency,
             ad_spend=CASE WHEN excluded.ad_spend IS NULL
                           THEN daily_metrics.ad_spend ELSE excluded.ad_spend END,
             ad_currency=CASE WHEN excluded.ad_spend IS NULL
                              THEN daily_metrics.ad_currency ELSE excluded.ad_currency END,
             source_status=excluded.source_status,
             source_note=excluded.source_note,
             updated_at=CURRENT_TIMESTAMP""",
        (
            day,
            sku["id"],
            item.get("units", 0),
            item.get("orders", item.get("units", 0)),
            item.get("sales", 0),
            sku["settlement_currency"],
            item.get("ad_spend"),
            sku["settlement_currency"] if item.get("ad_spend") is not None else None,
            "success",
            item.get("note"),
        ),
    )
    row = conn.execute(
        "SELECT id FROM daily_metrics WHERE date=? AND sku_id=?",
        (day, sku["id"]),
    ).fetchone()
    if item.get("external_id"):
        conn.execute(
            "UPDATE skus SET external_id=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (item["external_id"], sku["id"]),
        )
    auto_enable_managed_on_sale(
        conn,
        sku["id"],
        units=item.get("units", 0),
        orders=item.get("orders", item.get("units", 0)),
        sales=item.get("sales", 0),
    )
    recalculate_metric(conn, row["id"])
    return row["id"]


def _create_run(start: str, end: str, platform: str) -> int:
    with transaction() as conn:
        cursor = conn.execute(
            """INSERT INTO sync_runs(started_at,start_date,end_date,platform,status)
               VALUES(?,?,?,?,?)""",
            (utc_now(), start, end, platform, "running"),
        )
        return int(cursor.lastrowid)


def _finish_run(
    run_id: int,
    status: str,
    scanned: int,
    success: int,
    failed: int,
    details: dict[str, Any],
) -> None:
    with transaction() as conn:
        conn.execute(
            """UPDATE sync_runs SET finished_at=?,status=?,scanned=?,success=?,failed=?,details_json=?
               WHERE id=?""",
            (
                utc_now(),
                status,
                scanned,
                success,
                failed,
                json.dumps(details, ensure_ascii=False),
                run_id,
            ),
        )


def _collect_platform_day(
    conn: sqlite3.Connection,
    account: dict[str, Any],
    day: str,
    skus: list[dict[str, Any]],
) -> dict[str, Any]:
    platform = account["platform"]
    platform_skus = [row["platform_sku"] for row in skus]
    if platform == "wb":
        return collect_wb(day, day, platform_skus, account)
    if platform == "ozon":
        bindings = _ozon_bindings(conn, [row["id"] for row in skus])
        return collect_ozon(day, day, platform_skus, bindings, account)
    if platform == "kaspi":
        result = collect_kaspi(day, day, account)
        for sku in skus:
            result["items"].setdefault(
                sku["platform_sku"],
                {
                    "units": 0,
                    "orders": 0,
                    "sales": 0,
                    "ad_spend": None,
                    "note": "Kaspi订单查询成功，目标日无交给物流记录",
                },
            )
        return result
    raise ValueError(f"不支持的平台：{platform}")


def _sync_kaspi_range(
    accounts: list[dict[str, Any]],
    start: str,
    end: str,
    days: list[str],
    details: dict[str, Any],
    force_refresh: bool = False,
) -> tuple[int, int, int]:
    scanned = success = failed = 0
    for account in accounts:
        try:
            dataset = "kaspi_daily"
            day_payloads, hit_days, missing_days = load_daily_cache(
                account["id"],
                dataset,
                days,
                force_refresh=force_refresh,
                mutable_days=DAILY_CACHE_MUTABLE_DAYS,
            )
            fetched_days: list[str] = []
            for range_start, range_end, range_days in _day_ranges(missing_days, max_days=14):
                collected = collect_kaspi(range_start, range_end, account)
                expected_identity = account.get("identity_expected")
                if expected_identity and collected.get("identity") != expected_identity:
                    raise CollectorError(
                        f"店铺身份不一致：预期 {expected_identity}，实际 {collected.get('identity')}"
                    )
                daily_items = collected.get("daily_items") or {}
                payloads = {
                    day: _daily_payload(collected, day, daily_items.get(day, {}))
                    for day in range_days
                }
                save_daily_cache(
                    account["id"], dataset, range_start, range_end, payloads, collected
                )
                day_payloads.update(payloads)
                fetched_days.extend(range_days)
            _record_cache_stats(details, account, hit_days, fetched_days)

            discovered: dict[str, dict[str, Any]] = {}
            for payload in day_payloads.values():
                discovered.update(payload.get("items") or {})
            with transaction() as conn:
                _ensure_discovered_kaspi(conn, account["id"], discovered)

            for day in days:
                payload = day_payloads.get(day) or {"items": {}}
                item_map = payload.get("items") or {}
                with transaction() as conn:
                    all_skus = _sku_rows(conn, account["id"], day, managed_only=False)
                sku_by_code = {sku["platform_sku"]: sku for sku in all_skus}
                targets = {sku["platform_sku"]: sku for sku in all_skus}
                for code in item_map:
                    sku = sku_by_code.get(code)
                    if sku is not None:
                        targets[code] = sku

                for code, sku in targets.items():
                    item_map.setdefault(
                        code,
                        {
                            "units": 0,
                            "orders": 0,
                            "sales": 0,
                            "ad_spend": None,
                            "note": "Kaspi订单查询成功，目标日无交给物流记录",
                        },
                    )

                day_success = 0
                day_failed = 0
                scanned += len(targets)
                with transaction() as conn:
                    for code, sku in targets.items():
                        item = item_map.get(code)
                        if item is None:
                            day_failed += 1
                            details["errors"].append(
                                {
                                    "date": day,
                                    "account_id": account["id"],
                                    "store_name": account["name"],
                                    "platform_sku": code,
                                    "error": "商品未匹配，保留原数据",
                                }
                            )
                            continue
                        _upsert_metric(conn, day, sku, item)
                        day_success += 1
                success += day_success
                failed += day_failed
                summary = dict(payload.get("daily_summary") or {})
                summary.update(
                    {
                        "basis": (payload.get("raw_summary") or {}).get("basis"),
                        "timezone": (payload.get("raw_summary") or {}).get("timezone"),
                        "source": "cache" if day in hit_days else "api",
                    }
                )
                details["dates"].append(
                    {
                        "date": day,
                        "account_id": account["id"],
                        "store_name": account["name"],
                        "status": "success" if day_failed == 0 else "partial",
                        "success": day_success,
                        "failed": day_failed,
                        "raw_summary": summary,
                        "ads_state": None,
                        "ads_error": None,
                    }
                )
        except Exception as exc:
            account_scanned = 0
            for day in days:
                with transaction() as conn:
                    all_skus = _sku_rows(conn, account["id"], day, managed_only=False)
                count = len(all_skus)
                account_scanned += count
                details["dates"].append(
                    {
                        "date": day,
                        "account_id": account["id"],
                        "store_name": account["name"],
                        "status": "failed",
                        "error": str(exc),
                    }
                )
            failure_count = max(1, account_scanned)
            scanned += failure_count
            failed += failure_count
            details["errors"].append(
                {
                    "account_id": account["id"],
                    "store_name": account["name"],
                    "start": start,
                    "end": end,
                    "error": str(exc),
                }
            )
    return scanned, success, failed


def _sync_wb_range(
    accounts: list[dict[str, Any]],
    start: str,
    end: str,
    days: list[str],
    details: dict[str, Any],
    force_refresh: bool = False,
) -> tuple[int, int, int]:
    """Collect the full WB catalog once and persist one metric per SKU/day."""

    scanned = success = failed = 0
    for account in accounts:
        try:
            with transaction() as conn:
                catalog_skus = _sku_rows(conn, account["id"], end, managed_only=False)
            # Prioritize managed SKUs first so strict 20-SKU/30-min rate-limited WB stores
            # always fetch all active managed SKUs inside Batch 1 before unmanaged items.
            catalog_skus.sort(key=lambda sku: (0 if sku.get("managed") else 1, int(sku["id"])))
            platform_skus = [sku["platform_sku"] for sku in catalog_skus]
            if not platform_skus:
                for day in days:
                    details["dates"].append(
                        {
                            "date": day,
                            "account_id": account["id"],
                            "store_name": account["name"],
                            "status": "no_catalog_skus",
                        }
                    )
                continue
            dataset = "wb_daily"
            day_payloads, hit_days, missing_days = load_daily_cache(
                account["id"],
                dataset,
                days,
                force_refresh=force_refresh,
                mutable_days=DAILY_CACHE_MUTABLE_DAYS,
                required_skus=platform_skus,
            )
            fetched_days: list[str] = []
            expected_identity = account.get("identity_expected")
            for range_start, range_end, range_days in _day_ranges(missing_days, max_days=7):
                part = collect_wb(range_start, range_end, platform_skus, account)
                if expected_identity and part.get("identity") != expected_identity:
                    raise CollectorError(
                        f"店铺身份不一致：预期 {expected_identity}，实际 {part.get('identity')}"
                    )
                part_daily = part.get("daily_items") or {}
                if len(range_days) == 1 and not part_daily:
                    part_daily = {range_days[0]: part.get("items") or {}}
                payloads = {
                    day: _daily_payload(part, day, part_daily.get(day, {}))
                    for day in range_days
                }
                save_daily_cache(
                    account["id"], dataset, range_start, range_end, payloads, part
                )
                day_payloads.update(payloads)
                fetched_days.extend(range_days)
                if part.get("sales_rate_limited"):
                    break
            _record_cache_stats(details, account, hit_days, fetched_days)

            for day in days:
                with transaction() as conn:
                    all_skus = _sku_rows(conn, account["id"], day, managed_only=False)
                payload = day_payloads.get(day) or {"items": {}}
                item_map = payload.get("items") or {}
                unmatched = {
                    str(item.get("sku") if isinstance(item, dict) else item or "")
                    for item in payload.get("unmatched") or []
                }
                rate_limited = {
                    str(code or "")
                    for code in (
                        payload.get("rate_limited_skus")
                        or (payload.get("raw_summary") or {}).get("rateLimitedSkus")
                        or []
                    )
                    if str(code or "")
                }
                day_success = 0
                day_failed = 0
                scanned += len(all_skus)
                with transaction() as conn:
                    for sku in all_skus:
                        code = sku["platform_sku"]
                        item = item_map.get(code)
                        if item is None:
                            if code in rate_limited and not sku.get("managed"):
                                # Unmanaged SKU deferred by WB strict 30-min rate limit: keep prior data cleanly.
                                day_success += 1
                                continue
                            day_failed += 1
                            details["errors"].append(
                                {
                                    "date": day,
                                    "account_id": account["id"],
                                    "store_name": account["name"],
                                    "platform_sku": code,
                                    "error": "商品未匹配，保留原数据"
                                    if code in unmatched
                                    else (
                                        "WB分析接口30分钟限频，保留原数据"
                                        if code in rate_limited
                                        else "WB未返回该商品的日数据，保留原数据"
                                    ),
                                }
                            )
                            continue
                        _upsert_metric(conn, day, sku, item)
                        day_success += 1
                success += day_success
                failed += day_failed
                details["dates"].append(
                    {
                        "date": day,
                        "account_id": account["id"],
                        "store_name": account["name"],
                        "status": "success" if day_failed == 0 else "partial",
                        "success": day_success,
                        "failed": day_failed,
                        "raw_summary": {
                            **(payload.get("raw_summary") or {}),
                            "catalog_skus": len(all_skus),
                            "source": "cache" if day in hit_days else "api",
                        },
                        "ads_state": payload.get("ads_state"),
                        "ads_error": payload.get("ads_error"),
                    }
                )
        except Exception as exc:
            account_scanned = 0
            for day in days:
                with transaction() as conn:
                    all_skus = _sku_rows(conn, account["id"], day, managed_only=False)
                account_scanned += len(all_skus)
                details["dates"].append(
                    {
                        "date": day,
                        "account_id": account["id"],
                        "store_name": account["name"],
                        "status": "failed",
                        "error": str(exc),
                    }
                )
            failure_count = max(1, account_scanned)
            scanned += failure_count
            failed += failure_count
            details["errors"].append(
                {
                    "account_id": account["id"],
                    "store_name": account["name"],
                    "start": start,
                    "end": end,
                    "error": str(exc),
                }
            )
    return scanned, success, failed


def sync_platform(
    start: str,
    end: str,
    platform: str,
    include_financial: bool = False,
    force_refresh: bool = False,
) -> int:
    run_id = _create_run(start, end, platform)
    scanned = success = failed = 0
    had_partial = False
    details: dict[str, Any] = {"dates": [], "errors": []}
    try:
        days = _days(start, end)
        with connect() as conn:
            accounts = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM accounts WHERE platform=? AND enabled=1 ORDER BY id",
                    (platform,),
                ).fetchall()
            ]
        if platform == "wb":
            scanned, success, failed = _sync_wb_range(
                accounts, start, end, days, details, force_refresh=force_refresh
            )
            financial_failed = False
            if include_financial:
                financial = sync_wb_financial_accounts(accounts, start, end)
                details["financial"] = financial
                financial_failed = any(
                    item.get("status") != "success"
                    for item in financial.get("accounts", [])
                )
            status = (
                "success"
                if failed == 0 and not financial_failed
                else ("partial" if success else "failed")
            )
            _finish_run(run_id, status, scanned, success, failed, details)
            return run_id
        if platform == "kaspi":
            scanned, success, failed = _sync_kaspi_range(
                accounts, start, end, days, details, force_refresh=force_refresh
            )
            status = "success" if failed == 0 else ("partial" if success else "failed")
            _finish_run(run_id, status, scanned, success, failed, details)
            return run_id
        for day in days:
            for account in accounts:
                with transaction() as conn:
                    skus = _sku_rows(conn, account["id"], day, managed_only=False)
                scanned += len(skus)
                if not skus:
                    details["dates"].append(
                        {
                            "date": day,
                            "account_id": account["id"],
                            "store_name": account["name"],
                            "status": "no_catalog_skus",
                        }
                    )
                    continue
                try:
                    dataset = f"{platform}_daily"
                    cached, hit_days, missing_days = load_daily_cache(
                        account["id"],
                        dataset,
                        [day],
                        force_refresh=force_refresh,
                        mutable_days=DAILY_CACHE_MUTABLE_DAYS,
                        required_skus=[sku["platform_sku"] for sku in skus],
                    )
                    if day in cached:
                        collected = cached[day]
                    else:
                        with transaction() as conn:
                            collected = _collect_platform_day(conn, account, day, skus)
                        expected_identity = account.get("identity_expected")
                        if expected_identity and collected.get("identity") != expected_identity:
                            raise CollectorError(
                                f"店铺身份不一致：预期 {expected_identity}，实际 {collected.get('identity')}"
                            )
                        payload = _daily_payload(collected, day, collected.get("items") or {})
                        save_daily_cache(
                            account["id"], dataset, day, day, {day: payload}, collected
                        )
                        collected = payload
                    _record_cache_stats(details, account, hit_days, missing_days)
                    if platform == "kaspi":
                        with transaction() as conn:
                            _ensure_discovered_kaspi(conn, account["id"], collected.get("items", {}))
                    item_map = collected.get("items", {})
                    if collected.get("ads_error"):
                        had_partial = True
                    day_success = 0
                    day_failed = 0
                    with transaction() as conn:
                        for sku in skus:
                            item = item_map.get(sku["platform_sku"])
                            if item is None:
                                day_failed += 1
                                details["errors"].append(
                                    {
                                        "date": day,
                                        "account_id": account["id"],
                                        "store_name": account["name"],
                                        "platform_sku": sku["platform_sku"],
                                        "error": "商品未匹配，保留原数据",
                                    }
                                )
                                continue
                            _upsert_metric(conn, day, sku, item)
                            day_success += 1
                    success += day_success
                    failed += day_failed
                    details["dates"].append(
                        {
                            "date": day,
                            "account_id": account["id"],
                            "store_name": account["name"],
                            "status": "success" if day_failed == 0 else "partial",
                            "success": day_success,
                            "failed": day_failed,
                            "raw_summary": collected.get("raw_summary"),
                            "source": "cache" if day in hit_days else "api",
                            "ads_state": collected.get("ads_state"),
                            "ads_error": collected.get("ads_error"),
                        }
                    )
                except Exception as exc:
                    failed += len(skus)
                    details["dates"].append(
                        {
                            "date": day,
                            "account_id": account["id"],
                            "store_name": account["name"],
                            "status": "failed",
                            "error": str(exc),
                        }
                    )
                    details["errors"].append(
                        {
                            "date": day,
                            "account_id": account["id"],
                            "store_name": account["name"],
                            "error": str(exc),
                        }
                    )
        status = "success" if failed == 0 and not had_partial else ("partial" if success else "failed")
        _finish_run(run_id, status, scanned, success, failed, details)
    except Exception as exc:
        details["errors"].append({"error": str(exc)})
        _finish_run(run_id, "failed", scanned, success, max(failed, scanned - success), details)
    return run_id


def sync_many(
    start: str,
    end: str,
    platforms: list[str],
    on_complete: Callable[[list[int]], None] | None = None,
    force_refresh: bool = False,
) -> list[int]:
    if not _SYNC_LOCK.acquire(blocking=False):
        raise RuntimeError("已有同步任务正在运行")
    run_ids: list[int] = []
    try:
        ensure_daily_rates_fresh()
        for platform in platforms:
            run_ids.append(
                sync_platform(
                    start,
                    end,
                    platform,
                    include_financial=False,
                    force_refresh=force_refresh,
                )
            )
    finally:
        _SYNC_LOCK.release()
        if on_complete:
            on_complete(run_ids)
    return run_ids


def start_background_sync(
    start: str, end: str, platforms: list[str], force_refresh: bool = False
) -> threading.Thread:
    _days(start, end)
    allowed = {"ozon", "wb", "kaspi"}
    clean = [item for item in platforms if item in allowed]
    if not clean:
        raise ValueError("至少选择一个平台")
    thread = threading.Thread(
        target=sync_many,
        args=(start, end, clean),
        kwargs={"force_refresh": force_refresh},
        name=f"erp-sync-{start}-{end}",
        daemon=True,
    )
    thread.start()
    return thread
