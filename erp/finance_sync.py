from __future__ import annotations

import json
import math
import threading
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from .collectors import _ozon_seller_request, _ozon_validate
from .costs import cost_category_aliases, overwrite_cost_item, recalculate_range
from .db import auto_enable_managed_on_sale, connect, transaction, utc_now
from .financial import (
    calculate_financial_internal_cost,
    fetch_wb_financial_cached,
    import_wb_financial_rows,
    rebuild_wb_financial_metrics,
)
from .fetch_cache import load_daily_cache, save_daily_cache


_FINANCE_LOCK = threading.Lock()
_CALIBRATABLE = {
    "commission",
    "order_fee",
    "returns",
    "pickup_return_service",
    "last_mile",
    "storage",
    "acceptance",
    "penalty",
    "other_platform_service",
}
_LABELS = {
    "commission": "平台佣金",
    "order_fee": "支付服务费",
    "returns": "退货预留",
    "pickup_return_service": "取件/退货服务补偿",
    "last_mile": "尾程",
    "storage": "仓储费预留",
    "acceptance": "入库验收费预留",
    "penalty": "罚款预留",
    "other_platform_service": "其他平台服务费",
}

# Ozon /v1/finance/accrual/types identifiers for forward delivery services.
# ReturnFlowLogistic, return acceptance, cancellation and other reverse-flow
# services are intentionally excluded from the SKU last-mile average.
_OZON_FORWARD_LOGISTICS_TYPE_IDS = {17, 28, 29, 32, 98}
_OZON_FORWARD_LOGISTICS_TYPE_NAMES = {
    "drop-off agent",
    "dropoff agent",
    "lastmile",
    "lastmilecourier",
    "logistic",
    "deliverytohandoverplacebyozon",
}


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _create_run(start: str, end: str) -> int:
    with transaction() as conn:
        cursor = conn.execute(
            """INSERT INTO sync_runs(started_at,start_date,end_date,platform,status)
               VALUES(?,?,?,?,?)""",
            (utc_now(), start, end, "finance", "running"),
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


def _current_cost(conn: Any, sku_id: int, account_id: int, category: str) -> Any:
    aliases = cost_category_aliases(category)
    placeholders = ",".join("?" for _ in aliases)
    row = conn.execute(
        f"""SELECT *, 'sku' AS source_scope FROM cost_items
              WHERE sku_id=? AND enabled=1 AND category IN ({placeholders})
              ORDER BY id DESC LIMIT 1""",
        (sku_id, *aliases),
    ).fetchone()
    if row:
        return row
    return conn.execute(
        f"""SELECT *, 'account' AS source_scope FROM account_cost_items
              WHERE account_id=? AND enabled=1 AND category IN ({placeholders})
              ORDER BY id DESC LIMIT 1""",
        (account_id, *aliases),
    ).fetchone()


def _write_calibration(
    conn: Any,
    *,
    run_id: int,
    account_id: int,
    sku_id: int,
    platform: str,
    category: str,
    amount: float,
    method: str,
    currency: str,
    start: str,
    end: str,
    sample_sales: float,
    sample_units: float,
    note: str,
) -> bool:
    if category not in _CALIBRATABLE or not math.isfinite(amount):
        return False
    if amount < 0:
        return False
    if method == "percentage_of_sale" and amount > 100:
        return False
    old = _current_cost(conn, sku_id, account_id, category)
    old_amount = None if not old else float(old["amount"])
    item = {
        "category": category,
        "label": _LABELS[category],
        "amount": round(amount, 6),
        "currency": currency,
        "allocation_method": method,
        "basis_quantity": None,
        "exchange_rate_override": None,
        "enabled": 1,
        "effective_from": start,
        "effective_to": None,
        "note": note,
    }
    overwrite_cost_item(
        conn,
        table="cost_items",
        owner_column="sku_id",
        owner_id=sku_id,
        item=item,
    )
    conn.execute(
        """INSERT INTO cost_calibration_log
           (run_id,account_id,sku_id,platform,category,old_amount,new_amount,
            allocation_method,sample_sales,sample_units,source_start,source_end,note)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            run_id,
            account_id,
            sku_id,
            platform,
            category,
            old_amount,
            item["amount"],
            method,
            sample_sales,
            sample_units,
            start,
            end,
            note,
        ),
    )
    return old_amount is None or abs(old_amount - item["amount"]) > 0.000001


def _write_account_calibration(
    conn: Any,
    *,
    run_id: int,
    account_id: int,
    platform: str,
    category: str,
    amount: float,
    method: str,
    currency: str,
    start: str,
    end: str,
    sample_sales: float,
    sample_units: float,
    note: str,
) -> bool:
    """Update a store default from store-wide finance samples and keep an audit log."""
    if category not in _CALIBRATABLE or not math.isfinite(amount):
        return False
    if amount < 0 or (method == "percentage_of_sale" and amount > 100):
        return False
    aliases = cost_category_aliases(category)
    placeholders = ",".join("?" for _ in aliases)
    old = conn.execute(
        f"""SELECT * FROM account_cost_items
              WHERE account_id=? AND enabled=1 AND category IN ({placeholders})
              ORDER BY id DESC LIMIT 1""",
        (account_id, *aliases),
    ).fetchone()
    old_amount = None if not old else float(old["amount"])
    item = {
        "category": category,
        "label": _LABELS[category],
        "amount": round(amount, 6),
        "currency": currency,
        "allocation_method": method,
        "basis_quantity": None,
        "exchange_rate_override": None,
        "enabled": 1,
        "effective_from": start,
        "effective_to": None,
        "note": note,
    }
    overwrite_cost_item(
        conn,
        table="account_cost_items",
        owner_column="account_id",
        owner_id=account_id,
        item=item,
    )
    conn.execute(
        """INSERT INTO cost_calibration_log
           (run_id,account_id,sku_id,platform,category,old_amount,new_amount,
            allocation_method,sample_sales,sample_units,source_start,source_end,note)
           VALUES(?,?,NULL,?,?,?,?,?,?,?,?,?,?)""",
        (
            run_id,
            account_id,
            platform,
            category,
            old_amount,
            item["amount"],
            method,
            sample_sales,
            sample_units,
            start,
            end,
            note,
        ),
    )
    return old_amount is None or abs(old_amount - item["amount"]) > 0.000001


def _sku_map(conn: Any, account_id: int) -> tuple[dict[str, Any], dict[int, Any]]:
    rows = conn.execute(
        """SELECT id,account_id,platform_sku,internal_sku,external_id,name
             FROM skus WHERE account_id=? ORDER BY id""",
        (account_id,),
    ).fetchall()
    by_code: dict[str, Any] = {}
    collisions: set[str] = set()
    for row in rows:
        for raw in (row["platform_sku"], row["internal_sku"]):
            key = str(raw or "").strip().casefold()
            if not key:
                continue
            if key in by_code and int(by_code[key]["id"]) != int(row["id"]):
                collisions.add(key)
            else:
                by_code[key] = row
    for key in collisions:
        by_code.pop(key, None)
    return by_code, {int(row["id"]): row for row in rows}


def _sku_external_map(conn: Any, account_id: int) -> dict[str, Any]:
    rows = conn.execute(
        """SELECT id,account_id,platform_sku,internal_sku,external_id,name,managed
             FROM skus WHERE account_id=? ORDER BY id""",
        (account_id,),
    ).fetchall()
    by_external: dict[str, Any] = {}
    collisions: set[str] = set()
    for row in rows:
        key = str(row["external_id"] or "").strip().casefold()
        if not key:
            continue
        if key in by_external and int(by_external[key]["id"]) != int(row["id"]):
            collisions.add(key)
        else:
            by_external[key] = row
    for key in collisions:
        by_external.pop(key, None)
    return by_external


def calibrate_wb_costs(
    account: dict[str, Any],
    rows: list[dict[str, Any]],
    start: str,
    end: str,
    run_id: int,
) -> dict[str, Any]:
    account_id = int(account["id"])
    metrics: dict[int, dict[str, float]] = defaultdict(
        lambda: {
            "sales": 0.0,
            "sale_units": 0.0,
            "returns": 0.0,
            "return_units": 0.0,
            "commission": 0.0,
            "order_fee": 0.0,
            "delivery_units": 0.0,
            "delivery_cost": 0.0,
            "cancel_delivery_cost": 0.0,
            "storage": 0.0,
            "acceptance": 0.0,
            "penalty": 0.0,
            "other": 0.0,
        }
    )
    unmatched: set[str] = set()
    store_sample = {
        "sales": 0.0,
        "sale_units": 0.0,
        "returns": 0.0,
        "commission": 0.0,
        "order_fee": 0.0,
        "delivery_units": 0.0,
        "delivery_cost": 0.0,
        "cancel_delivery_cost": 0.0,
    }
    with connect() as conn:
        by_code, by_id = _sku_map(conn, account_id)
    for row in rows:
        operation = str(row.get("sellerOperName") or "").strip()
        doc_type = str(row.get("docTypeName") or "").strip()
        quantity = _number(row.get("quantity"))
        base = _number(row.get("retailPriceWithDisc")) * quantity
        is_sale = (
            operation in {"Продажа", "销售"}
            and doc_type in {"Продажа", "销售"}
            and quantity > 0
            and base > 0
        )
        is_return = (
            operation in {"Возврат", "退货"}
            and doc_type in {"Возврат", "退货"}
            and quantity > 0
        )
        is_delivery = operation in {"Доставка", "配送"}
        bonus = str(row.get("bonusTypeName") or "")
        bonus_lower = bonus.lower()
        is_fwd_delivery = (
            is_delivery
            and _number(row.get("deliveryAmount")) > 0
            and ("к клиенту при продаже" in bonus_lower or "销售时给客户" in bonus)
        )
        is_cancel_delivery = (
            is_delivery
            and not is_fwd_delivery
            and _number(row.get("deliveryService")) > 0
            and (
                "при отмене" in bonus_lower
                or "от клиента" in bonus_lower
                or "取消时给客户" in bonus
                or "从客户" in bonus
            )
        )
        commission_percent = max(0.0, min(100.0, _number(row.get("commissionPercent"))))
        if is_sale:
            store_sample["sales"] += base
            store_sample["sale_units"] += quantity
            store_sample["commission"] += base * commission_percent / 100
            store_sample["order_fee"] += max(0.0, _number(row.get("acquiringFee")))
        elif is_return:
            store_sample["returns"] += base
        if is_fwd_delivery:
            store_sample["delivery_units"] += _number(row.get("deliveryAmount"))
            store_sample["delivery_cost"] += max(0.0, _number(row.get("deliveryService")))
        elif is_cancel_delivery:
            store_sample["cancel_delivery_cost"] += max(0.0, _number(row.get("deliveryService")))
        code = str(row.get("vendorCode") or "").strip()
        if not code:
            continue
        sku = by_code.get(code.casefold())
        if not sku:
            unmatched.add(code)
            continue
        item = metrics[int(sku["id"])]
        if is_sale:
            acquiring = max(0.0, _number(row.get("acquiringFee")))
            item["sales"] += base
            item["sale_units"] += quantity
            item["order_fee"] += acquiring
            item["commission"] += base * commission_percent / 100
        elif is_return:
            item["returns"] += base
            item["return_units"] += quantity
        if is_fwd_delivery:
            item["delivery_units"] += _number(row.get("deliveryAmount"))
            item["delivery_cost"] += max(0.0, _number(row.get("deliveryService")))
        elif is_cancel_delivery:
            item["cancel_delivery_cost"] += max(0.0, _number(row.get("deliveryService")))
        item["storage"] += max(0.0, _number(row.get("paidStorage")))
        item["acceptance"] += max(0.0, _number(row.get("paidAcceptance")))
        item["penalty"] += max(0.0, _number(row.get("penalty")))
        item["other"] += max(
            0.0,
            _number(row.get("deduction")) - _number(row.get("additionalPayment")),
        )

    changed = written = skipped = 0
    store_defaults: dict[str, float] = {}
    note_prefix = f"来源：WB Finance API {start}~{end}；自动财务校准"
    with transaction() as conn:
        if store_sample["sales"] > 0:
            store_default_specs: dict[str, tuple[float, str, str]] = {
                "commission": (
                    store_sample["commission"] / store_sample["sales"] * 100,
                    "percentage_of_sale",
                    "店铺销售行commissionPercent按成交额加权",
                ),
                "order_fee": (
                    store_sample["order_fee"] / store_sample["sales"] * 100,
                    "percentage_of_sale",
                    "店铺销售行acquiringFee÷成交金额",
                ),
            }
            if store_sample["sale_units"] >= 5:
                store_default_specs["returns"] = (
                    store_sample["returns"] / store_sample["sales"] * 100,
                    "percentage_of_sale",
                    "店铺退货商品金额÷成交金额",
                )
            if store_sample["cancel_delivery_cost"] > 0:
                store_default_specs["pickup_return_service"] = (
                    store_sample["cancel_delivery_cost"] / store_sample["sales"] * 100,
                    "percentage_of_sale",
                    "店铺取消/逆向配送费÷成交金额",
                )
            if store_sample["delivery_units"] > 0:
                store_default_specs["last_mile"] = (
                    store_sample["delivery_cost"] / store_sample["delivery_units"],
                    "per_unit",
                    "店铺正常正向配送费÷配送次数",
                )
            for category, (amount, method, method_note) in store_default_specs.items():
                store_defaults[category] = amount
                did_change = _write_account_calibration(
                    conn,
                    run_id=run_id,
                    account_id=account_id,
                    platform="wb",
                    category=category,
                    amount=amount,
                    method=method,
                    currency=str(account.get("settlement_currency") or "RUB"),
                    start=start,
                    end=end,
                    sample_sales=store_sample["sales"],
                    sample_units=store_sample["sale_units"],
                    note=f"{note_prefix}；{method_note}",
                )
                written += 1
                changed += int(did_change)
        for sku_id, item in metrics.items():
            if item["sales"] <= 0 or item["sale_units"] <= 0:
                skipped += 1
                continue
            values: dict[str, tuple[float, str, str]] = {
                "commission": (
                    item["commission"] / item["sales"] * 100,
                    "percentage_of_sale",
                    "销售行commissionPercent按成交金额加权",
                ),
                "order_fee": (
                    item["order_fee"] / item["sales"] * 100,
                    "percentage_of_sale",
                    "acquiringFee÷成交金额",
                ),
            }
            if item["sale_units"] >= 5:
                values["returns"] = (
                    item["returns"] / item["sales"] * 100,
                    "percentage_of_sale",
                    "至少5件成交样本；退货商品金额÷成交金额",
                )
            if item["cancel_delivery_cost"] > 0:
                values["pickup_return_service"] = (
                    item["cancel_delivery_cost"] / item["sales"] * 100,
                    "percentage_of_sale",
                    "取消/逆向配送费÷成交金额",
                )
            for category, key, method_note in (
                ("storage", "storage", "paidStorage÷成交金额"),
                ("acceptance", "acceptance", "paidAcceptance÷成交金额"),
                ("penalty", "penalty", "penalty÷成交金额"),
                ("other_platform_service", "other", "净扣款÷成交金额"),
            ):
                if item[key] > 0:
                    values[category] = (
                        item[key] / item["sales"] * 100,
                        "percentage_of_sale",
                        method_note,
                    )
            if item["delivery_units"] > 0:
                values["last_mile"] = (
                    item["delivery_cost"] / item["delivery_units"],
                    "per_unit",
                    "正常正向配送费÷配送次数",
                )
            for category, (amount, method, method_note) in values.items():
                did_change = _write_calibration(
                    conn,
                    run_id=run_id,
                    account_id=account_id,
                    sku_id=sku_id,
                    platform="wb",
                    category=category,
                    amount=amount,
                    method=method,
                    currency=str(account.get("settlement_currency") or "RUB"),
                    start=start,
                    end=end,
                    sample_sales=item["sales"],
                    sample_units=item["sale_units"],
                    note=f"{note_prefix}；{method_note}",
                )
                written += 1
                changed += int(did_change)
    return {
        "sku_samples": len(metrics),
        "written": written,
        "changed": changed,
        "store_defaults": {key: round(value, 6) for key, value in store_defaults.items()},
        "skipped_no_sales": skipped,
        "unmatched": sorted(unmatched, key=str.casefold),
    }


def _days(start: str, end: str) -> list[date]:
    first = date.fromisoformat(start)
    last = date.fromisoformat(end)
    if last < first:
        raise ValueError("财务报告结束日期不能早于开始日期")
    if (last - first).days > 92:
        raise ValueError("单次财务报告最多回溯93天")
    return [first + timedelta(days=offset) for offset in range((last - first).days + 1)]


def fetch_ozon_financial(
    account: dict[str, Any],
    start: str,
    end: str,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    identity = _ozon_validate(account)
    expected = str(account.get("identity_expected") or "")
    if expected and identity != expected:
        raise RuntimeError(f"店铺身份不一致：预期 {expected}，实际 {identity}")
    requested_days = [current.isoformat() for current in _days(start, end)]
    realization_cache, realization_hits, realization_missing = load_daily_cache(
        int(account["id"]),
        "ozon_financial_realization",
        requested_days,
        force_refresh=force_refresh,
        mutable_days=7,
    )
    for day in realization_missing:
        current = date.fromisoformat(day)
        try:
            data = _ozon_seller_request(
                "/v1/finance/realization/by-day",
                {"day": current.day, "month": current.month, "year": current.year},
                account,
            )
            payload = {
                "items": {},
                "rows": data.get("rows") or [],
                "missing_report": False,
                "identity": identity,
            }
            save_daily_cache(
                int(account["id"]),
                "ozon_financial_realization",
                day,
                day,
                {day: payload},
                data,
            )
            realization_cache[day] = payload
        except Exception as exc:
            error_text = str(exc)
            # Ozon returns HTTP 404 when no daily realization report exists.
            # Depending on the PowerShell HTTP stack, the response body may be
            # lost and only the generic status text remains.
            if (
                "Report for the requested date not found" in error_text
                or "404" in error_text
                or "Not Found" in error_text
            ):
                payload = {
                    "items": {},
                    "rows": [],
                    "missing_report": True,
                    "identity": identity,
                }
                save_daily_cache(
                    int(account["id"]),
                    "ozon_financial_realization",
                    day,
                    day,
                    {day: payload},
                    {"rows": [], "missing_report": True, "message": error_text},
                )
                realization_cache[day] = payload
                continue
            raise
    realization = [
        {"date": day, "rows": (realization_cache.get(day) or {}).get("rows") or []}
        for day in requested_days
        if not (realization_cache.get(day) or {}).get("missing_report")
    ]
    no_report_days = [
        day
        for day in requested_days
        if (realization_cache.get(day) or {}).get("missing_report")
    ]

    accrual_cache, accrual_hits, accrual_missing = load_daily_cache(
        int(account["id"]),
        "ozon_financial_accrual",
        requested_days,
        force_refresh=force_refresh,
        mutable_days=7,
    )
    accrual_types: list[dict[str, Any]] = []
    accrual_errors: list[dict[str, str]] = []
    try:
        type_data = _ozon_seller_request("/v1/finance/accrual/types", {}, account)
        accrual_types = list(type_data.get("accrual_types") or [])
        if not accrual_types:
            raise RuntimeError("Ozon未返回财务计提类型字典")
    except Exception as exc:
        accrual_errors.append({"scope": "types", "error": str(exc)})

    if accrual_types:
        for day in accrual_missing:
            last_id = ""
            seen_last_ids: set[str] = set()
            raw_pages: list[dict[str, Any]] = []
            accruals: list[dict[str, Any]] = []
            try:
                while True:
                    data = _ozon_seller_request(
                        "/v1/finance/accrual/by-day",
                        {"date": day, "last_id": last_id},
                        account,
                    )
                    raw_pages.append(data)
                    accruals.extend(data.get("accruals") or [])
                    new_last_id = str(data.get("last_id") or "")
                    if not new_last_id:
                        break
                    if new_last_id == last_id or new_last_id in seen_last_ids:
                        raise RuntimeError(f"Ozon财务计提分页游标重复：{new_last_id}")
                    seen_last_ids.add(new_last_id)
                    last_id = new_last_id
                day_payload = {
                    "items": accruals,
                    "accruals": accruals,
                    "identity": identity,
                }
                save_daily_cache(
                    int(account["id"]),
                    "ozon_financial_accrual",
                    day,
                    day,
                    {day: day_payload},
                    {"pages": raw_pages},
                )
                accrual_cache[day] = day_payload
            except Exception as exc:
                accrual_errors.append({"scope": day, "error": str(exc)})

    accrual_complete = bool(accrual_types) and not accrual_errors and all(
        day in accrual_cache for day in requested_days
    )
    accruals_by_day = [
        {
            "date": day,
            "accruals": list(
                (accrual_cache.get(day) or {}).get("accruals")
                or (accrual_cache.get(day) or {}).get("items")
                or []
            ),
        }
        for day in requested_days
        if day in accrual_cache
    ]

    cash_dataset = f"ozon_financial_cashflow:{start}:{end}"
    cash_cache, cash_hits, cash_missing = load_daily_cache(
        int(account["id"]),
        cash_dataset,
        [end],
        force_refresh=force_refresh,
        mutable_days=7,
    )
    if end in cash_cache:
        cash_payload = cash_cache[end]
        flows = list(cash_payload.get("cash_flows") or [])
        details = list(cash_payload.get("cash_flow_details") or [])
    else:
        body = {
            "date": {
                "from": start + "T00:00:00.000Z",
                "to": end + "T23:59:59.999Z",
            },
            "page": 1,
            "page_size": 1000,
            "with_details": True,
        }
        data = _ozon_seller_request("/v1/finance/cash-flow-statement/list", body, account)
        result = data.get("result") or data
        flows = list(result.get("cash_flows") or [])
        details = list(result.get("details") or [])
        raw_pages = [data]
        for page in range(2, int(result.get("page_count") or 1) + 1):
            body["page"] = page
            page_data = _ozon_seller_request(
                "/v1/finance/cash-flow-statement/list", body, account
            )
            raw_pages.append(page_data)
            page_result = page_data.get("result") or page_data
            flows.extend(page_result.get("cash_flows") or [])
            details.extend(page_result.get("details") or [])
        cash_payload = {
            "items": {},
            "cash_flows": flows,
            "cash_flow_details": details,
            "identity": identity,
        }
        save_daily_cache(
            int(account["id"]),
            cash_dataset,
            start,
            end,
            {end: cash_payload},
            {"pages": raw_pages},
        )
    return {
        "account_id": int(account["id"]),
        "store": account["name"],
        "identity": identity,
        "realization": realization,
        "no_report_days": no_report_days,
        "accruals_by_day": accruals_by_day,
        "accrual_types": accrual_types,
        "accrual_complete": accrual_complete,
        "accrual_errors": accrual_errors,
        "cash_flows": flows,
        "cash_flow_details": details,
        "cache": {
            "cache_hit_days": len(realization_hits),
            "fetched_days": len(realization_missing),
            "cashflow_cache_hit": bool(cash_hits),
            "cashflow_fetched": bool(cash_missing),
            "accrual_cache_hit_days": len(accrual_hits),
            "accrual_fetched_days": len(accrual_missing) - sum(
                1 for item in accrual_errors if item.get("scope") in accrual_missing
            ),
        },
    }


def _period_key(period: dict[str, Any]) -> tuple[str, str]:
    return str(period.get("begin") or "")[:10], str(period.get("end") or "")[:10]


def _period_in_scope(period: dict[str, Any], start: str, end: str) -> bool:
    begin, finish = _period_key(period)
    return bool(begin and finish and begin >= start and finish <= end)


def _detail_rows(detail: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        *(((detail.get("delivery") or {}).get("delivery_services") or {}).get("items") or []),
        *(((detail.get("return") or {}).get("return_services") or {}).get("items") or []),
        *((detail.get("services") or {}).get("items") or []),
        *((detail.get("others") or {}).get("items") or []),
    ]


def _ozon_service_category(name: str) -> str:
    lower = name.casefold()
    if "acquiring" in lower:
        return "order_fee"
    if "storage" in lower:
        return "storage"
    if lower.startswith("fines") or "penalty" in lower:
        return "penalty"
    if any(
        marker in lower
        for marker in (
            "costperclick",
            "internetsiteadvertising",
            "promotionwithcostperorder",
        )
    ):
        return "advertising"
    if any(
        marker in lower
        for marker in (
            "directflowlogistic",
            "redistributiondropoff",
            "deliverytohandoverplace",
            "lastmile",
        )
    ):
        return "forward_logistics"
    if any(
        marker in lower
        for marker in (
            "agencyfee",
            "pointsawarded",
            "salecommissions",
            "discountforservices",
        )
    ):
        return "internal_offset"
    return "other_platform_service"


def _ozon_advertising_total(detail: dict[str, Any]) -> float:
    total = 0.0
    for row in _detail_rows(detail):
        if _ozon_service_category(str(row.get("name") or "")) == "advertising":
            total += max(0.0, -_number(row.get("price")))
    return total


def _normalized_ozon_accrual_type_name(value: Any) -> str:
    return "".join(
        character
        for character in str(value or "").casefold()
        if character.isalnum() or character in {"-", " "}
    )


def _is_ozon_forward_logistics_type(type_id: Any, names: dict[int, str]) -> bool:
    try:
        numeric_id = int(type_id)
    except (TypeError, ValueError):
        return False
    if numeric_id in _OZON_FORWARD_LOGISTICS_TYPE_IDS:
        return True
    normalized = _normalized_ozon_accrual_type_name(names.get(numeric_id))
    compact = normalized.replace("-", "").replace(" ", "")
    return normalized in _OZON_FORWARD_LOGISTICS_TYPE_NAMES or compact in {
        item.replace("-", "").replace(" ", "")
        for item in _OZON_FORWARD_LOGISTICS_TYPE_NAMES
    }


def _ozon_realization_commission(row: dict[str, Any], sale_value: float) -> float:
    """Return effective Ozon commission against seller_price_per_instance * qty.

    Since 2026-12-01, Ozon deducts buyer co-invest discounts directly from
    delivery_commission.standard_fee, while daily analytics revenue and
    seller_price_per_instance remain at seller price. Subtracting
    delivery_commission.total from sale_value matches the true platform
    retention for both pre- and post-2026-12-01 realization reports.
    """
    delivery = row.get("delivery_commission") or {}
    if sale_value > 0:
        if delivery.get("total") is not None:
            return max(0.0, sale_value - _number(delivery.get("total")))
        if row.get("commission_ratio") is not None:
            ratio = _number(row.get("commission_ratio"))
            if 0 < ratio <= 1.0:
                return max(0.0, sale_value * ratio)
    return max(0.0, _number(delivery.get("standard_fee")))


def calibrate_ozon_costs(
    account: dict[str, Any],
    payload: dict[str, Any],
    start: str,
    end: str,
    run_id: int,
) -> dict[str, Any]:
    account_id = int(account["id"])
    with connect() as conn:
        by_code, by_id = _sku_map(conn, account_id)
        by_external = _sku_external_map(conn, account_id)
        managed_sku_ids = {
            int(row["id"])
            for row in conn.execute(
                """SELECT id FROM skus
                   WHERE account_id=? AND managed=1
                     AND platform_sku<>'__OZON_FINANCE_UNMATCHED__'""",
                (account_id,),
            )
        }
    metrics: dict[int, dict[str, float]] = defaultdict(
        lambda: {
            "sales": 0.0,
            "sale_units": 0.0,
            "returns": 0.0,
            "return_units": 0.0,
            "commission": 0.0,
            "settled_sales": 0.0,
            "settled_units": 0.0,
        }
    )
    unmatched: set[str] = set()
    accrual_type_names = {
        int(item["id"]): str(item.get("name") or "")
        for item in payload.get("accrual_types") or []
        if str(item.get("id") or "").lstrip("-").isdigit()
    }
    logistics_costs: dict[int, float] = defaultdict(float)
    logistics_quantities: dict[tuple[str, str, int], float] = {}
    logistics_unmatched: set[str] = set()
    if payload.get("accrual_complete"):
        for daily in payload.get("accruals_by_day") or []:
            cache_day = str(daily.get("date") or "")[:10]
            for accrual in daily.get("accruals") or []:
                posting = accrual.get("posting") or {}
                unit_number = str(accrual.get("unit_number") or "").strip()
                accrual_day = str(accrual.get("date") or cache_day)[:10]
                for product in posting.get("products") or []:
                    external = str(product.get("sku") or "").strip()
                    sku = by_external.get(external.casefold())
                    if not sku:
                        if external:
                            logistics_unmatched.add(external)
                        continue
                    forward_cost = 0.0
                    for service in ((product.get("delivery") or {}).get("services") or []):
                        if not _is_ozon_forward_logistics_type(
                            service.get("type_id"), accrual_type_names
                        ):
                            continue
                        forward_cost += max(
                            0.0,
                            -_number((service.get("accrued") or {}).get("amount")),
                        )
                    if forward_cost <= 0:
                        continue
                    sku_id = int(sku["id"])
                    logistics_costs[sku_id] += forward_cost
                    quantity_key = (accrual_day, unit_number, sku_id)
                    logistics_quantities[quantity_key] = max(
                        logistics_quantities.get(quantity_key, 0.0),
                        _number(product.get("quantity")),
                    )
    scoped_periods = {
        _period_key(flow.get("period") or {}): flow
        for flow in payload["cash_flows"]
        if _period_in_scope(flow.get("period") or {}, start, end)
    }
    for daily in payload["realization"]:
        day = daily["date"]
        period = next((key for key in scoped_periods if key[0] <= day <= key[1]), None)
        for row in daily["rows"]:
            offer = str((row.get("item") or {}).get("offer_id") or "").strip()
            sku = by_code.get(offer.casefold())
            if not sku:
                if offer:
                    unmatched.add(offer)
                continue
            item = metrics[int(sku["id"])]
            price = _number(row.get("seller_price_per_instance"))
            delivery = row.get("delivery_commission") or {}
            returned = row.get("return_commission") or {}
            delivered = _number(delivery.get("quantity"))
            returned_qty = _number(returned.get("quantity"))
            sale_value = price * delivered
            item["sales"] += sale_value
            item["sale_units"] += delivered
            item["returns"] += price * returned_qty
            item["return_units"] += returned_qty
            item["commission"] += _ozon_realization_commission(row, sale_value)
            if period:
                item["settled_sales"] += sale_value
                item["settled_units"] += delivered

    details = {
        _period_key(item.get("period") or {}): item
        for item in payload["cash_flow_details"]
        if _period_in_scope(item.get("period") or {}, start, end)
    }
    gross = sum(_number(flow.get("orders_amount")) for flow in scoped_periods.values())
    logistics = sum(
        max(0.0, -_number(flow.get("item_delivery_and_return_amount")))
        for flow in scoped_periods.values()
    )
    services: dict[str, float] = defaultdict(float)
    for detail in details.values():
        non_forward_rows = [
            *(((detail.get("return") or {}).get("return_services") or {}).get("items") or []),
            *((detail.get("services") or {}).get("items") or []),
            *((detail.get("others") or {}).get("items") or []),
        ]
        for row in non_forward_rows:
            category = _ozon_service_category(str(row.get("name") or ""))
            if category in {"advertising", "internal_offset", "forward_logistics"}:
                continue
            services[category] += max(0.0, -_number(row.get("price")))

    settled_units = sum(item["settled_units"] for item in metrics.values())
    store_logistics_per_settled_unit = (
        logistics / settled_units if settled_units > 0 else None
    )

    changed = written = skipped = skipped_out_of_scope = 0
    last_mile_written = 0
    last_mile_samples: list[dict[str, Any]] = []
    store_rates = {
        category: (amount / gross * 100 if gross > 0 else None)
        for category, amount in services.items()
        if category in {"order_fee", "storage", "penalty", "other_platform_service"}
        and amount > 0
    }
    note_prefix = f"来源：Ozon Finance API {start}~{end}；自动财务校准"
    with transaction() as conn:
        for sku_id, item in metrics.items():
            if sku_id not in managed_sku_ids:
                skipped_out_of_scope += 1
                continue
            if item["sales"] <= 0 or item["sale_units"] <= 0:
                skipped += 1
                continue
            values: dict[str, tuple[float, str, str]] = {
                "commission": (
                    item["commission"] / item["sales"] * 100,
                    "percentage_of_sale",
                    "商品实现报告(标价金额-实收total)÷标价金额（适配Ozon 12月新计价）",
                ),
            }
            if item["sale_units"] >= 5:
                values["returns"] = (
                    item["returns"] / item["sales"] * 100,
                    "percentage_of_sale",
                    "至少5件成交样本；退货商品金额÷成交金额",
                )
            for category, rate in store_rates.items():
                if rate is not None:
                    values[category] = (
                        rate,
                        "percentage_of_sale",
                        "店铺现金流费用÷店铺结算销售额",
                    )
            for category, (amount, method, method_note) in values.items():
                did_change = _write_calibration(
                    conn,
                    run_id=run_id,
                    account_id=account_id,
                    sku_id=sku_id,
                    platform="ozon",
                    category=category,
                    amount=amount,
                    method=method,
                    currency=str(account.get("settlement_currency") or "RUB"),
                    start=start,
                    end=end,
                    sample_sales=item["sales"],
                    sample_units=item["sale_units"],
                    note=f"{note_prefix}；{method_note}",
                )
                written += 1
                changed += int(did_change)
        if payload.get("accrual_complete"):
            units_by_sku: dict[int, float] = defaultdict(float)
            for (_, _, sku_id), quantity in logistics_quantities.items():
                units_by_sku[sku_id] += quantity
            for sku_id, logistics_cost in logistics_costs.items():
                if sku_id not in managed_sku_ids:
                    continue
                units = units_by_sku.get(sku_id, 0.0)
                if logistics_cost <= 0 or units <= 0:
                    continue
                amount = logistics_cost / units
                did_change = _write_calibration(
                    conn,
                    run_id=run_id,
                    account_id=account_id,
                    sku_id=sku_id,
                    platform="ozon",
                    category="last_mile",
                    amount=amount,
                    method="per_unit",
                    currency=str(account.get("settlement_currency") or "RUB"),
                    start=start,
                    end=end,
                    sample_sales=metrics[sku_id]["sales"],
                    sample_units=units,
                    note=(
                        f"来源：Ozon /v1/finance/accrual/by-day {start}~{end}；"
                        "SKU正向物流及Drop-Off费用÷去重发货件数"
                    ),
                )
                written += 1
                last_mile_written += 1
                changed += int(did_change)
                sku_row = by_id.get(sku_id)
                last_mile_samples.append(
                    {
                        "platform_sku": str(sku_row["platform_sku"] if sku_row else sku_id),
                        "external_id": str(sku_row["external_id"] if sku_row else ""),
                        "units": round(units, 6),
                        "cost": round(logistics_cost, 6),
                        "per_unit": round(amount, 6),
                    }
                )
    return {
        "sku_samples": sum(1 for sku_id in metrics if sku_id in managed_sku_ids),
        "store_sku_samples": len(metrics),
        "managed_skus": len(managed_sku_ids),
        "settled_periods": len(scoped_periods),
        "written": written,
        "changed": changed,
        "skipped_no_sales": skipped,
        "skipped_out_of_scope": skipped_out_of_scope,
        "last_mile_update": (
            "sku_accrual_average"
            if payload.get("accrual_complete")
            else "skipped_incomplete_accrual_data"
        ),
        "last_mile_written": last_mile_written,
        "last_mile_sample_skus": sorted(
            last_mile_samples, key=lambda item: item["platform_sku"].casefold()
        ),
        "accrual_complete": bool(payload.get("accrual_complete")),
        "accrual_errors": list(payload.get("accrual_errors") or []),
        "logistics_unmatched_external_ids": sorted(logistics_unmatched),
        "store_logistics_per_settled_unit": (
            None
            if store_logistics_per_settled_unit is None
            else round(store_logistics_per_settled_unit, 6)
        ),
        "unmatched": sorted(unmatched, key=str.casefold),
    }


def import_ozon_financial(
    account: dict[str, Any], payload: dict[str, Any], start: str, end: str
) -> dict[str, Any]:
    account_id = int(account["id"])
    with transaction() as conn:
        by_code, _ = _sku_map(conn, account_id)
        special = conn.execute(
            "SELECT id FROM skus WHERE account_id=? AND platform_sku='__OZON_FINANCE_UNMATCHED__'",
            (account_id,),
        ).fetchone()
        if special:
            special_id = int(special["id"])
            conn.execute(
                "UPDATE skus SET operator=NULL,operator_id=NULL,managed=0 WHERE id=?",
                (special_id,),
            )
        else:
            cursor = conn.execute(
                """INSERT INTO skus
                   (account_id,internal_sku,platform_sku,name,chinese_name,managed,operator,operator_id)
                   VALUES(?,?,?,?,?,0,NULL,NULL)""",
                (
                    account_id,
                    "__OZON_FINANCE_UNMATCHED__",
                    "__OZON_FINANCE_UNMATCHED__",
                    "Ozon finance unmatched store adjustment",
                    "Ozon财务未匹配商品/店铺调整",
                ),
            )
            special_id = int(cursor.lastrowid)

        flows = {
            _period_key(item.get("period") or {}): item
            for item in payload["cash_flows"]
            if _period_in_scope(item.get("period") or {}, start, end)
        }
        details = {
            _period_key(item.get("period") or {}): item
            for item in payload["cash_flow_details"]
            if _period_in_scope(item.get("period") or {}, start, end)
        }
        daily_by_period: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for daily in payload["realization"]:
            for key in flows:
                if key[0] <= daily["date"] <= key[1]:
                    daily_by_period[key].extend(daily["rows"])
                    break

        inserted = 0
        unmatched: set[str] = set()
        for key, flow in flows.items():
            groups: dict[int, dict[str, Any]] = defaultdict(
                lambda: {
                    "sales_base": 0.0,
                    "sale_units": 0.0,
                    "return_units": 0.0,
                }
            )
            for row in daily_by_period.get(key, []):
                offer = str((row.get("item") or {}).get("offer_id") or "").strip()
                sku = by_code.get(offer.casefold())
                sku_id = int(sku["id"]) if sku else special_id
                if not sku and offer:
                    unmatched.add(offer)
                price = _number(row.get("seller_price_per_instance"))
                delivery = row.get("delivery_commission") or {}
                returned = row.get("return_commission") or {}
                groups[sku_id]["sales_base"] += price * _number(delivery.get("quantity"))
                groups[sku_id]["sale_units"] += _number(delivery.get("quantity"))
                groups[sku_id]["return_units"] += _number(returned.get("quantity"))
            if not groups:
                groups[special_id]
            total_base = sum(item["sales_base"] for item in groups.values())
            if total_base <= 0:
                groups[special_id]["sales_base"] = 1.0
                total_base = 1.0

            gross = _number(flow.get("orders_amount"))
            settlement = sum(
                _number(flow.get(field))
                for field in (
                    "orders_amount",
                    "returns_amount",
                    "commission_amount",
                    "services_amount",
                    "item_delivery_and_return_amount",
                )
            )
            platform_cost = gross - settlement
            detail = details.get(key, {})
            ads = _ozon_advertising_total(detail)
            service_totals: dict[str, float] = defaultdict(float)
            for service in _detail_rows(detail):
                service_totals[_ozon_service_category(str(service.get("name") or ""))] += max(
                    0.0, -_number(service.get("price"))
                )
            logistics = max(0.0, -_number(flow.get("item_delivery_and_return_amount")))
            day = key[1]
            conn.execute(
                """DELETE FROM financial_metrics WHERE date=?
                   AND sku_id IN (SELECT id FROM skus WHERE account_id=?)""",
                (day, account_id),
            )
            for sku_id, group in groups.items():
                weight = group["sales_base"] / total_base
                sales = gross * weight
                sku_settlement = settlement * weight
                platform_fees = platform_cost * weight
                realized_units = group["sale_units"] - group["return_units"]
                if sku_id == special_id:
                    internal = {
                        "fixed_cost": None,
                        "status": "incomplete",
                        "errors": ["财务商品未匹配，缺少进货价和头程运费"],
                    }
                else:
                    internal = calculate_financial_internal_cost(
                        conn, sku_id, day, realized_units, sales
                    )
                fixed_cost = internal["fixed_cost"]
                total_cost = None if fixed_cost is None else platform_fees + float(fixed_cost)
                actual_profit = None if fixed_cost is None else sku_settlement - float(fixed_cost)
                note = (
                    f"Ozon现金流实际结算 {key[0]}至{key[1]}；店铺级费用按商品实现销售额分摊；"
                    "推广费已包含在平台结算费用中，展示但不重复扣除"
                )
                if internal.get("errors"):
                    note += "；" + "；".join(internal["errors"])
                conn.execute(
                    """INSERT INTO financial_metrics
                       (date,sku_id,sale_units,return_units,realized_units,
                        settlement_revenue,sales,logistics,storage,acceptance,
                        penalties,deductions,other_adjustments,ad_spend,fixed_cost,
                        platform_fees,total_cost,actual_profit,currency,cost_status,
                        source_status,source_note)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        day,
                        sku_id,
                        group["sale_units"],
                        group["return_units"],
                        realized_units,
                        round(sku_settlement, 6),
                        round(sales, 6),
                        round(logistics * weight, 6),
                        round(service_totals["storage"] * weight, 6),
                        0.0,
                        round(service_totals["penalty"] * weight, 6),
                        round(
                            platform_fees
                            - logistics * weight
                            - service_totals["storage"] * weight
                            - service_totals["penalty"] * weight,
                            6,
                        ),
                        0.0,
                        round(ads * weight, 6),
                        fixed_cost,
                        round(platform_fees, 6),
                        None if total_cost is None else round(total_cost, 6),
                        None if actual_profit is None else round(actual_profit, 6),
                        str(flow.get("currency_code") or account.get("settlement_currency") or "RUB"),
                        internal["status"],
                        "partial" if sku_id == special_id else "success",
                        note,
                    ),
                )
                if sku_id != special_id:
                    auto_enable_managed_on_sale(
                        conn, sku_id, units=group["sale_units"], sales=sales
                    )
                inserted += 1
    return {
        "settled_periods": len(flows),
        "rows_inserted": inserted,
        "unmatched": sorted(unmatched, key=str.casefold),
        "no_report_days": payload["no_report_days"],
    }


