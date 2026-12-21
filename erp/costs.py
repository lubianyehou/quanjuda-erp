from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, asdict
from datetime import date
from typing import Any


STANDARD_COST_SPECS = {
    "purchase": {
        "label": "进货价",
        "method": "per_unit",
        "aliases": ("purchase",),
    },
    "freight": {
        "category": "international_freight",
        "label": "运费",
        "method": "per_unit",
        "aliases": ("international_freight", "domestic_freight"),
    },
    "last_mile": {
        "label": "尾程",
        "method": "per_unit",
        "aliases": ("last_mile",),
    },
    "order_fee": {
        "label": "支付服务费",
        "method": "percentage_of_sale",
        "aliases": ("order_fee",),
    },
    "pickup_return_service": {
        "label": "取件/退货服务补偿",
        "method": "percentage_of_sale",
        "aliases": ("pickup_return_service",),
    },
    "returns": {
        "label": "退货预留",
        "method": "percentage_of_sale",
        "aliases": ("returns",),
    },
    "tariff": {
        "label": "海外仓杂费+店铺维度费用",
        "method": "percentage_of_sale",
        "aliases": ("tariff", "duty"),
    },
    "commission": {
        "label": "平台佣金",
        "method": "percentage_of_sale",
        "aliases": ("commission",),
    },
    "storage": {
        "label": "仓储费预留",
        "method": "percentage_of_sale",
        "aliases": ("storage",),
    },
    "acceptance": {
        "label": "入库验收费预留",
        "method": "percentage_of_sale",
        "aliases": ("acceptance",),
    },
    "penalty": {
        "label": "罚款预留",
        "method": "percentage_of_sale",
        "aliases": ("penalty",),
    },
    "other_platform_service": {
        "label": "其他平台服务费",
        "method": "percentage_of_sale",
        "aliases": ("other_platform_service",),
    },
}


@dataclass
class CostLine:
    id: int
    category: str
    label: str
    original_amount: float
    original_currency: str
    allocation_method: str
    native_unit_amount: float
    rate: float
    converted_unit_amount: float
    target_currency: str
    source_scope: str


def cost_category_group(category: str) -> str:
    """Return the logical category used for store-default override matching."""
    for key, spec in STANDARD_COST_SPECS.items():
        if category in spec["aliases"]:
            return key
    return category


def cost_category_aliases(category: str) -> tuple[str, ...]:
    """Return every stored category that represents the same logical cost."""
    group = cost_category_group(category)
    spec = STANDARD_COST_SPECS.get(group)
    return tuple(spec["aliases"]) if spec else (category,)


def overwrite_cost_item(
    conn: sqlite3.Connection,
    *,
    table: str,
    owner_column: str,
    owner_id: int,
    item: dict[str, Any],
) -> tuple[int, bool]:
    """Insert one cost type or overwrite its existing row and remove duplicates."""
    if (table, owner_column) not in {
        ("cost_items", "sku_id"),
        ("account_cost_items", "account_id"),
    }:
        raise ValueError("不支持的成本设置范围")
    aliases = cost_category_aliases(str(item["category"]))
    placeholders = ",".join("?" for _ in aliases)
    rows = conn.execute(
        f"""SELECT id,effective_from FROM {table}
            WHERE {owner_column}=? AND category IN ({placeholders})
            ORDER BY enabled DESC,id DESC""",
        (owner_id, *aliases),
    ).fetchall()
    fields = (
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
    )
    if rows:
        target_id = int(rows[0]["id"])
        item = dict(item)
        item["effective_from"] = min(
            str(item["effective_from"]),
            *(str(row["effective_from"]) for row in rows),
        )
        values = [item.get(field) for field in fields]
        duplicate_ids = [int(row["id"]) for row in rows[1:]]
        if duplicate_ids:
            conn.execute(
                f"DELETE FROM {table} WHERE id IN ({','.join('?' for _ in duplicate_ids)})",
                duplicate_ids,
            )
        assignments = ",".join(f"{field}=?" for field in fields)
        conn.execute(
            f"UPDATE {table} SET {assignments},updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (*values, target_id),
        )
        return target_id, False
    values = [item.get(field) for field in fields]
    columns = ",".join((owner_column, *fields))
    placeholders = ",".join("?" for _ in range(len(fields) + 1))
    cursor = conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES({placeholders})",
        (owner_id, *values),
    )
    return int(cursor.lastrowid), True


