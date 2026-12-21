from __future__ import annotations

import argparse
import json
import mimetypes
import re
import sqlite3
from datetime import date, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from erp.costs import (
    calculate_unit_cost,
    cost_category_group,
    exchange_rate,
    overwrite_cost_item,
    recalculate_range,
    save_account_standard_costs,
    save_standard_costs,
)
from erp.catalog import start_catalog_sync
from erp.credentials import (
    provision_credentials,
    provision_ozon_performance_credentials,
    remove_credential,
)
from erp.db import (
    APP_ROOT,
    RESERVED_OPERATOR_NAMES,
    connect,
    init_db,
    rows_to_dicts,
    transaction,
)
from erp.financial import financial_break_even_map
from erp.finance_sync import start_background_financial_sync
from erp.interactions import (
    ignore_interaction,
    interactions_config_payload,
    list_interactions,
    manual_reply_interaction,
    save_cs_config,
    start_background_interaction_sync,
    sync_customer_interactions,
    translate_interaction_to_zh,
    translate_missing_interactions,
    translate_reply_to_russian,
)
from erp.rates import sync_latest_rates, validate_rate_sync_settings
from erp.scheduler import (
    catalog_schedule_status,
    financial_schedule_status,
    schedule_status,
    start_scheduler,
)
from erp.sync import start_background_sync
from erp.runtime import prepare_runtime_environment
from erp.wb_commission import apply_sku_commission, tariff_status


STATIC_DIR = APP_ROOT / "static"
MAX_BODY = 2 * 1024 * 1024

# Windows' default TEMP is commonly on C:.  Collector responses can be large,
# so pin all subprocess and tempfile work to the ERP data drive at startup.
prepare_runtime_environment()


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


def _bool_query(value: str | None, default: bool = True) -> bool:
    if value is None:
        return default
    return value.lower() not in {"0", "false", "no", "all"}