def sync_financial_reports(
    start: str,
    end: str,
    *,
    auto_calibrate_costs: bool = True,
    force_refresh: bool = False,
    platforms: list[str] | None = None,
) -> int:
    _days(start, end)
    if not _FINANCE_LOCK.acquire(blocking=False):
        raise RuntimeError("已有财务报告更新任务正在运行")
    run_id = _create_run(start, end)
    details: dict[str, Any] = {
        "accounts": [],
        "calibration": {"enabled": bool(auto_calibrate_costs), "changed": 0, "written": 0},
        "unsupported": ["Kaspi暂不支持财务报告自动更新与校准"],
    }
    scanned = success = failed = 0
    try:
        selected_platforms = [
            item for item in (platforms or ["wb", "ozon"]) if item in {"wb", "ozon"}
        ]
        if not selected_platforms:
            raise ValueError("财务报告至少选择一个平台")
        placeholders = ",".join("?" for _ in selected_platforms)
        with connect() as conn:
            accounts = [
                dict(row)
                for row in conn.execute(
                    f"""SELECT * FROM accounts
                       WHERE enabled=1 AND platform IN ({placeholders}) ORDER BY platform,id""",
                    selected_platforms,
                )
            ]
        scanned = len(accounts)
        for account in accounts:
            account_result: dict[str, Any] = {
                "account_id": account["id"],
                "store_name": account["name"],
                "platform": account["platform"],
            }
            try:
                if account["platform"] == "wb":
                    rows, cache = fetch_wb_financial_cached(
                        account, start, end, force_refresh=force_refresh
                    )
                    imported = import_wb_financial_rows(
                        int(account["id"]), rows, start, end
                    )
                    calibration = (
                        calibrate_wb_costs(account, rows, start, end, run_id)
                        if auto_calibrate_costs
                        else {"written": 0, "changed": 0}
                    )
                    if auto_calibrate_costs:
                        with transaction() as conn:
                            imported = rebuild_wb_financial_metrics(
                                conn, int(account["id"]), start, end
                            )
                    account_result.update(cache=cache)
                else:
                    payload = fetch_ozon_financial(
                        account, start, end, force_refresh=force_refresh
                    )
                    imported = import_ozon_financial(account, payload, start, end)
                    calibration = (
                        calibrate_ozon_costs(account, payload, start, end, run_id)
                        if auto_calibrate_costs
                        else {"written": 0, "changed": 0}
                    )
                    if auto_calibrate_costs:
                        imported = import_ozon_financial(account, payload, start, end)
                    account_result.update(cache=payload.get("cache") or {})
                account_result.update(
                    status="success", import_result=imported, calibration=calibration
                )
                details["calibration"]["changed"] += int(calibration.get("changed") or 0)
                details["calibration"]["written"] += int(calibration.get("written") or 0)
                success += 1
            except Exception as exc:
                account_result.update(status="failed", error=str(exc))
                failed += 1
            details["accounts"].append(account_result)
        if auto_calibrate_costs:
            with transaction() as conn:
                details["recalculate"] = {
                    platform: recalculate_range(conn, start, end, platform)
                    for platform in selected_platforms
                }
        status = "success" if failed == 0 else ("partial" if success else "failed")
        _finish_run(run_id, status, scanned, success, failed, details)
    except Exception as exc:
        details.setdefault("errors", []).append({"error": str(exc)})
        _finish_run(run_id, "failed", scanned, success, max(1, failed), details)
    finally:
        _FINANCE_LOCK.release()
    return run_id


def start_background_financial_sync(
    start: str,
    end: str,
    *,
    auto_calibrate_costs: bool = True,
    force_refresh: bool = False,
    platforms: list[str] | None = None,
) -> threading.Thread:
    _days(start, end)
    thread = threading.Thread(
        target=sync_financial_reports,
        args=(start, end),
        kwargs={
            "auto_calibrate_costs": auto_calibrate_costs,
            "force_refresh": force_refresh,
            "platforms": platforms,
        },
        name=f"erp-finance-{start}-{end}",
        daemon=True,
    )
    thread.start()
    return thread