def exchange_rate(
    conn: sqlite3.Connection,
    source_currency: str,
    target_currency: str,
    day: str,
    override: float | None = None,
) -> float:
    source_currency = source_currency.upper()
    target_currency = target_currency.upper()
    if source_currency == target_currency:
        return 1.0
    if override is not None:
        if override <= 0:
            raise ValueError("独立汇率必须大于0")
        return float(override)
    direct = conn.execute(
        """SELECT rate FROM exchange_rates
           WHERE base_currency=? AND quote_currency=?
             AND effective_from<=?
             AND (effective_to IS NULL OR effective_to>=?)
           ORDER BY effective_from DESC,id DESC LIMIT 1""",
        (source_currency, target_currency, day, day),
    ).fetchone()
    if direct:
        return float(direct["rate"])
    reverse = conn.execute(
        """SELECT rate FROM exchange_rates
           WHERE base_currency=? AND quote_currency=?
             AND effective_from<=?
             AND (effective_to IS NULL OR effective_to>=?)
           ORDER BY effective_from DESC,id DESC LIMIT 1""",
        (target_currency, source_currency, day, day),
    ).fetchone()
    if reverse:
        return 1.0 / float(reverse["rate"])
    raise ValueError(f"缺少 {source_currency}→{target_currency} 在 {day} 生效的汇率")


def _native_unit_amount(
    item: sqlite3.Row,
    sku: sqlite3.Row,
    sale_price: float,
    target_currency: str,
) -> tuple[float, str]:
    amount = float(item["amount"])
    method = item["allocation_method"]
    currency = item["currency"].upper()
    if method == "per_unit":
        return amount, currency
    if method == "per_kg":
        weight = sku["weight_kg"]
        if weight is None:
            raise ValueError(f"{item['label']}需要先设置SKU重量")
        return amount * float(weight), currency
    if method == "per_m3":
        volume = sku["volume_m3"]
        if volume is None:
            raise ValueError(f"{item['label']}需要先设置SKU体积")
        return amount * float(volume), currency
    if method == "per_batch":
        quantity = item["basis_quantity"]
        if quantity is None or float(quantity) <= 0:
            raise ValueError(f"{item['label']}的分摊数量必须大于0")
        return amount / float(quantity), currency
    if method == "percentage_of_sale":
        return sale_price * amount / 100.0, target_currency
    raise ValueError(f"未知计费方式：{method}")


def calculate_unit_cost(
    conn: sqlite3.Connection,
    sku_id: int,
    day: str,
    sale_price: float = 0,
) -> dict[str, Any]:
    sku = conn.execute(
        """SELECT s.*,a.platform,a.name AS store_name,a.settlement_currency
           FROM skus s JOIN accounts a ON a.id=s.account_id WHERE s.id=?""",
        (sku_id,),
    ).fetchone()
    if not sku:
        raise ValueError("SKU不存在")
    target = sku["settlement_currency"].upper()
    sku_items = conn.execute(
        """SELECT * FROM cost_items
           WHERE sku_id=? AND enabled=1 AND effective_from<=?
             AND (effective_to IS NULL OR effective_to>=?)
           ORDER BY id""",
        (sku_id, day, day),
    ).fetchall()
    account_items = conn.execute(
        """SELECT * FROM account_cost_items
           WHERE account_id=? AND enabled=1 AND effective_from<=?
             AND (effective_to IS NULL OR effective_to>=?)
           ORDER BY id""",
        (sku["account_id"], day, day),
    ).fetchall()
    sku_groups = {cost_category_group(item["category"]) for item in sku_items}
    effective_items = [
        (item, "store")
        for item in account_items
        if cost_category_group(item["category"]) not in sku_groups
    ] + [(item, "sku") for item in sku_items]
    lines: list[CostLine] = []
    errors: list[str] = []
    for item, source_scope in effective_items:
        try:
            native, native_currency = _native_unit_amount(item, sku, sale_price, target)
            rate = exchange_rate(
                conn,
                native_currency,
                target,
                day,
                item["exchange_rate_override"],
            )
            converted = native * rate
            lines.append(
                CostLine(
                    id=item["id"],
                    category=item["category"],
                    label=item["label"],
                    original_amount=float(item["amount"]),
                    original_currency=item["currency"],
                    allocation_method=item["allocation_method"],
                    native_unit_amount=round(native, 6),
                    rate=round(rate, 8),
                    converted_unit_amount=round(converted, 6),
                    target_currency=target,
                    source_scope=source_scope,
                )
            )
        except ValueError as exc:
            errors.append(str(exc))
    total = round(sum(line.converted_unit_amount for line in lines), 6)
    return {
        "sku_id": sku_id,
        "platform_sku": sku["platform_sku"],
        "date": day,
        "sale_price": sale_price,
        "currency": target,
        "unit_cost": total if not errors else None,
        "status": "complete" if effective_items and not errors else ("missing" if not effective_items else "incomplete"),
        "lines": [asdict(line) for line in lines],
        "errors": errors,
    }