def _csv_query(params: dict[str, list[str]], key: str) -> list[str] | None:
    if key not in params:
        return None
    raw = params.get(key, [""])[0].strip()
    if not raw or raw == "__none__":
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _dashboard(params: dict[str, list[str]]) -> dict:
    basis = params.get("basis", ["estimated"])[0].lower()
    if basis == "financial":
        return _financial_dashboard(params)
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    start = params.get("start", [yesterday])[0]
    end = params.get("end", [start])[0]
    platforms = _csv_query(params, "platforms")
    if platforms is None and params.get("platform", [""])[0]:
        platforms = [params["platform"][0].lower()]
    account_ids = _csv_query(params, "account_ids")
    if account_ids is None and params.get("account_id", [""])[0]:
        account_ids = [params["account_id"][0]]
    operator_ids = _csv_query(params, "operator_ids")
    if operator_ids is None and params.get("operator_id", [""])[0]:
        operator_ids = [params["operator_id"][0]]
    group_by = params.get("group_by", ["sku"])[0]
    if group_by not in {"sku", "store", "operator"}:
        group_by = "sku"
    search = params.get("search", [""])[0].strip()
    managed_only = _bool_query(params.get("managed", [None])[0], False)
    sales_only = _bool_query(params.get("sales_only", [None])[0], False)
    sql = """SELECT d.id,d.date,a.platform,a.name AS store_name,a.settlement_currency,
                    s.id AS sku_id,s.platform_sku,s.internal_sku,s.name,s.chinese_name,
                    s.operator_id,COALESCE(o.name,s.operator) AS operator,s.managed,
                    d.units,d.orders,d.sales,d.sales_currency,d.ad_spend,d.ad_currency,
                    d.unit_cost,d.total_cost,d.profit,d.profit_currency,d.cost_status,
                    d.source_status,d.source_note,d.updated_at
             FROM daily_metrics d
             JOIN skus s ON s.id=d.sku_id
             JOIN accounts a ON a.id=s.account_id
             LEFT JOIN operators o ON o.id=s.operator_id
             WHERE d.date BETWEEN ? AND ?"""
    args: list[object] = [start, end]
    if platforms is not None:
        clean_platforms = [item for item in platforms if item in {"ozon", "wb", "kaspi"}]
        if not clean_platforms:
            sql += " AND 1=0"
        else:
            sql += f" AND a.platform IN ({','.join('?' for _ in clean_platforms)})"
            args.extend(clean_platforms)
    if account_ids is not None:
        clean_accounts = [int(item) for item in account_ids if item.isdigit()]
        if not clean_accounts:
            sql += " AND 1=0"
        else:
            sql += f" AND a.id IN ({','.join('?' for _ in clean_accounts)})"
            args.extend(clean_accounts)
    if operator_ids is not None:
        clean_operators = [int(item) for item in operator_ids if item.isdigit()]
        if not clean_operators:
            sql += " AND 1=0"
        else:
            sql += f" AND s.operator_id IN ({','.join('?' for _ in clean_operators)})"
            args.extend(clean_operators)
    if managed_only:
        sql += " AND s.managed=1"
    if search:
        sql += " AND (s.platform_sku LIKE ? OR s.internal_sku LIKE ? OR s.name LIKE ? OR s.chinese_name LIKE ?)"
        term = f"%{search}%"
        args.extend([term, term, term, term])
    sql += " ORDER BY d.date DESC,CASE a.platform WHEN 'ozon' THEN 1 WHEN 'wb' THEN 2 ELSE 3 END,s.id"
    with connect() as conn:
        rows = rows_to_dicts(conn.execute(sql, args).fetchall())
        for row in rows:
            sales = float(row.get("sales") or 0)
            profit = row.get("profit")
            row["profit_rate"] = round(float(profit) / sales * 100, 2) if profit is not None and sales else None
            row["profit_cny"] = None
            row["profit_cny_rate"] = None
            row["cny_rate"] = None
            try:
                rate = exchange_rate(
                    conn,
                    row.get("profit_currency") or row["sales_currency"],
                    "CNY",
                    row["date"],
                )
                row["cny_rate"] = rate
                if profit is not None:
                    row["profit_cny"] = round(float(profit) * rate, 2)
                    row["profit_cny_rate"] = round(rate, 8)
            except ValueError:
                pass
    grouped: dict[tuple, dict] = {}
    for row in rows:
        if group_by == "sku":
            key = ("sku", row["sku_id"], row["sales_currency"])
            platform = row["platform"]
            store_name = row["store_name"]
            operator = row.get("operator") or "待分配"
            operator_id = row.get("operator_id")
            platform_sku = row["platform_sku"]
            chinese_name = row.get("chinese_name") or "—"
            name = row["name"]
        else:
            label = row["store_name"] if group_by == "store" else (row.get("operator") or "待分配")
            key = (group_by, label, row["sales_currency"])
            platform = row["platform"] if group_by == "store" else ""
            store_name = row["store_name"] if group_by == "store" else "全部店铺"
            operator = label if group_by == "operator" else "—"
            operator_id = row.get("operator_id") if group_by == "operator" else None
            platform_sku = label
            chinese_name = "—"
            name = "按店铺汇总" if group_by == "store" else "按运营汇总"
        item = grouped.setdefault(
            key,
            {
                "date": f"{start} → {end}", "platform": platform,
                "store_name": store_name, "operator": operator, "operator_id": operator_id,
                "sku_id": row.get("sku_id") if group_by == "sku" else None,
                "platform_sku": platform_sku, "chinese_name": chinese_name, "name": name,
                "units": 0, "orders": 0, "sales": 0, "ad_spend": 0,
                "unit_cost": None, "total_cost": 0, "profit": 0,
                "sales_cny": 0, "ad_spend_cny": 0, "total_cost_cny": 0,
                "cny_complete": True,
                "profit_cny": 0, "profit_complete": True,
                "profit_cny_complete": True, "cost_complete": True,
                "sales_currency": row["sales_currency"], "ad_currency": row["sales_currency"],
                "profit_currency": row["sales_currency"], "source_status": "success",
            },
        )
        for field in ("units", "orders", "sales", "ad_spend", "total_cost", "profit"):
            item[field] += float(row.get(field) or 0)
        rate = row.get("cny_rate")
        if rate is None:
            item["cny_complete"] = False
        else:
            item["sales_cny"] += float(row.get("sales") or 0) * rate
            item["ad_spend_cny"] += float(row.get("ad_spend") or 0) * rate
            item["total_cost_cny"] += float(row.get("total_cost") or 0) * rate
        if row.get("profit_cny") is None:
            item["profit_cny_complete"] = False
        else:
            item["profit_cny"] += float(row["profit_cny"])
        if row.get("profit") is None:
            item["profit_complete"] = False
        has_sales_activity = (
            abs(float(row.get("units") or 0)) > 1e-9
            or abs(float(row.get("sales") or 0)) > 1e-9
        )
        if has_sales_activity and (
            row.get("total_cost") is None or row.get("cost_status") != "complete"
        ):
            item["cost_complete"] = False
            item["profit_cny_complete"] = False
    rows = list(grouped.values())
    for row in rows:
        for field in ("units", "orders", "sales", "ad_spend", "total_cost", "profit"):
            row[field] = round(row[field], 2)
        for field in ("sales_cny", "ad_spend_cny", "total_cost_cny"):
            row[field] = round(row[field], 2) if row["cny_complete"] else None
        row["unit_cost"] = round(row["total_cost"] / row["units"], 2) if row["units"] and row["cost_complete"] else None
        row["cost_status"] = "complete" if row["cost_complete"] else "incomplete"
        row["profit_cny"] = round(row["profit_cny"], 2) if row["profit_cny_complete"] else None
        row["profit_rate"] = (
            round(row["profit"] / row["sales"] * 100, 2)
            if row["sales"] and row["cost_complete"] and row["profit_complete"]
            else None
        )
    all_rows = rows
    hidden_zero_sales_cost_rows = 0
    totals: dict[str, dict[str, float]] = {}
    totals_cny: dict[str, Any] = {
        "currency": "CNY",
        "units": 0.0,
        "orders": 0.0,
        "sales": 0.0,
        "ad_spend": 0.0,
        "total_cost": 0.0,
        "profit": 0.0,
        "profit_cny": 0.0,
        "cny_complete": True,
        "cost_complete": True,
        "profit_cny_complete": True,
        "profit_cny_rows": 0,
        "hidden_zero_sales_cost_rows": 0,
    }
    for row in all_rows:
        has_sales_activity = (
            abs(float(row.get("units") or 0)) > 1e-9
            or abs(float(row.get("sales") or 0)) > 1e-9
        )
        eff_profit = row.get("profit")
        if eff_profit is None and not has_sales_activity:
            eff_profit = -float(row.get("ad_spend") or 0)
        eff_profit_cny = row.get("profit_cny")
        if eff_profit_cny is None and not has_sales_activity and row.get("cny_complete"):
            eff_profit_cny = -float(row.get("ad_spend_cny") or 0)
        if sales_only and float(row.get("units") or 0) <= 0:
            if (
                abs(float(row.get("ad_spend") or 0)) > 1e-9
                or abs(float(row.get("total_cost") or 0)) > 1e-9
                or abs(float(eff_profit or 0)) > 1e-9
            ):
                hidden_zero_sales_cost_rows += 1

        currency = row["sales_currency"]
        bucket = totals.setdefault(
            currency,
            {
                "units": 0, "orders": 0, "sales": 0, "ad_spend": 0,
                "total_cost": 0, "profit": 0, "profit_cny": 0,
                "profit_cny_complete": True,
            },
        )
        for field in ("units", "orders", "sales", "ad_spend", "total_cost"):
            bucket[field] += float(row.get(field) or 0)
        bucket["profit"] += float(eff_profit or 0)
        if eff_profit_cny is None:
            bucket["profit_cny_complete"] = False
        else:
            bucket["profit_cny"] += float(eff_profit_cny)

        totals_cny["units"] += float(row.get("units") or 0)
        totals_cny["orders"] += float(row.get("orders") or 0)
        if not row.get("cny_complete"):
            totals_cny["cny_complete"] = False
        else:
            totals_cny["sales"] += float(row.get("sales_cny") or 0)
            totals_cny["ad_spend"] += float(row.get("ad_spend_cny") or 0)
            totals_cny["total_cost"] += float(row.get("total_cost_cny") or 0)
        if has_sales_activity and not row.get("cost_complete"):
            totals_cny["cost_complete"] = False
        if eff_profit_cny is None:
            totals_cny["profit_cny_complete"] = False
        else:
            totals_cny["profit"] += float(eff_profit_cny)
            totals_cny["profit_cny"] += float(eff_profit_cny)
            totals_cny["profit_cny_rows"] += 1
    totals_cny["hidden_zero_sales_cost_rows"] = hidden_zero_sales_cost_rows
    if sales_only:
        rows = [row for row in all_rows if row["units"] > 0]
    for bucket in totals.values():
        for field in ("units", "orders", "sales", "ad_spend", "total_cost", "profit"):
            bucket[field] = round(bucket[field], 2)
        bucket["profit_cny"] = round(bucket["profit_cny"], 2) if bucket["profit_cny_complete"] else None
    totals_cny["units"] = round(totals_cny["units"], 2)
    totals_cny["orders"] = round(totals_cny["orders"], 2)
    if all_rows and totals_cny["cny_complete"]:
        totals_cny["sales"] = round(totals_cny["sales"], 2)
        totals_cny["ad_spend"] = round(totals_cny["ad_spend"], 2)
        totals_cny["total_cost"] = round(totals_cny["total_cost"], 2)
    elif not all_rows:
        totals_cny["sales"] = 0.0
        totals_cny["ad_spend"] = 0.0
        totals_cny["total_cost"] = 0.0
    else:
        totals_cny["sales"] = None
        totals_cny["ad_spend"] = None
        totals_cny["total_cost"] = None
    totals_cny["unit_cost"] = (
        round(totals_cny["total_cost"] / totals_cny["units"], 2)
        if totals_cny["units"] and totals_cny["total_cost"] is not None and totals_cny["cost_complete"]
        else None
    )
    if all_rows and totals_cny["profit_cny_complete"]:
        totals_cny["profit"] = round(totals_cny["profit"], 2)
        totals_cny["profit_cny"] = round(totals_cny["profit_cny"], 2)
    elif not all_rows:
        totals_cny["profit"] = 0.0
        totals_cny["profit_cny"] = 0.0
    else:
        totals_cny["profit"] = None
        totals_cny["profit_cny"] = None
    totals_cny["profit_rate"] = (
        round(totals_cny["profit_cny"] / totals_cny["sales"] * 100, 2)
        if totals_cny["profit_cny"] is not None and totals_cny["sales"]
        else None
    )
    return {
        "start": start,
        "end": end,
        "group_by": group_by,
        "basis": "estimated",
        "sales_only": sales_only,
        "hidden_zero_sales_cost_rows": hidden_zero_sales_cost_rows,
        "rows": rows,
        "totals_by_currency": totals,
        "totals_cny": totals_cny,
    }


_FEE_COMPARE_LABELS = {
    "selling": "销售结算扣费",
    "logistics": "尾程/平台物流",
    "storage": "仓储费",
    "acceptance": "入库验收费",
    "penalty": "罚款",
    "other": "其他平台服务费",
}


