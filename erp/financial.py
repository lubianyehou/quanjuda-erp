from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zlib
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .costs import cost_category_group, exchange_rate
from .credentials import POWERSHELL, resolve_credential_path
from .db import APP_ROOT, auto_enable_managed_on_sale, connect, transaction
from .fetch_cache import save_fetch_snapshot
from .runtime import TEMP_ROOT, collector_environment, prepare_runtime_environment


FINANCIAL_COST_GROUPS = {"purchase", "freight", "outbound_fee", "tariff"}


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _day(value: Any) -> str:
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 else text


def _date_strings(start: str, end: str) -> list[str]:
    first = date.fromisoformat(start)
    last = date.fromisoformat(end)
    if last < first:
        raise ValueError("财务报告结束日期不能早于开始日期")
    return [
        (first + timedelta(days=offset)).isoformat()
        for offset in range((last - first).days + 1)
    ]


def _encode_cache_rows(rows: list[dict[str, Any]]) -> bytes:
    raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return zlib.compress(raw, level=6)


def _decode_cache_rows(payload: bytes) -> list[dict[str, Any]]:
    data = json.loads(zlib.decompress(payload).decode("utf-8"))
    if not isinstance(data, list):
        raise ValueError("本地财务缓存格式不正确")
    return data


def cache_wb_financial_rows(
    account_id: int,
    rows: list[dict[str, Any]],
    start: str,
    end: str,
) -> dict[str, int]:
    """Persist full WB API rows by day, including empty days, for deterministic reuse."""
    snapshot_id = save_fetch_snapshot(
        account_id,
        "wb_financial",
        start,
        end,
        {"rows": rows},
        row_count=len(rows),
    )
    days = _date_strings(start, end)
    grouped: dict[str, list[dict[str, Any]]] = {day: [] for day in days}
    for row in rows:
        day = _day(row.get("rrDate") or row.get("rr_dt"))
        if day in grouped:
            grouped[day].append(row)
    with transaction() as conn:
        for day in days:
            payload = _encode_cache_rows(grouped[day])
            conn.execute(
                """INSERT INTO api_fetch_cache_days
                   (account_id,dataset,cache_date,payload_blob,row_count,source_start,source_end)
                   VALUES(?,'wb_financial',?,?,?,?,?)
                   ON CONFLICT(account_id,dataset,cache_date) DO UPDATE SET
                     payload_blob=excluded.payload_blob,row_count=excluded.row_count,
                     source_start=excluded.source_start,source_end=excluded.source_end,
                     fetched_at=CURRENT_TIMESTAMP""",
                (account_id, day, payload, len(grouped[day]), start, end),
            )
    return {
        "snapshot_id": snapshot_id,
        "cached_days": len(days),
        "cached_rows": sum(len(items) for items in grouped.values()),
    }