def recalculate_metric(conn: sqlite3.Connection, metric_id: int) -> dict[str, Any]:
    metric = conn.execute("SELECT * FROM daily_metrics WHERE id=?", (metric_id,)).fetchone()
    if not metric:
        raise ValueError("销售记录不存在")
    units = float(metric["units"])
    sale_price = float(metric["sales"]) / units if units > 0 else 0
    result = calculate_unit_cost(conn, metric["sku_id"], metric["date"], sale_price)
    ad_spend = metric["ad_spend"]
    if result["unit_cost"] is None:
        total_cost = None
        profit = None
    else:
        total_cost = round(result["unit_cost"] * units, 6)
        profit = round(float(metric["sales"]) - total_cost - float(ad_spend or 0), 6)
    conn.execute(
        """UPDATE daily_metrics SET
           unit_cost=?,total_cost=?,profit=?,profit_currency=?,cost_status=?,
           cost_breakdown_json=?,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
        (
            result["unit_cost"],
            total_cost,
            profit,
            metric["sales_currency"],
            result["status"],
            json.dumps(result, ensure_ascii=False),
            metric_id,
        ),
    )
    result["total_cost"] = total_cost
    result["profit"] = profit
    return result


def recalculate_range(
    conn: sqlite3.Connection,
    start: str,
    end: str,
    platform: str | None = None,
) -> dict[str, Any]:
    sql = """SELECT d.id FROM daily_metrics d
             JOIN skus s ON s.id=d.sku_id JOIN accounts a ON a.id=s.account_id
             WHERE d.date BETWEEN ? AND ?"""
    params: list[Any] = [start, end]
    if platform:
        sql += " AND a.platform=?"
        params.append(platform)
    ids = [row["id"] for row in conn.execute(sql, params)]
    complete = incomplete = 0
    for metric_id in ids:
        result = recalculate_metric(conn, metric_id)
        if result["status"] == "complete":
            complete += 1
        else:
            incomplete += 1
    return {"processed": len(ids), "complete": complete, "incomplete": incomplete}


def _save_standard_cost_values(
    conn: sqlite3.Connection,
    *,
    table: str,
    owner_column: str,
    owner_id: int,
    settlement_currency: str,
    values: dict[str, Any],
    effective_from: str,
    note: str,
) -> tuple[list[int], str]:
    if (table, owner_column) not in {
        ("cost_items", "sku_id"),
        ("account_cost_items", "account_id"),
    }:
        raise ValueError("不支持的成本设置范围")
    try:
        effective_day = date.fromisoformat(effective_from)
    except (TypeError, ValueError) as exc:
        raise ValueError("生效日期格式不正确") from exc

    normalized: dict[str, dict[str, Any]] = {}
    supported_currencies = {"CNY", "RUB", "KZT", "USD"}
    for key, raw in values.items():
        if key not in STANDARD_COST_SPECS or raw is None or raw == "":
            continue
        spec = STANDARD_COST_SPECS[key]
        entry = raw if isinstance(raw, dict) else {"amount": raw}
        try:
            amount = float(entry.get("amount"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{spec['label']}必须填写有效数字") from exc
        if amount < 0:
            raise ValueError(f"{spec['label']}不能小于0")
        if spec["method"] == "percentage_of_sale" and amount > 100:
            raise ValueError(f"{spec['label']}比例不能超过100%")
        if spec["method"] == "percentage_of_sale":
            currency = settlement_currency.upper()
        else:
            currency = str(entry.get("currency") or "").upper()
            if currency not in supported_currencies:
                raise ValueError(f"{spec['label']}请选择有效币种")
        normalized[key] = {"amount": amount, "currency": currency}

    if not normalized:
        raise ValueError("至少填写一个标准成本项")

    saved_ids: list[int] = []
    recalculate_from = effective_day.isoformat()
    for key, entry in normalized.items():
        spec = STANDARD_COST_SPECS[key]
        aliases = spec["aliases"]
        placeholders = ",".join("?" for _ in aliases)
        rows = conn.execute(
            f"""SELECT id,effective_from,enabled FROM {table}
                WHERE {owner_column}=? AND category IN ({placeholders})
                ORDER BY enabled DESC,id DESC""",
            (owner_id, *aliases),
        ).fetchall()
        category = spec.get("category", key)
        if rows:
            target_id = int(rows[0]["id"])
            item_effective_from = min(
                effective_from,
                *(str(row["effective_from"]) for row in rows),
            )
            recalculate_from = min(recalculate_from, item_effective_from)
            duplicate_ids = [int(row["id"]) for row in rows[1:]]
            if duplicate_ids:
                conn.execute(
                    f"DELETE FROM {table} WHERE id IN ({','.join('?' for _ in duplicate_ids)})",
                    duplicate_ids,
                )
            conn.execute(
                f"""UPDATE {table} SET
                    category=?,label=?,amount=?,currency=?,allocation_method=?,
                    basis_quantity=NULL,exchange_rate_override=NULL,enabled=1,
                    effective_from=?,effective_to=NULL,note=?,updated_at=CURRENT_TIMESTAMP
                    WHERE id=?""",
                (
                    category,
                    spec["label"],
                    entry["amount"],
                    entry["currency"],
                    spec["method"],
                    item_effective_from,
                    note,
                    target_id,
                ),
            )
            saved_ids.append(target_id)
        else:
            cursor = conn.execute(
                f"""INSERT INTO {table}
                    ({owner_column},category,label,amount,currency,allocation_method,enabled,
                     effective_from,note)
                    VALUES(?,?,?,?,?,?,1,?,?)""",
                (
                    owner_id,
                    category,
                    spec["label"],
                    entry["amount"],
                    entry["currency"],
                    spec["method"],
                    effective_from,
                    note,
                ),
            )
            saved_ids.append(int(cursor.lastrowid))
    return saved_ids, recalculate_from


def _recalculate_metric_ids(
    conn: sqlite3.Connection, metric_ids: list[int]
) -> tuple[int, int]:
    complete = incomplete = 0
    for metric_id in metric_ids:
        result = recalculate_metric(conn, metric_id)
        if result["status"] == "complete":
            complete += 1
        else:
            incomplete += 1
    return complete, incomplete


def save_standard_costs(
    conn: sqlite3.Connection,
    sku_id: int,
    values: dict[str, Any],
    effective_from: str,
) -> dict[str, Any]:
    """Save SKU overrides by replacing the previous value for each cost type."""
    sku = conn.execute(
        """SELECT s.id,a.settlement_currency
           FROM skus s JOIN accounts a ON a.id=s.account_id WHERE s.id=?""",
        (sku_id,),
    ).fetchone()
    if not sku:
        raise ValueError("SKU不存在")
    saved_ids, recalculate_from = _save_standard_cost_values(
        conn,
        table="cost_items",
        owner_column="sku_id",
        owner_id=sku_id,
        settlement_currency=sku["settlement_currency"],
        values=values,
        effective_from=effective_from,
        note="后台SKU标准成本设置",
    )

    metric_ids = [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM daily_metrics WHERE sku_id=? AND date>=? ORDER BY date,id",
            (sku_id, recalculate_from),
        )
    ]
    complete, incomplete = _recalculate_metric_ids(conn, metric_ids)
    return {
        "saved": len(saved_ids),
        "inserted_ids": saved_ids,
        "processed": len(metric_ids),
        "complete": complete,
        "incomplete": incomplete,
    }


def save_account_standard_costs(
    conn: sqlite3.Connection,
    account_id: int,
    values: dict[str, Any],
    effective_from: str,
) -> dict[str, Any]:
    """Save store defaults; SKU costs in the same category override them."""
    account = conn.execute(
        "SELECT id,settlement_currency FROM accounts WHERE id=?", (account_id,)
    ).fetchone()
    if not account:
        raise ValueError("店铺不存在")
    saved_ids, recalculate_from = _save_standard_cost_values(
        conn,
        table="account_cost_items",
        owner_column="account_id",
        owner_id=account_id,
        settlement_currency=account["settlement_currency"],
        values=values,
        effective_from=effective_from,
        note="后台店铺默认成本设置",
    )
    metric_ids = [
        row["id"]
        for row in conn.execute(
            """SELECT d.id FROM daily_metrics d
               JOIN skus s ON s.id=d.sku_id
               WHERE s.account_id=? AND d.date>=? ORDER BY d.date,d.id""",
            (account_id, recalculate_from),
        )
    ]
    complete, incomplete = _recalculate_metric_ids(conn, metric_ids)
    return {
        "saved": len(saved_ids),
        "inserted_ids": saved_ids,
        "processed": len(metric_ids),
        "complete": complete,
        "incomplete": incomplete,
    }