def _estimated_fee_map(
    conn: sqlite3.Connection, sku_ids: list[int], start: str, end: str
) -> dict[int, dict]:
    if not sku_ids:
        return {}
    placeholders = ",".join("?" for _ in sku_ids)
    rows = conn.execute(
        f"""SELECT sku_id,units,sales,cost_breakdown_json
              FROM daily_metrics
             WHERE sku_id IN ({placeholders}) AND date BETWEEN ? AND ?""",
        (*sku_ids, start, end),
    ).fetchall()
    result: dict[int, dict] = {}
    for row in rows:
        bucket = result.setdefault(
            int(row["sku_id"]),
            {
                "sales": 0.0,
                "covered_rows": 0,
                "parts": {key: 0.0 for key in _FEE_COMPARE_LABELS},
            },
        )
        bucket["sales"] += float(row["sales"] or 0)
        if not row["cost_breakdown_json"]:
            continue
        try:
            payload = json.loads(row["cost_breakdown_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        lines = payload.get("lines") or []
        if not isinstance(lines, list):
            continue
        bucket["covered_rows"] += 1
        units = float(row["units"] or 0)
        for line in lines:
            group = cost_category_group(str(line.get("group") or line.get("category") or ""))
            if group in {"commission", "order_fee", "returns", "pickup_return_service"}:
                target = "selling"
            elif group == "last_mile":
                target = "logistics"
            elif group in {"storage", "acceptance", "penalty"}:
                target = group
            elif group == "other_platform_service":
                target = "other"
            else:
                continue
            bucket["parts"][target] += float(line.get("converted_unit_amount") or 0) * units
    return result


def _fee_comparison(platform: str, row: dict, estimated: dict | None) -> dict:
    financial_sales = float(row.get("sales") or 0)
    estimated_sales = float((estimated or {}).get("sales") or 0)
    if not estimated or not estimated.get("covered_rows") or financial_sales <= 0 or estimated_sales <= 0:
        return {
            "status": "unavailable",
            "note": "同期缺少可比的经营预估成本明细或财务销售额",
            "parts": [],
        }
    actual = {
        "selling": (
            max(0.0, float(row.get("sales") or 0) - float(row.get("settlement_revenue") or 0))
            if platform == "wb"
            else max(0.0, float(row.get("deductions") or 0) - float(row.get("other_adjustments") or 0))
        ),
        "logistics": max(0.0, float(row.get("logistics") or 0)),
        "storage": max(0.0, float(row.get("storage") or 0)),
        "acceptance": max(0.0, float(row.get("acceptance") or 0)),
        "penalty": max(0.0, float(row.get("penalties") or 0)),
        "other": (
            max(0.0, float(row.get("deductions") or 0) - float(row.get("other_adjustments") or 0))
            if platform == "wb"
            else 0.0
        ),
    }
    expected = estimated["parts"]
    parts = []
    for key, label in _FEE_COMPARE_LABELS.items():
        erp_amount = float(expected.get(key) or 0)
        actual_amount = float(actual.get(key) or 0)
        erp_rate = erp_amount / estimated_sales * 100
        actual_rate = actual_amount / financial_sales * 100
        gap = actual_rate - erp_rate
        parts.append(
            {
                "key": key,
                "label": label,
                "erp_amount": round(erp_amount, 2),
                "actual_amount": round(actual_amount, 2),
                "erp_rate": round(erp_rate, 2),
                "actual_rate": round(actual_rate, 2),
                "gap_pp": round(gap, 2),
                "gap_amount": round(financial_sales * gap / 100, 2),
            }
        )
    erp_total_rate = sum(item["erp_rate"] for item in parts)
    actual_total_rate = sum(item["actual_rate"] for item in parts)
    gap = actual_total_rate - erp_total_rate
    return {
        "status": "complete",
        "currency": row.get("sales_currency"),
        "estimated_sales": round(estimated_sales, 2),
        "financial_sales": round(financial_sales, 2),
        "erp_rate": round(erp_total_rate, 2),
        "actual_rate": round(actual_total_rate, 2),
        "gap_pp": round(gap, 2),
        "gap_amount": round(financial_sales * gap / 100, 2),
        "parts": parts,
        "note": "差异=财务实际费率－ERP预计费率；不含推广费、进货价、头程、出仓费和海外仓杂费+店铺维度费用",
    }


def _financial_dashboard(params: dict[str, list[str]]) -> dict:
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    start = params.get("start", [yesterday])[0]
    end = params.get("end", [start])[0]
    account_ids = _csv_query(params, "account_ids")
    if account_ids is None and params.get("account_id", [""])[0]:
        account_ids = [params["account_id"][0]]
    operator_ids = _csv_query(params, "operator_ids")
    if operator_ids is None and params.get("operator_id", [""])[0]:
        operator_ids = [params["operator_id"][0]]
    group_by = params.get("group_by", ["sku"])[0]
    if group_by not in {"sku", "store", "operator"}:
        group_by = "sku"
    search = params.get("search", [""])[0].strip()
    managed_only = _bool_query(params.get("managed", [None])[0], False)
    sales_only = _bool_query(params.get("sales_only", [None])[0], False)
    sql = """SELECT f.date,a.platform,a.name AS store_name,a.settlement_currency,
                    s.id AS sku_id,s.platform_sku,s.internal_sku,s.name,s.chinese_name,
                    s.operator_id,COALESCE(o.name,s.operator) AS operator,s.managed,
                    f.sale_units,f.return_units,f.realized_units AS units,
                    f.settlement_revenue,f.sales,f.logistics,f.storage,f.acceptance,
                    f.penalties,f.deductions,f.other_adjustments,
                    f.ad_spend,f.fixed_cost,f.platform_fees,
                    f.total_cost,f.actual_profit AS profit,f.currency AS sales_currency,
                    f.currency AS ad_currency,f.currency AS profit_currency,
                    f.cost_status,f.source_status,f.source_note,f.updated_at
             FROM financial_metrics f
             JOIN skus s ON s.id=f.sku_id
             JOIN accounts a ON a.id=s.account_id
             LEFT JOIN operators o ON o.id=s.operator_id
             WHERE f.date BETWEEN ? AND ? AND a.platform IN ('wb','ozon')"""
    args: list[object] = [start, end]
    if account_ids is not None:
        clean_accounts = [int(item) for item in account_ids if item.isdigit()]
        if not clean_accounts:
            sql += " AND 1=0"
        else:
            sql += f" AND a.id IN ({','.join('?' for _ in clean_accounts)})"
            args.extend(clean_accounts)
    if operator_ids is not None:
        clean_operators = [int(item) for item in operator_ids if item.isdigit()]
        if not clean_operators:
            sql += " AND 1=0"
        else:
            sql += f" AND s.operator_id IN ({','.join('?' for _ in clean_operators)})"
            args.extend(clean_operators)
    if managed_only:
        sql += " AND s.managed=1"
    if search:
        sql += " AND (s.platform_sku LIKE ? OR s.internal_sku LIKE ? OR s.name LIKE ? OR s.chinese_name LIKE ?)"
        term = f"%{search}%"
        args.extend([term, term, term, term])
    sql += " ORDER BY f.date DESC,s.id"
    with connect() as conn:
        source_rows = rows_to_dicts(conn.execute(sql, args).fetchall())
        for row in source_rows:
            row["profit_cny"] = None
            row["cny_rate"] = None
            try:
                rate = exchange_rate(
                    conn,
                    row.get("profit_currency") or row["sales_currency"],
                    "CNY",
                    row["date"],
                )
                row["cny_rate"] = rate
                if row.get("profit") is not None:
                    row["profit_cny"] = round(float(row["profit"]) * rate, 2)
            except ValueError:
                pass
        estimated_fees = _estimated_fee_map(
            conn,
            sorted({int(row["sku_id"]) for row in source_rows}),
            start,
            end,
        )

    grouped: dict[tuple, dict] = {}
    for row in source_rows:
        if group_by == "sku":
            key = ("sku", row["sku_id"], row["sales_currency"])
            platform = row["platform"]
            store_name = row["store_name"]
            operator = row.get("operator") or "待分配"
            operator_id = row.get("operator_id")
            platform_sku = row["platform_sku"]
            chinese_name = row.get("chinese_name") or "—"
            name = row["name"]
        else:
            label = row["store_name"] if group_by == "store" else (row.get("operator") or "待分配")
            key = (group_by, label, row["sales_currency"])
            platform = row["platform"] if group_by == "store" else ""
            store_name = row["store_name"] if group_by == "store" else "全部店铺"
            operator = label if group_by == "operator" else "—"
            operator_id = row.get("operator_id") if group_by == "operator" else None
            platform_sku = label
            chinese_name = "—"
            name = "按店铺汇总" if group_by == "store" else "按运营汇总"
        item = grouped.setdefault(
            key,
            {
                "date": f"{start} → {end}",
                "platform": platform,
                "store_name": store_name,
                "operator": operator,
                "operator_id": operator_id,
                "sku_id": row.get("sku_id") if group_by == "sku" else None,
                "platform_sku": platform_sku,
                "chinese_name": chinese_name,
                "name": name,
                "units": 0,
                "orders": 0,
                "sales": 0,
                "settlement_revenue": 0,
                "platform_fees": 0,
                "logistics": 0,
                "storage": 0,
                "acceptance": 0,
                "penalties": 0,
                "deductions": 0,
                "other_adjustments": 0,
                "ad_spend": 0,
                "fixed_cost": 0,
                "total_cost": 0,
                "profit": 0,
                "sales_cny": 0,
                "settlement_revenue_cny": 0,
                "platform_fees_cny": 0,
                "ad_spend_cny": 0,
                "fixed_cost_cny": 0,
                "total_cost_cny": 0,
                "cny_complete": True,
                "profit_cny": 0,
                "profit_complete": True,
                "profit_cny_complete": True,
                "settled_days": 0,
                "unsettled_days": 0,
                "sales_currency": row["sales_currency"],
                "ad_currency": row["sales_currency"],
                "profit_currency": row["sales_currency"],
            },
        )
        if row.get("source_status") == "unsettled":
            item["unsettled_days"] += 1
            item["profit_complete"] = False
            continue
        item["settled_days"] += 1
        item["orders"] += float(row.get("sale_units") or 0)
        for field in (
            "units",
            "sales",
            "settlement_revenue",
            "platform_fees",
            "logistics",
            "storage",
            "acceptance",
            "penalties",
            "deductions",
            "other_adjustments",
            "ad_spend",
            "fixed_cost",
            "total_cost",
            "profit",
        ):
            item[field] += float(row.get(field) or 0)
        rate = row.get("cny_rate")
        if rate is None:
            item["cny_complete"] = False
        else:
            for field in (
                "sales",
                "settlement_revenue",
                "platform_fees",
                "ad_spend",
                "fixed_cost",
                "total_cost",
            ):
                item[f"{field}_cny"] += float(row.get(field) or 0) * rate
        if row.get("profit") is None:
            item["profit_complete"] = False
            item["profit_cny_complete"] = False
        elif row.get("profit_cny") is None:
            item["profit_complete"] = False
            item["profit_cny_complete"] = False
        else:
            item["profit_cny"] += float(row["profit_cny"])

    rows = list(grouped.values())
    for row in rows:
        has_financial = row["settled_days"] > 0
        for field in (
            "units",
            "orders",
            "sales",
            "settlement_revenue",
            "platform_fees",
            "ad_spend",
            "fixed_cost",
            "total_cost",
            "profit",
        ):
            row[field] = round(row[field], 2) if has_financial else None
        for field in (
            "sales_cny",
            "settlement_revenue_cny",
            "platform_fees_cny",
            "ad_spend_cny",
            "fixed_cost_cny",
            "total_cost_cny",
        ):
            row[field] = (
                round(row[field], 2)
                if has_financial and row["cny_complete"]
                else None
            )
        row["unit_cost"] = (
            round(row["fixed_cost"] / row["units"], 2)
            if has_financial and row["units"] and row["fixed_cost"] is not None
            else None
        )
        row["profit_cny"] = (
            round(row["profit_cny"], 2)
            if has_financial and row["profit_cny_complete"]
            else None
        )
        row["profit_rate"] = (
            round(row["profit"] / row["sales"] * 100, 2)
            if row.get("profit") is not None and row.get("sales")
            else None
        )
        row["fee_comparison"] = (
            _fee_comparison(
                row["platform"], row, estimated_fees.get(int(row["sku_id"]))
            )
            if group_by == "sku" and row.get("sku_id") is not None and has_financial
            else {
                "status": "unavailable",
                "note": "请按SKU显示后查看费用差异",
                "parts": [],
            }
        )
        if not has_financial:
            row["source_status"] = "unsettled"
            row["cost_status"] = "unsettled"
        elif row["unsettled_days"] or not row["profit_complete"]:
            row["source_status"] = "partial"
            row["cost_status"] = "incomplete"
        else:
            row["source_status"] = "success"
            row["cost_status"] = "complete"
    all_rows = rows
    hidden_zero_sales_cost_rows = 0
    totals: dict[str, dict[str, Any]] = {}
    totals_cny: dict[str, Any] = {
        "currency": "CNY",
        "units": 0.0,
        "orders": 0.0,
        "sales": 0.0,
        "settlement_revenue": 0.0,
        "platform_fees": 0.0,
        "ad_spend": 0.0,
        "fixed_cost": 0.0,
        "total_cost": 0.0,
        "profit": 0.0,
        "profit_cny": 0.0,
        "cny_complete": True,
        "profit_cny_rows": 0,
        "profit_cny_complete": True,
        "hidden_zero_sales_cost_rows": 0,
    }
    for row in all_rows:
        if sales_only and not (row.get("units") and row["units"] > 0):
            if row["settled_days"] > 0 and (
                abs(float(row.get("ad_spend") or 0)) > 1e-9
                or abs(float(row.get("platform_fees") or 0)) > 1e-9
                or abs(float(row.get("fixed_cost") or 0)) > 1e-9
                or abs(float(row.get("total_cost") or 0)) > 1e-9
                or abs(float(row.get("profit") or 0)) > 1e-9
            ):
                hidden_zero_sales_cost_rows += 1
        currency = row["sales_currency"]
        bucket = totals.setdefault(
            currency,
            {
                "units": 0,
                "orders": 0,
                "sales": 0,
                "settlement_revenue": 0,
                "platform_fees": 0,
                "ad_spend": 0,
                "fixed_cost": 0,
                "total_cost": 0,
                "profit": 0,
                "profit_cny": 0,
                "profit_cny_rows": 0,
                "profit_cny_complete": True,
            },
        )
        for field in (
            "units",
            "orders",
            "sales",
            "settlement_revenue",
            "platform_fees",
            "ad_spend",
            "fixed_cost",
            "total_cost",
            "profit",
        ):
            bucket[field] += float(row.get(field) or 0)
        if row.get("profit_cny") is None:
            bucket["profit_cny_complete"] = False
        else:
            bucket["profit_cny"] += float(row["profit_cny"])
            bucket["profit_cny_rows"] += 1

        totals_cny["units"] += float(row.get("units") or 0)
        totals_cny["orders"] += float(row.get("orders") or 0)
        if row["settled_days"] > 0:
            if not row.get("cny_complete"):
                totals_cny["cny_complete"] = False
            else:
                for field in (
                    "sales",
                    "settlement_revenue",
                    "platform_fees",
                    "ad_spend",
                    "fixed_cost",
                    "total_cost",
                ):
                    totals_cny[field] += float(row.get(f"{field}_cny") or 0)
        if row.get("profit_cny") is None:
            totals_cny["profit_cny_complete"] = False
        else:
            totals_cny["profit"] += float(row["profit_cny"])
            totals_cny["profit_cny"] += float(row["profit_cny"])
            totals_cny["profit_cny_rows"] += 1
    totals_cny["hidden_zero_sales_cost_rows"] = hidden_zero_sales_cost_rows
    if sales_only:
        rows = [row for row in all_rows if row.get("units") and row["units"] > 0]
    for bucket in totals.values():
        for field in (
            "units",
            "orders",
            "sales",
            "settlement_revenue",
            "platform_fees",
            "ad_spend",
            "fixed_cost",
            "total_cost",
            "profit",
        ):
            bucket[field] = round(bucket[field], 2)
        bucket["profit_cny"] = (
            round(bucket["profit_cny"], 2) if bucket["profit_cny_rows"] else None
        )
    totals_cny["units"] = round(totals_cny["units"], 2)
    totals_cny["orders"] = round(totals_cny["orders"], 2)
    for field in (
        "sales",
        "settlement_revenue",
        "platform_fees",
        "ad_spend",
        "fixed_cost",
        "total_cost",
    ):
        totals_cny[field] = (
            round(totals_cny[field], 2)
            if (not all_rows or totals_cny["cny_complete"])
            else None
        )
    totals_cny["unit_cost"] = (
        round(totals_cny["fixed_cost"] / totals_cny["units"], 2)
        if totals_cny["units"] and totals_cny["fixed_cost"] is not None
        else None
    )
    totals_cny["profit_cny"] = (
        round(totals_cny["profit_cny"], 2) if totals_cny["profit_cny_rows"] else None
    )
    totals_cny["profit"] = totals_cny["profit_cny"]
    totals_cny["profit_rate"] = (
        round(totals_cny["profit_cny"] / totals_cny["sales"] * 100, 2)
        if totals_cny["profit_cny"] is not None and totals_cny["sales"]
        else None
    )
    return {
        "start": start,
        "end": end,
        "group_by": group_by,
        "basis": "financial",
        "sales_only": sales_only,
        "hidden_zero_sales_cost_rows": hidden_zero_sales_cost_rows,
        "supported_platforms": ["wb", "ozon"],
        "rows": rows,
        "totals_by_currency": totals,
        "totals_cny": totals_cny,
        "settled_rows": sum(1 for row in all_rows if row["source_status"] == "success"),
        "unsettled_rows": sum(1 for row in all_rows if row["source_status"] != "success"),
        "profit_amount_scope": "settled_only",
    }


def _list_skus(params: dict[str, list[str]]) -> list[dict]:
    platform = params.get("platform", [""])[0].lower()
    account_id = params.get("account_id", [""])[0].strip()
    operator_id = params.get("operator_id", ["all"])[0].strip().lower()
    search = params.get("search", [""])[0].strip()
    sql = """SELECT s.*,a.platform,a.name AS store_name,a.settlement_currency,
                    COALESCE(o.name,s.operator) AS operator_name,
                    COUNT(c.id) AS cost_item_count,
                    MAX(CASE WHEN c.category='commission' AND c.enabled=1 THEN c.amount END) AS commission_percent
             FROM skus s JOIN accounts a ON a.id=s.account_id
             LEFT JOIN operators o ON o.id=s.operator_id
             LEFT JOIN cost_items c ON c.sku_id=s.id AND c.enabled=1
             WHERE 1=1"""
    args: list[object] = []
    if platform:
        sql += " AND a.platform=?"
        args.append(platform)
    if account_id:
        if account_id.isdigit():
            sql += " AND s.account_id=?"
            args.append(int(account_id))
        else:
            sql += " AND 1=0"
    if operator_id == "unassigned":
        sql += " AND s.operator_id IS NULL"
    elif operator_id.isdigit():
        sql += " AND s.operator_id=?"
        args.append(int(operator_id))
    elif operator_id != "all":
        sql += " AND 1=0"
    if search:
        sql += " AND (s.platform_sku LIKE ? OR s.internal_sku LIKE ? OR s.name LIKE ? OR COALESCE(s.chinese_name,'') LIKE ?)"
        term = f"%{search}%"
        args.extend([term, term, term, term])
    sql += " GROUP BY s.id ORDER BY CASE a.platform WHEN 'ozon' THEN 1 WHEN 'wb' THEN 2 ELSE 3 END,s.id"
    with connect() as conn:
        items = rows_to_dicts(conn.execute(sql, args).fetchall())
        break_even = financial_break_even_map(conn, items)
    for item in items:
        item.update(break_even.get(int(item["id"]), {}))
    return items


def _list_costs(sku_id: int) -> dict:
    with connect() as conn:
        sku = conn.execute(
            """SELECT s.*,a.platform,a.name AS store_name,a.settlement_currency
               FROM skus s JOIN accounts a ON a.id=s.account_id WHERE s.id=?""",
            (sku_id,),
        ).fetchone()
        if not sku:
            raise ApiError(404, "SKU不存在")
        items = rows_to_dicts(
            conn.execute(
                "SELECT * FROM cost_items WHERE sku_id=? ORDER BY enabled DESC,id",
                (sku_id,),
            ).fetchall()
        )
        inherited_items = rows_to_dicts(
            conn.execute(
                """SELECT c.* FROM account_cost_items c
                   JOIN skus s ON s.account_id=c.account_id
                   WHERE s.id=? ORDER BY c.enabled DESC,c.id""",
                (sku_id,),
            ).fetchall()
        )
        bindings = rows_to_dicts(
            conn.execute(
                "SELECT * FROM ad_bindings WHERE sku_id=? ORDER BY id",
                (sku_id,),
            ).fetchall()
        )
    for item in items:
        item["source_scope"] = "sku"
    for item in inherited_items:
        item["source_scope"] = "store"
    return {
        "sku": dict(sku),
        "items": items,
        "inherited_items": inherited_items,
        "ad_bindings": bindings,
    }


def _list_account_costs(account_id: int) -> dict:
    with connect() as conn:
        account = conn.execute(
            "SELECT * FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        if not account:
            raise ApiError(404, "店铺不存在")
        items = rows_to_dicts(
            conn.execute(
                """SELECT * FROM account_cost_items
                   WHERE account_id=? ORDER BY enabled DESC,id""",
                (account_id,),
            ).fetchall()
        )
        sku_count = int(
            conn.execute(
                "SELECT COUNT(*) AS count FROM skus WHERE account_id=?", (account_id,)
            ).fetchone()["count"]
        )
    for item in items:
        item["source_scope"] = "store"
    return {"account": dict(account), "items": items, "sku_count": sku_count}


def _standard_cost_values(body: dict) -> dict[str, object]:
    values: dict[str, object] = {}
    fixed_fields = {
        "purchase": ("purchase_amount", "purchase_currency"),
        "freight": ("freight_amount", "freight_currency"),
        "last_mile": ("last_mile_amount", "last_mile_currency"),
    }
    for key, (amount_key, currency_key) in fixed_fields.items():
        if body.get(amount_key) not in (None, ""):
            values[key] = {
                "amount": body[amount_key],
                "currency": body.get(currency_key),
            }
    percentage_fields = {
        "order_fee": "order_fee_pct",
        "pickup_return_service": "pickup_return_pct",
        "returns": "returns_pct",
        "tariff": "tariff_pct",
        "commission": "commission_pct",
        "storage": "storage_pct",
        "acceptance": "acceptance_pct",
        "penalty": "penalty_pct",
        "other_platform_service": "other_platform_service_pct",
    }
    for key, field in percentage_fields.items():
        if body.get(field) not in (None, ""):
            values[key] = body[field]
    return values


def _list_rates() -> list[dict]:
    with connect() as conn:
        return rows_to_dicts(
            conn.execute(
                "SELECT * FROM exchange_rates ORDER BY effective_from DESC,id DESC"
            ).fetchall()
        )


def _list_sync_runs(limit: int = 30) -> list[dict]:
    with connect() as conn:
        rows = rows_to_dicts(
            conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        )
    for row in rows:
        try:
            row["details"] = json.loads(row.pop("details_json") or "{}")
        except json.JSONDecodeError:
            row["details"] = {}
    return rows


def _settings() -> dict:
    with connect() as conn:
        rows = conn.execute("SELECT key,value_json FROM settings").fetchall()
    return {row["key"]: json.loads(row["value_json"]) for row in rows}


def _accounts() -> list[dict]:
    with connect() as conn:
        rows = rows_to_dicts(
            conn.execute(
                """SELECT id,platform,name,settlement_currency,identity_expected,
                          enabled,ads_supported,created_at,
                          CASE WHEN credential_ref IS NOT NULL AND credential_ref<>'' THEN 1 ELSE 0 END AS api_configured
                   FROM accounts ORDER BY id"""
            ).fetchall()
        )
    return rows


def _create_account(body: dict) -> dict:
    platform = str(body.get("platform") or "").lower().strip()
    name = str(body.get("name") or "").strip()
    if platform not in {"ozon", "wb", "kaspi"}:
        raise ApiError(400, "请选择Ozon、Wildberries或Kaspi")
    if not name:
        raise ApiError(400, "店铺名称不能为空")
    default_currency = "KZT" if platform == "kaspi" else "RUB"
    currency = str(body.get("settlement_currency") or default_currency).upper()
    if currency not in {"RUB", "KZT", "CNY", "USD"}:
        raise ApiError(400, "不支持的结算币种")
    provisioned = provision_credentials(platform, {**body, "store_name": name})
    reference = provisioned["credential_ref"]
    identity = str(provisioned.get("identity") or "").strip()
    try:
        with transaction() as conn:
            cursor = conn.execute(
                """INSERT INTO accounts
                   (platform,name,settlement_currency,identity_expected,credential_ref,ads_supported)
                   VALUES(?,?,?,?,?,?)""",
                (
                    platform,
                    name,
                    currency,
                    identity if platform in {"ozon", "wb"} else None,
                    reference,
                    1 if provisioned.get("ads_supported") else 0,
                ),
            )
            account_id = int(cursor.lastrowid)
    except Exception:
        remove_credential(reference)
        raise
    return {
        "id": account_id,
        "platform": platform,
        "name": name,
        "identity": identity or None,
        "ads_supported": bool(provisioned.get("ads_supported")),
    }


def _update_ozon_performance(account_id: int, body: dict) -> dict:
    with connect() as conn:
        account = conn.execute(
            "SELECT id,platform,name,credential_ref FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
    if not account:
        raise ApiError(404, "店铺不存在")
    if account["platform"] != "ozon":
        raise ApiError(400, "只有Ozon店铺需要配置Performance API")
    client_id = str(body.get("performance_client_id") or "").strip()
    client_secret = str(body.get("performance_client_secret") or "").strip()
    if not client_id or not client_secret:
        raise ApiError(400, "Performance Client ID 和 Client Secret 必须同时填写")
    provision_ozon_performance_credentials(
        account["credential_ref"],
        {
            "performance_client_id": client_id,
            "performance_client_secret": client_secret,
        },
    )
    with transaction() as conn:
        conn.execute("UPDATE accounts SET ads_supported=1 WHERE id=?", (account_id,))
    return {"id": account_id, "name": account["name"], "ads_supported": True}


def _operators() -> list[dict]:
    with connect() as conn:
        return rows_to_dicts(
            conn.execute(
                """SELECT o.*,COUNT(s.id) AS sku_count,
                          SUM(CASE WHEN s.managed=1 THEN 1 ELSE 0 END) AS managed_sku_count
                   FROM operators o LEFT JOIN skus s ON s.operator_id=o.id
                   GROUP BY o.id ORDER BY o.enabled DESC,o.name"""
            ).fetchall()
        )


def _catalog_runs(limit: int = 30) -> list[dict]:
    with connect() as conn:
        rows = rows_to_dicts(
            conn.execute(
                """SELECT r.*,a.name AS store_name FROM catalog_sync_runs r
                   LEFT JOIN accounts a ON a.id=r.account_id ORDER BY r.id DESC LIMIT ?""",
                (max(1, min(limit, 200)),),
            ).fetchall()
        )
    for row in rows:
        try:
            row["details"] = json.loads(row.pop("details_json") or "{}")
        except json.JSONDecodeError:
            row["details"] = {}
    return rows


class Handler(BaseHTTPRequestHandler):
    server_version = "QuanJuDaERP/0.4"

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"[ERP] {self.address_string()} {fmt % args}")

    def _json(self, data: object, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ApiError(413, "请求内容过大")
        try:
            value = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "JSON格式错误")
        if not isinstance(value, dict):
            raise ApiError(400, "请求体必须是JSON对象")
        return value

    def _handle_error(self, exc: Exception) -> None:
        if isinstance(exc, ApiError):
            self._json({"ok": False, "error": exc.message}, exc.status)
        elif isinstance(exc, (ValueError, sqlite3.IntegrityError)):
            self._json({"ok": False, "error": str(exc)}, 400)
        else:
            self._json({"ok": False, "error": str(exc)}, 500)

    def do_GET(self) -> None:
        try:
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            path = parsed.path
            if path == "/api/health":
                self._json({"ok": True, "version": "0.4.0", "name": "全聚达ERP"})
            elif path == "/api/bootstrap":
                with connect() as conn:
                    pending_cs = int(
                        conn.execute(
                            "SELECT COUNT(*) AS c FROM customer_interactions WHERE status='pending_review'"
                        ).fetchone()["c"]
                    )
                self._json(
                    {
                        "ok": True,
                        "accounts": _accounts(),
                        "settings": _settings(),
                        "rates": _list_rates(),
                        "operators": _operators(),
                        "schedule_status": schedule_status(),
                        "financial_schedule_status": financial_schedule_status(),
                        "catalog_schedule_status": catalog_schedule_status(),
                        "pending_interactions_count": pending_cs,
                    }
                )
            elif path == "/api/interactions":
                self._json({"ok": True, **list_interactions(params)})
            elif path == "/api/interactions/config":
                self._json({"ok": True, **interactions_config_payload()})
            elif path == "/api/dashboard":
                self._json({"ok": True, **_dashboard(params)})
            elif path == "/api/skus":
                self._json({"ok": True, "items": _list_skus(params)})
            elif path == "/api/wb-commission-status":
                self._json({"ok": True, **tariff_status()})
            elif path == "/api/operators":
                self._json({"ok": True, "items": _operators()})
            elif path == "/api/catalog-sync-runs":
                self._json({"ok": True, "items": _catalog_runs(int(params.get("limit", ["30"])[0]))})
            elif match := re.fullmatch(r"/api/skus/(\d+)/costs", path):
                self._json({"ok": True, **_list_costs(int(match.group(1)))})
            elif match := re.fullmatch(r"/api/skus/(\d+)/cost-preview", path):
                sku_id = int(match.group(1))
                day = params.get("date", [(date.today() - timedelta(days=1)).isoformat()])[0]
                sale_price = float(params.get("sale_price", ["0"])[0])
                with connect() as conn:
                    result = calculate_unit_cost(conn, sku_id, day, sale_price)
                self._json({"ok": True, **result})
            elif match := re.fullmatch(r"/api/accounts/(\d+)/costs", path):
                self._json({"ok": True, **_list_account_costs(int(match.group(1)))})
            elif path == "/api/rates":
                self._json({"ok": True, "items": _list_rates()})
            elif path == "/api/sync-runs":
                self._json(
                    {"ok": True, "items": _list_sync_runs(int(params.get("limit", ["30"])[0]))}
                )
            else:
                self._static(path)
        except Exception as exc:
            self._handle_error(exc)

    def do_POST(self) -> None:
        try:
            path = urlparse(self.path).path
            body = self._body()
            if path == "/api/skus":
                required = ["account_id", "platform_sku", "name"]
                if any(not body.get(key) for key in required):
                    raise ApiError(400, "缺少店铺、平台SKU或商品名称")
                with transaction() as conn:
                    cursor = conn.execute(
                        """INSERT INTO skus
                           (account_id,internal_sku,platform_sku,external_id,name,chinese_name,operator,operator_id,managed,
                            effective_from,effective_to,weight_kg,volume_m3,fulfillment_model,note)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            int(body["account_id"]),
                            body.get("internal_sku") or body["platform_sku"],
                            body["platform_sku"],
                            body.get("external_id"),
                            body["name"],
                            body.get("chinese_name"),
                            body.get("operator"),
                            body.get("operator_id"),
                            1 if body.get("managed", True) else 0,
                            body.get("effective_from"),
                            body.get("effective_to"),
                            body.get("weight_kg"),
                            body.get("volume_m3"),
                            str(body.get("fulfillment_model") or "").upper() or None,
                            body.get("note"),
                        ),
                    )
                    sku_id = cursor.lastrowid
                self._json({"ok": True, "id": sku_id}, 201)
            elif path == "/api/accounts":
                self._json({"ok": True, **_create_account(body)}, 201)
            elif match := re.fullmatch(r"/api/accounts/(\d+)/performance", path):
                self._json(
                    {"ok": True, **_update_ozon_performance(int(match.group(1)), body)}
                )
            elif path == "/api/operators":
                name = str(body.get("name") or "").strip()
                if not name:
                    raise ApiError(400, "运营姓名不能为空")
                if name in RESERVED_OPERATOR_NAMES:
                    raise ApiError(400, f"“{name}”是系统筛选项，不能作为运营姓名")
                with transaction() as conn:
                    cursor = conn.execute(
                        "INSERT INTO operators(name,color,note) VALUES(?,?,?)",
                        (name, body.get("color"), body.get("note")),
                    )
                self._json({"ok": True, "id": cursor.lastrowid}, 201)
            elif path == "/api/catalog-sync":
                account_id = int(body.get("account_id") or 0)
                if not account_id:
                    raise ApiError(400, "请选择店铺")
                thread = start_catalog_sync(account_id)
                self._json({"ok": True, "status": "started", "thread": thread.name}, 202)
            elif match := re.fullmatch(r"/api/skus/(\d+)/costs", path):
                sku_id = int(match.group(1))
                required = ["category", "label", "amount", "currency", "effective_from"]
                if any(body.get(key) in (None, "") for key in required):
                    raise ApiError(400, "成本项缺少必填字段")
                with transaction() as conn:
                    cost_id, created = overwrite_cost_item(
                        conn,
                        table="cost_items",
                        owner_column="sku_id",
                        owner_id=sku_id,
                        item={
                            "category": body["category"],
                            "label": body["label"],
                            "amount": float(body["amount"]),
                            "currency": body["currency"].upper(),
                            "allocation_method": body.get("allocation_method", "per_unit"),
                            "basis_quantity": body.get("basis_quantity"),
                            "exchange_rate_override": body.get("exchange_rate_override"),
                            "enabled": 1 if body.get("enabled", True) else 0,
                            "effective_from": body["effective_from"],
                            "effective_to": body.get("effective_to"),
                            "note": body.get("note"),
                        },
                    )
                self._json({"ok": True, "id": cost_id, "created": created}, 201 if created else 200)
            elif match := re.fullmatch(r"/api/accounts/(\d+)/costs", path):
                account_id = int(match.group(1))
                required = ["category", "label", "amount", "currency", "effective_from"]
                if any(body.get(key) in (None, "") for key in required):
                    raise ApiError(400, "成本项缺少必填字段")
                with transaction() as conn:
                    if not conn.execute(
                        "SELECT 1 FROM accounts WHERE id=?", (account_id,)
                    ).fetchone():
                        raise ApiError(404, "店铺不存在")
                    cost_id, created = overwrite_cost_item(
                        conn,
                        table="account_cost_items",
                        owner_column="account_id",
                        owner_id=account_id,
                        item={
                            "category": body["category"],
                            "label": body["label"],
                            "amount": float(body["amount"]),
                            "currency": body["currency"].upper(),
                            "allocation_method": body.get("allocation_method", "per_unit"),
                            "basis_quantity": body.get("basis_quantity"),
                            "exchange_rate_override": body.get("exchange_rate_override"),
                            "enabled": 1 if body.get("enabled", True) else 0,
                            "effective_from": body["effective_from"],
                            "effective_to": body.get("effective_to"),
                            "note": body.get("note"),
                        },
                    )
                self._json({"ok": True, "id": cost_id, "created": created}, 201 if created else 200)
            elif match := re.fullmatch(r"/api/skus/(\d+)/standard-costs", path):
                effective_from = str(body.get("effective_from") or "").strip()
                if not effective_from:
                    raise ApiError(400, "请选择生效日期")
                values = _standard_cost_values(body)
                with transaction() as conn:
                    result = save_standard_costs(
                        conn, int(match.group(1)), values, effective_from
                    )
                self._json({"ok": True, **result}, 201)
            elif match := re.fullmatch(r"/api/accounts/(\d+)/standard-costs", path):
                effective_from = str(body.get("effective_from") or "").strip()
                if not effective_from:
                    raise ApiError(400, "请选择生效日期")
                values = _standard_cost_values(body)
                with transaction() as conn:
                    result = save_account_standard_costs(
                        conn, int(match.group(1)), values, effective_from
                    )
                self._json({"ok": True, **result}, 201)
            elif path == "/api/rates":
                required = ["base_currency", "quote_currency", "rate", "effective_from"]
                if any(body.get(key) in (None, "") for key in required):
                    raise ApiError(400, "汇率缺少必填字段")
                base = body["base_currency"].upper()
                quote = body["quote_currency"].upper()
                rate_value = float(body["rate"])
                effective_from = body["effective_from"]
                with transaction() as conn:
                    cursor = conn.execute(
                        """INSERT INTO exchange_rates
                           (base_currency,quote_currency,rate,effective_from,effective_to,source,locked,note)
                           VALUES(?,?,?,?,?,?,?,?)
                           ON CONFLICT(base_currency,quote_currency,effective_from) DO UPDATE SET
                             rate=excluded.rate,
                             effective_to=excluded.effective_to,
                             source=excluded.source,
                             locked=excluded.locked,
                             note=excluded.note""",
                        (
                            base,
                            quote,
                            rate_value,
                            effective_from,
                            body.get("effective_to"),
                            body.get("source", "manual"),
                            1 if body.get("locked", True) else 0,
                            body.get("note"),
                        ),
                    )
                    row = conn.execute(
                        """SELECT id FROM exchange_rates
                           WHERE base_currency=? AND quote_currency=? AND effective_from=?""",
                        (base, quote, effective_from),
                    ).fetchone()
                    rate_id = int(row["id"]) if row else int(cursor.lastrowid)
                self._json({"ok": True, "id": rate_id}, 201)
            elif path == "/api/rates/sync":
                spread_raw = body.get("spread_percent")
                spread = None if spread_raw in (None, "") else float(spread_raw)
                provider = body.get("provider") or None
                target_date = body.get("effective_from") or body.get("date") or None
                recalc = body.get("recalculate", True)
                overwrite_manual = bool(body.get("overwrite_manual", False))
                result = sync_latest_rates(
                    target_date=target_date,
                    spread_percent=spread,
                    provider=provider,
                    recalculate=bool(recalc),
                    overwrite_manual=overwrite_manual,
                )
                self._json({"ok": True, **result})
            elif path == "/api/recalculate":
                start = body.get("start")
                end = body.get("end") or start
                if not start:
                    raise ApiError(400, "缺少开始日期")
                with transaction() as conn:
                    result = recalculate_range(conn, start, end, body.get("platform"))
                self._json({"ok": True, **result})
            elif path == "/api/sync":
                start = body.get("start")
                end = body.get("end") or start
                platforms = body.get("platforms") or []
                if not start:
                    raise ApiError(400, "缺少同步日期")
                thread = start_background_sync(
                    start, end, platforms, force_refresh=body.get("force_refresh", False)
                )
                self._json({"ok": True, "status": "started", "thread": thread.name}, 202)
            elif path == "/api/financial-sync":
                start = body.get("start")
                end = body.get("end") or start
                if not start:
                    raise ApiError(400, "缺少财务报告开始日期")
                thread = start_background_financial_sync(
                    start,
                    end,
                    auto_calibrate_costs=True,
                    force_refresh=body.get("force_refresh", False),
                )
                self._json({"ok": True, "status": "started", "thread": thread.name}, 202)
            elif path == "/api/interactions/sync":
                raw_ids = body.get("account_ids")
                account_ids = (
                    [int(x) for x in raw_ids if str(x).isdigit()]
                    if isinstance(raw_ids, list)
                    else None
                )
                if body.get("wait"):
                    result = sync_customer_interactions(account_ids=account_ids)
                    self._json({"ok": True, **result})
                else:
                    thread = start_background_interaction_sync(account_ids=account_ids)
                    self._json({"ok": True, "status": "started", "thread": thread.name}, 202)
            elif path == "/api/interactions/translate-missing":
                result = translate_missing_interactions(
                    limit=int(body.get("limit") or 80)
                )
                self._json({"ok": True, **result})
            elif match := re.fullmatch(r"/api/interactions/(\d+)/reply", path):
                result = manual_reply_interaction(
                    int(match.group(1)),
                    str(body.get("reply_text") or ""),
                    reply_zh=str(body.get("reply_zh") or "").strip() or None,
                )
                self._json({"ok": True, **result})
            elif match := re.fullmatch(r"/api/interactions/(\d+)/translate", path):
                result = translate_reply_to_russian(
                    int(match.group(1)), str(body.get("zh_text") or "")
                )
                self._json({"ok": True, **result})
            elif match := re.fullmatch(r"/api/interactions/(\d+)/translate-zh", path):
                raw_reply = body.get("reply_text")
                result = translate_interaction_to_zh(
                    int(match.group(1)),
                    reply_ru=None if raw_reply is None else str(raw_reply),
                )
                self._json({"ok": True, **result})
            elif match := re.fullmatch(r"/api/interactions/(\d+)/ignore", path):
                result = ignore_interaction(int(match.group(1)))
                self._json({"ok": True, **result})
            else:
                raise ApiError(404, "接口不存在")
        except Exception as exc:
            self._handle_error(exc)

    def do_PATCH(self) -> None:
        try:
            path = urlparse(self.path).path
            body = self._body()
            if match := re.fullmatch(r"/api/skus/(\d+)", path):
                allowed = {
                    "internal_sku",
                    "platform_sku",
                    "external_id",
                    "name",
                    "chinese_name",
                    "operator",
                    "operator_id",
                    "managed",
                    "effective_from",
                    "effective_to",
                    "weight_kg",
                    "volume_m3",
                    "fulfillment_model",
                    "note",
                }
                updates = {key: value for key, value in body.items() if key in allowed}
                if not updates:
                    raise ApiError(400, "没有可更新字段")
                if "managed" in updates:
                    updates["managed"] = 1 if updates["managed"] else 0
                if "fulfillment_model" in updates:
                    updates["fulfillment_model"] = (
                        str(updates["fulfillment_model"] or "").upper() or None
                    )
                    if updates["fulfillment_model"] not in {None, "FBS", "FBW"}:
                        raise ApiError(400, "WB发货方式只能选择FBS或FBW")
                if "operator_id" in updates:
                    updates["operator_id"] = int(updates["operator_id"]) if updates["operator_id"] else None
                    if updates["operator_id"]:
                        with connect() as conn:
                            operator = conn.execute("SELECT name FROM operators WHERE id=?", (updates["operator_id"],)).fetchone()
                        if not operator:
                            raise ApiError(400, "运营不存在")
                        updates["operator"] = operator["name"]
                fields = ",".join(f"{key}=?" for key in updates)
                commission_result = None
                with transaction() as conn:
                    sku_before = conn.execute(
                        """SELECT s.id,a.platform FROM skus s
                             JOIN accounts a ON a.id=s.account_id WHERE s.id=?""",
                        (int(match.group(1)),),
                    ).fetchone()
                    if not sku_before:
                        raise ApiError(404, "SKU不存在")
                    if "fulfillment_model" in updates and sku_before["platform"] != "wb":
                        updates["fulfillment_model"] = None
                    cursor = conn.execute(
                        f"UPDATE skus SET {fields},updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        [*updates.values(), int(match.group(1))],
                    )
                    if cursor.rowcount == 0:
                        raise ApiError(404, "SKU不存在")
                    if "fulfillment_model" in updates and sku_before["platform"] == "wb":
                        commission_result = apply_sku_commission(
                            conn,
                            int(match.group(1)),
                            effective_from=date.today().isoformat(),
                            recalculate=True,
                        )
                self._json({"ok": True, "commission": commission_result})
            elif match := re.fullmatch(r"/api/operators/(\d+)", path):
                allowed = {"name", "enabled", "color", "note"}
                updates = {key: value for key, value in body.items() if key in allowed}
                if not updates:
                    raise ApiError(400, "没有可更新字段")
                if "enabled" in updates:
                    updates["enabled"] = 1 if updates["enabled"] else 0
                fields = ",".join(f"{key}=?" for key in updates)
                with transaction() as conn:
                    old = conn.execute("SELECT name FROM operators WHERE id=?", (int(match.group(1)),)).fetchone()
                    if not old:
                        raise ApiError(404, "运营不存在")
                    conn.execute(
                        f"UPDATE operators SET {fields},updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        [*updates.values(), int(match.group(1))],
                    )
                    if "name" in updates:
                        conn.execute("UPDATE skus SET operator=? WHERE operator_id=?", (updates["name"], int(match.group(1))))
                self._json({"ok": True})
            elif match := re.fullmatch(r"/api/costs/(\d+)", path):
                allowed = {
                    "category",
                    "label",
                    "amount",
                    "currency",
                    "allocation_method",
                    "basis_quantity",
                    "exchange_rate_override",
                    "enabled",
                    "effective_from",
                    "effective_to",
                    "note",
                }
                updates = {key: value for key, value in body.items() if key in allowed}
                if "enabled" in updates:
                    updates["enabled"] = 1 if updates["enabled"] else 0
                if "currency" in updates and updates["currency"]:
                    updates["currency"] = str(updates["currency"]).upper()
                if not updates:
                    raise ApiError(400, "没有可更新字段")
                fields = ",".join(f"{key}=?" for key in updates)
                with transaction() as conn:
                    cursor = conn.execute(
                        f"UPDATE cost_items SET {fields},updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        [*updates.values(), int(match.group(1))],
                    )
                    if cursor.rowcount == 0:
                        raise ApiError(404, "成本项不存在")
                self._json({"ok": True})
            elif match := re.fullmatch(r"/api/account-costs/(\d+)", path):
                allowed = {
                    "category",
                    "label",
                    "amount",
                    "currency",
                    "allocation_method",
                    "basis_quantity",
                    "exchange_rate_override",
                    "enabled",
                    "effective_from",
                    "effective_to",
                    "note",
                }
                updates = {key: value for key, value in body.items() if key in allowed}
                if "enabled" in updates:
                    updates["enabled"] = 1 if updates["enabled"] else 0
                if "currency" in updates and updates["currency"]:
                    updates["currency"] = str(updates["currency"]).upper()
                if not updates:
                    raise ApiError(400, "没有可更新字段")
                fields = ",".join(f"{key}=?" for key in updates)
                with transaction() as conn:
                    cursor = conn.execute(
                        f"UPDATE account_cost_items SET {fields},updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        [*updates.values(), int(match.group(1))],
                    )
                    if cursor.rowcount == 0:
                        raise ApiError(404, "店铺成本项不存在")
                self._json({"ok": True})
            elif path == "/api/interactions/config":
                save_cs_config(body, gemini_api_key=body.get("gemini_api_key"))
                self._json({"ok": True, **interactions_config_payload()})
            elif path == "/api/settings":
                if "schedule" in body:
                    if not isinstance(body["schedule"], dict):
                        raise ApiError(400, "自动更新设置格式不正确")
                    schedule_status(body["schedule"])
                if "financial_schedule" in body:
                    if not isinstance(body["financial_schedule"], dict):
                        raise ApiError(400, "财务自动更新设置格式不正确")
                    financial_schedule_status(body["financial_schedule"])
                if "exchange_rate_sync" in body:
                    body["exchange_rate_sync"] = validate_rate_sync_settings(
                        body["exchange_rate_sync"]
                    )
                with transaction() as conn:
                    for key, value in body.items():
                        conn.execute(
                            """INSERT INTO settings(key,value_json,updated_at)
                               VALUES(?,?,CURRENT_TIMESTAMP)
                               ON CONFLICT(key) DO UPDATE SET
                               value_json=excluded.value_json,updated_at=CURRENT_TIMESTAMP""",
                            (key, json.dumps(value, ensure_ascii=False)),
                        )
                self._json({"ok": True})
            else:
                raise ApiError(404, "接口不存在")
        except Exception as exc:
            self._handle_error(exc)

    def _static(self, path: str) -> None:
        relative = "index.html" if path in {"", "/"} else path.lstrip("/")
        target = (STATIC_DIR / relative).resolve()
        if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
            raise ApiError(403, "禁止访问")
        if not target.exists() or not target.is_file():
            target = STATIC_DIR / "index.html"
        raw = target.read_bytes()
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)


def main() -> None:
    parser = argparse.ArgumentParser(description="全聚达ERP")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()
    init_db()
    with transaction() as conn:
        recalculate_range(conn, "2026-10-13", "2026-10-13")
    start_scheduler()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"全聚达ERP running at http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