def _load_wb_financial_cache(
    account_id: int, start: str, end: str
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    days = _date_strings(start, end)
    with connect() as conn:
        stored = {
            row["cache_date"]: row
            for row in conn.execute(
                """SELECT cache_date,payload_blob FROM api_fetch_cache_days
                   WHERE account_id=? AND dataset='wb_financial'
                     AND cache_date BETWEEN ? AND ?""",
                (account_id, start, end),
            )
        }
    rows: list[dict[str, Any]] = []
    cached_days: list[str] = []
    missing_days: list[str] = []
    for day in days:
        item = stored.get(day)
        if not item:
            missing_days.append(day)
            continue
        rows.extend(_decode_cache_rows(item["payload_blob"]))
        cached_days.append(day)
    return rows, cached_days, missing_days


def _day_ranges(days: list[str], max_days: int = 15) -> list[tuple[str, str]]:
    if not days:
        return []
    ordered = sorted(date.fromisoformat(day) for day in set(days))
    ranges: list[tuple[str, str]] = []
    start = previous = ordered[0]
    for current in ordered[1:]:
        contiguous = current == previous + timedelta(days=1)
        within_limit = (current - start).days < max_days
        if not contiguous or not within_limit:
            ranges.append((start.isoformat(), previous.isoformat()))
            start = current
        previous = current
    ranges.append((start.isoformat(), previous.isoformat()))
    return ranges


def normalize_wb_financial_row(row: dict[str, Any]) -> dict[str, Any]:
    """Reduce one WB financial-detail row to auditable signed fields."""

    operation = str(row.get("sellerOperName") or "").strip()
    doc_type = str(row.get("docTypeName") or "").strip()
    quantity = _number(row.get("quantity"))
    is_sale = operation in {"Продажа", "销售"} and doc_type in {"Продажа", "销售"}
    is_return = operation in {"Возврат", "退货"} and doc_type in {"Возврат", "退货"}
    sign = -1.0 if is_return else 1.0
    retail_with_discount = _number(
        row.get("retailPriceWithDisc") or row.get("retailPriceWithdisc")
    )
    gross_sales = (
        retail_with_discount * quantity
        if retail_with_discount > 0 and quantity > 0
        else _number(row.get("retailAmount"))
    )
    settlement = _number(row.get("forPay")) * sign
    sales_base = _number(row.get("retailAmount")) * sign
    return {
        "rrd_id": str(row.get("rrdId") or row.get("rrd_id") or "").strip(),
        "rr_date": _day(row.get("rrDate") or row.get("rr_dt")),
        "vendor_code": str(row.get("vendorCode") or "").strip(),
        "nm_id": str(row.get("nmId") or "").strip(),
        "operation": operation,
        "doc_type": doc_type,
        "currency": str(row.get("currency") or "RUB").upper(),
        "sale_units": quantity if is_sale else 0.0,
        "return_units": quantity if is_return else 0.0,
        "settlement_revenue": settlement,
        "sales_base": sales_base,
        "gross_sales": gross_sales * sign if is_sale or is_return else 0.0,
        "logistics": _number(row.get("deliveryService")),
        "storage": _number(row.get("paidStorage")),
        "acceptance": _number(row.get("paidAcceptance")),
        "penalties": _number(row.get("penalty")),
        "deductions": _number(row.get("deduction")),
        "other_adjustments": _number(row.get("additionalPayment")),
    }


def _effective_financial_costs(
    conn: sqlite3.Connection, sku_id: int, day: str
) -> tuple[sqlite3.Row, list[sqlite3.Row]]:
    sku = conn.execute(
        """SELECT s.*,a.settlement_currency FROM skus s
           JOIN accounts a ON a.id=s.account_id WHERE s.id=?""",
        (sku_id,),
    ).fetchone()
    if not sku:
        raise ValueError("SKU不存在")
    sku_items = conn.execute(
        """SELECT * FROM cost_items WHERE sku_id=? AND enabled=1
           AND effective_from<=? AND (effective_to IS NULL OR effective_to>=?) ORDER BY id""",
        (sku_id, day, day),
    ).fetchall()
    account_items = conn.execute(
        """SELECT * FROM account_cost_items WHERE account_id=? AND enabled=1
           AND effective_from<=? AND (effective_to IS NULL OR effective_to>=?) ORDER BY id""",
        (sku["account_id"], day, day),
    ).fetchall()
    sku_groups = {cost_category_group(item["category"]) for item in sku_items}
    effective = [
        item
        for item in account_items
        if cost_category_group(item["category"]) not in sku_groups
    ] + list(sku_items)
    return sku, [
        item for item in effective if cost_category_group(item["category"]) in FINANCIAL_COST_GROUPS
    ]


def calculate_financial_internal_cost(
    conn: sqlite3.Connection,
    sku_id: int,
    day: str,
    realized_units: float,
    sales: float,
) -> dict[str, Any]:
    """Calculate only costs not already represented in WB settlement details."""

    sku, items = _effective_financial_costs(conn, sku_id, day)
    target = str(sku["settlement_currency"]).upper()
    groups = {cost_category_group(item["category"]) for item in items}
    errors: list[str] = []
    if abs(realized_units) > 1e-9:
        if "purchase" not in groups:
            errors.append("缺少进货价")
        if "freight" not in groups:
            errors.append("缺少头程运费")
    lines: list[dict[str, Any]] = []
    total = 0.0
    for item in items:
        group = cost_category_group(item["category"])
        amount = _number(item["amount"])
        method = item["allocation_method"]
        try:
            if method == "percentage_of_sale":
                converted_total = sales * amount / 100.0
                rate = 1.0
            else:
                native_unit = amount
                if method == "per_kg":
                    if sku["weight_kg"] is None:
                        raise ValueError(f"{item['label']}需要先设置SKU重量")
                    native_unit *= float(sku["weight_kg"])
                elif method == "per_m3":
                    if sku["volume_m3"] is None:
                        raise ValueError(f"{item['label']}需要先设置SKU体积")
                    native_unit *= float(sku["volume_m3"])
                elif method == "per_batch":
                    basis = _number(item["basis_quantity"])
                    if basis <= 0:
                        raise ValueError(f"{item['label']}的分摊数量必须大于0")
                    native_unit /= basis
                elif method != "per_unit":
                    raise ValueError(f"未知计费方式：{method}")
                rate = exchange_rate(
                    conn,
                    str(item["currency"]).upper(),
                    target,
                    day,
                    item["exchange_rate_override"],
                )
                converted_total = native_unit * rate * realized_units
            total += converted_total
            lines.append(
                {
                    "category": item["category"],
                    "group": group,
                    "label": item["label"],
                    "amount": amount,
                    "method": method,
                    "converted_total": round(converted_total, 6),
                    "currency": target,
                    "rate": round(rate, 8),
                }
            )
        except ValueError as exc:
            errors.append(str(exc))
    return {
        "fixed_cost": None if errors else round(total, 6),
        "status": "complete" if not errors else "incomplete",
        "errors": errors,
        "lines": lines,
    }


def financial_break_even_map(
    conn: sqlite3.Connection,
    sku_rows: list[sqlite3.Row | dict[str, Any]],
    window_days: int = 30,
) -> dict[int, dict[str, Any]]:
    """Return actual-finance break-even prices for the SKU ownership page.

    The price deliberately excludes advertising, outbound-warehouse fees and
    non-platform extras such as warehouse/store overhead.  It includes the actual platform
    settlement deductions plus purchase cost and first-mile freight.  A
    missing report or missing input stays unavailable instead of becoming 0.
    """

    days = max(1, int(window_days or 30))
    latest_by_account: dict[int, str] = {}
    accounts = {
        (int(sku["account_id"]), str(sku["platform"] or "").lower())
        for sku in sku_rows
    }
    for account_id, platform in accounts:
        if platform == "wb":
            latest = conn.execute(
                """SELECT MAX(rr_date) AS latest_date FROM wb_financial_raw
                    WHERE account_id=? AND COALESCE(gross_sales,0)<>0""",
                (account_id,),
            ).fetchone()
        else:
            latest = conn.execute(
                """SELECT MAX(f.date) AS latest_date
                     FROM financial_metrics f JOIN skus s ON s.id=f.sku_id
                    WHERE s.account_id=? AND f.source_status<>'unsettled'
                      AND COALESCE(f.sales,0)<>0""",
                (account_id,),
            ).fetchone()
        if latest and latest["latest_date"]:
            latest_by_account[account_id] = str(latest["latest_date"])
    result: dict[int, dict[str, Any]] = {}

    for sku in sku_rows:
        sku_id = int(sku["id"])
        platform = str(sku["platform"] or "").lower()
        currency = str(sku["settlement_currency"] or "")
        base = {
            "financial_break_even_price": None,
            "financial_break_even_currency": currency,
            "financial_break_even_status": "unavailable",
            "financial_break_even_start": None,
            "financial_break_even_end": None,
            "financial_break_even_note": "暂无可用财务报告",
        }
        if platform not in {"wb", "ozon"}:
            base.update(
                financial_break_even_status="unsupported",
                financial_break_even_note="该平台暂未接入财务保本价",
            )
            result[sku_id] = base
            continue

        end = latest_by_account.get(int(sku["account_id"]))
        if not end:
            result[sku_id] = base
            continue
        start = (date.fromisoformat(end) - timedelta(days=days - 1)).isoformat()
        base["financial_break_even_start"] = start
        base["financial_break_even_end"] = end

        aggregate = conn.execute(
            """SELECT COUNT(*) AS row_count,COUNT(ad_spend) AS ad_rows,
                      SUM(sale_units) AS sale_units,SUM(return_units) AS return_units,
                      SUM(realized_units) AS realized_units,
                      SUM(settlement_revenue) AS settlement_revenue,SUM(sales) AS sales,
                      SUM(logistics) AS logistics,SUM(storage) AS storage,
                      SUM(acceptance) AS acceptance,SUM(penalties) AS penalties,
                      SUM(deductions) AS deductions,SUM(other_adjustments) AS other_adjustments,
                      SUM(ad_spend) AS ad_spend,SUM(platform_fees) AS platform_fees
                 FROM financial_metrics
                WHERE sku_id=? AND date BETWEEN ? AND ?
                  AND source_status<>'unsettled'""",
            (sku_id, start, end),
        ).fetchone()
        if not aggregate or not aggregate["row_count"]:
            base["financial_break_even_note"] = "最近30天没有匹配的财务明细"
            result[sku_id] = base
            continue

        sales = _number(aggregate["sales"])
        sale_units = _number(aggregate["sale_units"])
        realized_units = _number(aggregate["realized_units"])
        settlement = _number(aggregate["settlement_revenue"])
        if sales <= 0 or sale_units <= 0:
            base["financial_break_even_note"] = "最近30天没有可用于测算的成交销售"
            result[sku_id] = base
            continue

        internal = calculate_financial_internal_cost(
            conn, sku_id, end, realized_units, sales
        )
        purchase_freight = sum(
            _number(line.get("converted_total"))
            for line in internal["lines"]
            if line.get("group") in {"purchase", "freight"}
        )
        required_groups = {
            str(line.get("group"))
            for line in internal["lines"]
            if line.get("group") in {"purchase", "freight"}
        }
        if realized_units > 1e-9 and required_groups != {"purchase", "freight"}:
            missing = "、".join(
                name
                for group, name in (("purchase", "进货价"), ("freight", "头程运费"))
                if group not in required_groups
            )
            base.update(
                financial_break_even_status="incomplete_cost",
                financial_break_even_note=f"缺少{missing}",
            )
            result[sku_id] = base
            continue

        if platform == "wb":
            raw = conn.execute(
                """SELECT SUM(CASE WHEN sale_units>0 THEN gross_sales ELSE 0 END) AS gross_sales,
                          SUM(sale_units) AS sale_units
                     FROM wb_financial_raw
                    WHERE account_id=? AND rr_date BETWEEN ? AND ?
                      AND LOWER(TRIM(vendor_code))=LOWER(TRIM(?))""",
                (int(sku["account_id"]), start, end, str(sku["platform_sku"])),
            ).fetchone()
            gross_sales = _number(raw["gross_sales"]) if raw else 0.0
            sale_units = _number(raw["sale_units"]) if raw else 0.0
            fixed_platform = _number(aggregate["platform_fees"])
            contribution_rate = settlement / gross_sales if gross_sales > 0 else 0.0
        else:
            if int(aggregate["ad_rows"] or 0) != int(aggregate["row_count"] or 0):
                base["financial_break_even_note"] = "推广费未知，无法从Ozon实际结算中剔除"
                result[sku_id] = base
                continue
            gross_sales = sales
            fixed_platform = (
                _number(aggregate["logistics"])
                + _number(aggregate["storage"])
                + _number(aggregate["acceptance"])
                + _number(aggregate["penalties"])
                - _number(aggregate["other_adjustments"])
            )
            contribution_amount = (
                settlement + _number(aggregate["ad_spend"]) + fixed_platform
            )
            contribution_rate = contribution_amount / gross_sales if gross_sales > 0 else 0.0

        if platform == "ozon" and contribution_rate > 1.0 + 1e-9:
            base.update(
                financial_break_even_status="invalid_financial_data",
                financial_break_even_note=(
                    "Ozon财务数据异常：剔除推广费和固定平台费后的结算留存率"
                    f"为{contribution_rate * 100:.2f}%，高于100%，已停止展示保本价"
                ),
            )
            result[sku_id] = base
            continue

        if sale_units <= 0 or contribution_rate <= 0:
            base.update(
                financial_break_even_status="invalid_ratio",
                financial_break_even_note="实际结算留存率不为正，无法计算保本价",
            )
            result[sku_id] = base
            continue

        break_even_price = max(
            0.0,
            (fixed_platform + purchase_freight) / contribution_rate / sale_units,
        )
        base.update(
            financial_break_even_price=round(break_even_price, 2),
            financial_break_even_status="complete",
            financial_break_even_note=(
                f"{start}至{end}实际财务口径；含平台扣费、进货价和头程；"
                "不含推广费、出库费和海外仓杂费+店铺维度费用"
            ),
        )
        result[sku_id] = base

    return result


def _upsert_raw(
    conn: sqlite3.Connection, account_id: int, item: dict[str, Any]
) -> None:
    conn.execute(
        """INSERT INTO wb_financial_raw
           (account_id,rrd_id,rr_date,vendor_code,nm_id,operation,doc_type,currency,
             sale_units,return_units,settlement_revenue,sales_base,gross_sales,logistics,storage,
             acceptance,penalties,deductions,other_adjustments)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(account_id,rrd_id) DO UPDATE SET
             rr_date=excluded.rr_date,vendor_code=excluded.vendor_code,nm_id=excluded.nm_id,
             operation=excluded.operation,doc_type=excluded.doc_type,currency=excluded.currency,
             sale_units=excluded.sale_units,return_units=excluded.return_units,
             settlement_revenue=excluded.settlement_revenue,sales_base=excluded.sales_base,
             gross_sales=excluded.gross_sales,
             logistics=excluded.logistics,storage=excluded.storage,acceptance=excluded.acceptance,
             penalties=excluded.penalties,deductions=excluded.deductions,
             other_adjustments=excluded.other_adjustments,updated_at=CURRENT_TIMESTAMP""",
        (
            account_id,
            item["rrd_id"],
            item["rr_date"],
            item["vendor_code"],
            item["nm_id"],
            item["operation"],
            item["doc_type"],
            item["currency"],
            item["sale_units"],
            item["return_units"],
            item["settlement_revenue"],
            item["sales_base"],
            item["gross_sales"],
            item["logistics"],
            item["storage"],
            item["acceptance"],
            item["penalties"],
            item["deductions"],
            item["other_adjustments"],
        ),
    )


def rebuild_wb_financial_metrics(
    conn: sqlite3.Connection, account_id: int, start: str, end: str
) -> dict[str, Any]:
    account = conn.execute(
        "SELECT id,name,platform,settlement_currency FROM accounts WHERE id=?",
        (account_id,),
    ).fetchone()
    if not account or account["platform"] != "wb":
        raise ValueError("WB店铺不存在")
    sku_rows = conn.execute(
        "SELECT id,platform_sku FROM skus WHERE account_id=? ORDER BY id",
        (account_id,),
    ).fetchall()
    code_map: dict[str, list[int]] = defaultdict(list)
    for sku in sku_rows:
        code_map[str(sku["platform_sku"]).strip().casefold()].append(int(sku["id"]))

    conn.execute(
        """DELETE FROM financial_metrics WHERE date BETWEEN ? AND ?
           AND sku_id IN (SELECT id FROM skus WHERE account_id=?)""",
        (start, end, account_id),
    )
    conn.execute(
        """INSERT INTO financial_metrics
           (date,sku_id,sale_units,return_units,realized_units,settlement_revenue,sales,
            logistics,storage,acceptance,penalties,deductions,other_adjustments,ad_spend,
            fixed_cost,platform_fees,total_cost,actual_profit,currency,cost_status,
            source_status,source_note)
           SELECT d.date,d.sku_id,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN d.ad_spend END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date) THEN 0 END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date)
                             AND d.ad_spend IS NOT NULL THEN d.ad_spend END,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date)
                             AND d.ad_spend IS NOT NULL THEN -d.ad_spend END,
                  a.settlement_currency,
                  CASE WHEN EXISTS(SELECT 1 FROM wb_financial_raw r
                                    WHERE r.account_id=s.account_id AND r.rr_date=d.date)
                       THEN 'complete' END,
                  CASE WHEN NOT EXISTS(SELECT 1 FROM wb_financial_raw r
                                        WHERE r.account_id=s.account_id AND r.rr_date=d.date)
                       THEN 'unsettled'
                       WHEN d.ad_spend IS NULL THEN 'partial' ELSE 'success' END,
                  CASE WHEN NOT EXISTS(SELECT 1 FROM wb_financial_raw r
                                        WHERE r.account_id=s.account_id AND r.rr_date=d.date)
                       THEN 'WB财务账单尚未返回该结算日'
                       WHEN d.ad_spend IS NULL THEN '该结算日账单已返回；SKU无结算明细；推广费未抓取'
                       ELSE '该结算日账单已返回；SKU无结算明细；仅扣除同日推广费' END
             FROM daily_metrics d JOIN skus s ON s.id=d.sku_id
             JOIN accounts a ON a.id=s.account_id
            WHERE s.account_id=? AND d.date BETWEEN ? AND ?
           ON CONFLICT(date,sku_id) DO NOTHING""",
        (account_id, start, end),
    )
    raw_rows = conn.execute(
        """SELECT rr_date,vendor_code,currency,
                  SUM(sale_units) AS sale_units,SUM(return_units) AS return_units,
                  SUM(settlement_revenue) AS settlement_revenue,SUM(sales_base) AS sales,
                  SUM(logistics) AS logistics,SUM(storage) AS storage,
                  SUM(acceptance) AS acceptance,SUM(penalties) AS penalties,
                  SUM(deductions) AS deductions,SUM(other_adjustments) AS other_adjustments
             FROM wb_financial_raw
            WHERE account_id=? AND rr_date BETWEEN ? AND ? AND TRIM(vendor_code)<>''
            GROUP BY rr_date,LOWER(TRIM(vendor_code)),currency""",
        (account_id, start, end),
    ).fetchall()
    matched = 0
    unmatched: set[str] = set()
    incomplete_cost = 0
    unknown_ads = 0
    for row in raw_rows:
        code = str(row["vendor_code"] or "").strip()
        candidates = code_map.get(code.casefold(), [])
        if len(candidates) != 1:
            unmatched.add(code)
            continue
        sku_id = candidates[0]
        day = row["rr_date"]
        sale_units = _number(row["sale_units"])
        return_units = _number(row["return_units"])
        realized_units = sale_units - return_units
        sales = _number(row["sales"])
        ad_row = conn.execute(
            "SELECT ad_spend FROM daily_metrics WHERE date=? AND sku_id=?",
            (day, sku_id),
        ).fetchone()
        ad_spend = None if not ad_row or ad_row["ad_spend"] is None else _number(ad_row["ad_spend"])
        if ad_spend is None:
            unknown_ads += 1
        cost = calculate_financial_internal_cost(conn, sku_id, day, realized_units, sales)
        if cost["status"] != "complete":
            incomplete_cost += 1
        platform_fees = (
            _number(row["logistics"])
            + _number(row["storage"])
            + _number(row["acceptance"])
            + _number(row["penalties"])
            + _number(row["deductions"])
            - _number(row["other_adjustments"])
        )
        fixed_cost = cost["fixed_cost"]
        total_cost = None
        actual_profit = None
        if fixed_cost is not None and ad_spend is not None:
            total_cost = platform_fees + ad_spend + fixed_cost
            actual_profit = _number(row["settlement_revenue"]) - total_cost
        source_status = "success" if ad_spend is not None else "partial"
        note = "WB财务账单结算日口径；平台佣金、支付服务费已包含在实际结算收入；推广费按同日广告数据扣除"
        if ad_spend is None:
            note += "；推广费未抓取，保留未知"
        if cost["errors"]:
            note += "；" + "；".join(cost["errors"])
        conn.execute(
            """INSERT INTO financial_metrics
               (date,sku_id,sale_units,return_units,realized_units,settlement_revenue,sales,
                logistics,storage,acceptance,penalties,deductions,other_adjustments,ad_spend,
                fixed_cost,platform_fees,total_cost,actual_profit,currency,cost_status,
                source_status,source_note)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(date,sku_id) DO UPDATE SET
                 sale_units=excluded.sale_units,return_units=excluded.return_units,
                 realized_units=excluded.realized_units,settlement_revenue=excluded.settlement_revenue,
                 sales=excluded.sales,logistics=excluded.logistics,storage=excluded.storage,
                 acceptance=excluded.acceptance,penalties=excluded.penalties,
                 deductions=excluded.deductions,other_adjustments=excluded.other_adjustments,
                 ad_spend=excluded.ad_spend,fixed_cost=excluded.fixed_cost,
                 platform_fees=excluded.platform_fees,total_cost=excluded.total_cost,
                 actual_profit=excluded.actual_profit,currency=excluded.currency,
                 cost_status=excluded.cost_status,source_status=excluded.source_status,
                 source_note=excluded.source_note,updated_at=CURRENT_TIMESTAMP""",
            (
                day,
                sku_id,
                sale_units,
                return_units,
                realized_units,
                _number(row["settlement_revenue"]),
                sales,
                _number(row["logistics"]),
                _number(row["storage"]),
                _number(row["acceptance"]),
                _number(row["penalties"]),
                _number(row["deductions"]),
                _number(row["other_adjustments"]),
                ad_spend,
                fixed_cost,
                round(platform_fees, 6),
                None if total_cost is None else round(total_cost, 6),
                None if actual_profit is None else round(actual_profit, 6),
                row["currency"] or account["settlement_currency"],
                cost["status"],
                source_status,
                note,
            ),
        )
        auto_enable_managed_on_sale(conn, sku_id, units=sale_units, sales=sales)
        matched += 1
    return {
        "raw_groups": len(raw_rows),
        "matched": matched,
        "unmatched": sorted(unmatched, key=str.casefold),
        "incomplete_cost": incomplete_cost,
        "unknown_ads": unknown_ads,
    }


def import_wb_financial_rows(
    account_id: int,
    rows: list[dict[str, Any]],
    start: str,
    end: str,
    *,
    replace_range: bool = True,
) -> dict[str, Any]:
    normalized = [normalize_wb_financial_row(row) for row in rows]
    valid = [item for item in normalized if item["rrd_id"] and item["rr_date"]]
    with transaction() as conn:
        if replace_range:
            conn.execute(
                "DELETE FROM wb_financial_raw WHERE account_id=? AND rr_date BETWEEN ? AND ?",
                (account_id, start, end),
            )
        for item in valid:
            _upsert_raw(conn, account_id, item)
        rebuilt = rebuild_wb_financial_metrics(conn, account_id, start, end)
    return {"received": len(rows), "accepted": len(valid), **rebuilt}


def import_wb_financial_file(
    path: str | Path, account_id: int, start: str | None = None, end: str | None = None
) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = payload.get("rows", []) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("WB财务文件格式不正确")
    days = [_day(row.get("rrDate") or row.get("rr_dt")) for row in rows]
    days = [day for day in days if day]
    if not days and (not start or not end):
        raise ValueError("WB财务文件没有可用日期")
    return import_wb_financial_rows(
        account_id,
        rows,
        start or min(days),
        end or max(days),
    )


def _fetch_wb_financial_network(
    account: dict[str, Any], start: str, end: str
) -> list[dict[str, Any]]:
    script = APP_ROOT / "scripts" / "Run-WbFinanceCollector.ps1"
    collector = APP_ROOT / "scripts" / "WbFinanceCollector.py"
    python_path = sys.executable or shutil.which("python") or "python"
    credential = resolve_credential_path(account.get("credential_ref"))
    prepare_runtime_environment()
    handle = tempfile.NamedTemporaryFile(
        prefix="wb-finance-", suffix=".json", dir=TEMP_ROOT, delete=False
    )
    output_path = Path(handle.name)
    handle.close()
    try:
        command = [
            POWERSHELL,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Start",
            start,
            "-End",
            end,
            "-CollectorPath",
            str(collector),
            "-PythonPath",
            python_path,
            "-OutputPath",
            str(output_path),
            "-ExpectedIdentity",
            str(account.get("identity_expected") or ""),
        ]
        if credential:
            command.extend(["-CredentialPath", str(credential)])
        result = subprocess.run(
            command,
            capture_output=True,
            timeout=900,
            env=collector_environment(),
        )
        stdout = result.stdout.decode("utf-8-sig", errors="replace").strip()
        stderr = result.stderr.decode("utf-8-sig", errors="replace").strip()
        if result.returncode != 0:
            detail = (stderr or stdout or "WB财务API抓取失败").strip()
            lowered = detail.lower()
            if any(marker in lowered for marker in ("disk is full", "no space", "curl exit 23", "failure writing output")):
                raise RuntimeError(f"WB财务采集临时文件写入失败：{detail[-700:]}")
            raise RuntimeError(detail[-800:])
        payload = json.loads(output_path.read_text(encoding="utf-8"))
        rows = payload.get("rows", []) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise RuntimeError("WB财务API返回格式不正确")
        return rows
    finally:
        output_path.unlink(missing_ok=True)


def fetch_wb_financial(
    account: dict[str, Any], start: str, end: str
) -> list[dict[str, Any]]:
    """Backward-compatible direct network fetch without cache lookup."""
    return _fetch_wb_financial_network(account, start, end)


def fetch_wb_financial_cached(
    account: dict[str, Any],
    start: str,
    end: str,
    *,
    force_refresh: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load immutable daily snapshots locally and fetch only missing date ranges."""
    account_id = int(account["id"])
    cached_rows, cached_days, missing_days = _load_wb_financial_cache(
        account_id, start, end
    )
    requested_days = _date_strings(start, end)
    if force_refresh:
        missing_days = requested_days
        cached_rows = []
        cached_days = []
    fetched_ranges: list[dict[str, Any]] = []
    for range_start, range_end in _day_ranges(missing_days, max_days=60):
        rows = _fetch_wb_financial_network(account, range_start, range_end)
        saved = cache_wb_financial_rows(
            account_id, rows, range_start, range_end
        )
        fetched_ranges.append(
            {
                "start": range_start,
                "end": range_end,
                "rows": len(rows),
                **saved,
            }
        )
    if fetched_ranges:
        all_rows, final_cached_days, still_missing = _load_wb_financial_cache(
            account_id, start, end
        )
    else:
        all_rows = cached_rows
        final_cached_days = cached_days
        still_missing = missing_days
    if still_missing:
        raise RuntimeError(
            "WB财务缓存仍缺少日期：" + ", ".join(still_missing)
        )
    return all_rows, {
        "dataset": "wb_financial",
        "requested_days": len(requested_days),
        "cache_hit_days": len(requested_days) - sum(
            len(_date_strings(item["start"], item["end"])) for item in fetched_ranges
        ),
        "fetched_days": sum(
            len(_date_strings(item["start"], item["end"])) for item in fetched_ranges
        ),
        "fetched_ranges": fetched_ranges,
        "row_count": len(all_rows),
        "force_refresh": bool(force_refresh),
        "cached_days": len(final_cached_days),
    }


def sync_wb_financial_accounts(
    accounts: list[dict[str, Any]],
    start: str,
    end: str,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    results = []
    for account in accounts:
        try:
            rows, cache = fetch_wb_financial_cached(
                account, start, end, force_refresh=force_refresh
            )
            result = import_wb_financial_rows(int(account["id"]), rows, start, end)
            results.append(
                {
                    "account_id": account["id"],
                    "store_name": account["name"],
                    "status": "success",
                    "cache": cache,
                    **result,
                }
            )
        except Exception as exc:
            results.append(
                {
                    "account_id": account["id"],
                    "store_name": account["name"],
                    "status": "failed",
                    "error": str(exc),
                }
            )
    return {"accounts": results}
