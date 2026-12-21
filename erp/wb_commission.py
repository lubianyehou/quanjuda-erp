from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import zipfile
from datetime import date
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from .collectors import CollectorError, ERP_ROOT, POWERSHELL, _run
from .costs import overwrite_cost_item, recalculate_metric
from .credentials import resolve_credential_path
from .db import connect, transaction, utc_now


_NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _xlsx_rows(path: Path) -> list[list[Any]]:
    """Read the first worksheet without trusting its often-wrong dimension tag."""
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    rows: list[list[Any]] = []
    for row in root.findall(".//x:sheetData/x:row", _NS):
        values: dict[int, Any] = {}
        for cell in row.findall("x:c", _NS):
            ref = str(cell.get("r") or "")
            match = re.match(r"([A-Z]+)", ref)
            if not match:
                continue
            index = 0
            for char in match.group(1):
                index = index * 26 + ord(char) - 64
            index -= 1
            kind = cell.get("t")
            if kind == "inlineStr":
                value = "".join(node.text or "" for node in cell.findall(".//x:t", _NS))
            else:
                node = cell.find("x:v", _NS)
                raw = node.text if node is not None else None
                if raw in (None, ""):
                    value = None
                else:
                    try:
                        value = float(raw)
                    except ValueError:
                        value = raw
            values[index] = value
        width = max(values, default=-1) + 1
        rows.append([values.get(index) for index in range(width)])
    return rows


def import_reference_xlsx(path: str | Path, source_date: str | None = None) -> dict[str, Any]:
    source = Path(path).resolve()
    if not source.exists():
        raise FileNotFoundError(source)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    rows = _xlsx_rows(source)
    expected = [
        "品类",
        "商品",
        "商家仓库 - 客户自提",
        "商家仓库 - 自行配送至客户，%",
        "商家仓库 - 自行极速配送至客户，%",
        "商家仓库 - 运送至WB仓库，%",
        "WB仓库，%",
        "预约",
    ]
    if not rows or [str(value or "") for value in rows[0][:8]] != expected:
        raise ValueError("WB佣金表表头不符合预期，未导入")
    effective_date = source_date or date.today().isoformat()
    imported = 0
    with transaction() as conn:
        for row_number, row in enumerate(rows[1:], 2):
            padded = [*row, *([None] * max(0, 8 - len(row)))]
            parent, subject = str(padded[0] or "").strip(), str(padded[1] or "").strip()
            if not parent or not subject:
                continue
            rates = [float(value) for value in padded[2:8]]
            conn.execute(
                """INSERT INTO wb_commission_reference_cn
                   (source_hash,source_file,source_date,row_number,parent_name_cn,subject_name_cn,
                    pickup_percent,seller_delivery_percent,express_percent,fbs_percent,fbw_percent,
                    booking_percent,imported_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(source_hash,row_number) DO UPDATE SET
                     source_file=excluded.source_file,source_date=excluded.source_date,
                     parent_name_cn=excluded.parent_name_cn,subject_name_cn=excluded.subject_name_cn,
                     pickup_percent=excluded.pickup_percent,
                     seller_delivery_percent=excluded.seller_delivery_percent,
                     express_percent=excluded.express_percent,fbs_percent=excluded.fbs_percent,
                     fbw_percent=excluded.fbw_percent,booking_percent=excluded.booking_percent,
                     imported_at=excluded.imported_at""",
                (
                    digest,
                    str(source),
                    effective_date,
                    row_number,
                    parent,
                    subject,
                    rates[0],
                    rates[1],
                    rates[2],
                    rates[3],
                    rates[4],
                    rates[5],
                    utc_now(),
                ),
            )
            imported += 1
    return {
        "source_file": str(source),
        "source_hash": digest,
        "source_date": effective_date,
        "imported": imported,
    }


def refresh_wb_tariffs(account: dict[str, Any]) -> dict[str, Any]:
    script = ERP_ROOT / "scripts" / "WbCommission.ps1"
    command = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    credential = resolve_credential_path(account.get("credential_ref"))
    if credential:
        command.extend(["-CredentialPath", str(credential)])
    command.extend(["-ExpectedIdentity", str(account.get("identity_expected") or "")])
    payload = _run(command, 360)
    identity = str(payload.get("identity") or "")
    expected = str(account.get("identity_expected") or "")
    if expected and identity != expected:
        raise CollectorError(f"WB identity mismatch: {identity}")
    source_date = str(payload.get("source_date") or date.today().isoformat())
    items = payload.get("items") or []
    # Cross-border WB tokens sometimes return all-zero percentages from tariffs/commission.
    # Refuse to clobber valid cached tariffs with all-zero payloads.
    if items and not any(
        max(float(it.get("fbs_percent") or 0), float(it.get("fbw_percent") or 0)) > 0
        for it in items
    ):
        return {
            "identity": identity,
            "source_date": source_date,
            "written": 0,
            "skipped_reason": "WB佣金API返回全0费率（跨境店常见），已保留原有佣金表",
        }
    written = 0
    with transaction() as conn:
        for item in items:
            subject_id = int(item.get("subject_id") or 0)
            subject_name = str(item.get("subject_name") or "").strip()
            if not subject_id or not subject_name:
                continue
            conn.execute(
                """INSERT INTO wb_commission_tariffs
                   (subject_id,parent_id,parent_name,subject_name,pickup_percent,
                    seller_delivery_percent,express_percent,fbs_percent,fbw_percent,
                    booking_percent,source_kind,source_date,source_note,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(subject_id) DO UPDATE SET
                     parent_id=excluded.parent_id,parent_name=excluded.parent_name,
                     subject_name=excluded.subject_name,pickup_percent=excluded.pickup_percent,
                     seller_delivery_percent=excluded.seller_delivery_percent,
                     express_percent=excluded.express_percent,fbs_percent=excluded.fbs_percent,
                     fbw_percent=excluded.fbw_percent,booking_percent=excluded.booking_percent,
                     source_kind=excluded.source_kind,source_date=excluded.source_date,
                     source_note=excluded.source_note,updated_at=CURRENT_TIMESTAMP""",
                (
                    subject_id,
                    item.get("parent_id"),
                    item.get("parent_name"),
                    subject_name,
                    item.get("pickup_percent"),
                    item.get("seller_delivery_percent"),
                    item.get("express_percent"),
                    float(item.get("fbs_percent")),
                    float(item.get("fbw_percent")),
                    item.get("booking_percent"),
                    "wb_api",
                    source_date,
                    "WB官方佣金API；FBS=商家仓库运送至WB仓库，FBW=WB仓库",
                ),
            )
            written += 1
    return {"identity": identity, "source_date": source_date, "written": written}


def apply_sku_commission(
    conn: sqlite3.Connection,
    sku_id: int,
    *,
    effective_from: str | None = None,
    recalculate: bool = True,
) -> dict[str, Any]:
    sku = conn.execute(
        """SELECT s.*,a.platform,a.settlement_currency
             FROM skus s JOIN accounts a ON a.id=s.account_id WHERE s.id=?""",
        (sku_id,),
    ).fetchone()
    if not sku:
        raise ValueError("SKU不存在")
    if sku["platform"] != "wb":
        return {"status": "not_applicable", "note": "仅WB商品使用类目佣金表"}
    model = str(sku["fulfillment_model"] or "").upper()
    if model not in {"FBS", "FBW"}:
        return {"status": "missing_fulfillment", "note": "请先选择FBS或FBW"}
    subject_id = int(sku["wb_subject_id"] or 0)
    if not subject_id:
        return {"status": "missing_subject", "note": "请先抓取WB店铺商品目录以取得类目"}
    tariff = conn.execute(
        "SELECT * FROM wb_commission_tariffs WHERE subject_id=?", (subject_id,)
    ).fetchone()
    if not tariff:
        return {"status": "missing_tariff", "note": f"佣金表没有WB类目ID {subject_id}"}
    rate = float(tariff["fbs_percent"] if model == "FBS" else tariff["fbw_percent"])
    if rate <= 0:
        return {
            "status": "invalid_zero_tariff",
            "note": f"WB类目ID {subject_id} 返回 0% 佣金，已跳过写入避免覆盖有效费率",
        }
    start = effective_from or date.today().isoformat()
    cost_id, created = overwrite_cost_item(
        conn,
        table="cost_items",
        owner_column="sku_id",
        owner_id=sku_id,
        item={
            "category": "commission",
            "label": "平台佣金",
            "amount": rate,
            "currency": str(sku["settlement_currency"] or "RUB"),
            "allocation_method": "percentage_of_sale",
            "basis_quantity": None,
            "exchange_rate_override": None,
            "enabled": 1,
            "effective_from": start,
            "effective_to": None,
            "note": (
                f"WB官方类目佣金 {tariff['source_date']}；{model}；"
                f"{tariff['subject_name']}（subjectID {subject_id}）"
            ),
        },
    )
    processed = 0
    if recalculate:
        metric_ids = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM daily_metrics WHERE sku_id=? AND date>=? ORDER BY date,id",
                (sku_id, start),
            )
        ]
        for metric_id in metric_ids:
            recalculate_metric(conn, int(metric_id))
        processed = len(metric_ids)
    return {
        "status": "applied",
        "cost_id": cost_id,
        "created": created,
        "fulfillment_model": model,
        "subject_id": subject_id,
        "subject_name": str(tariff["subject_name"]),
        "rate": rate,
        "source_date": str(tariff["source_date"]),
        "recalculated": processed,
    }


def apply_default_sku_commission(
    conn: sqlite3.Connection,
    sku_id: int,
    *,
    effective_from: str | None = None,
    recalculate: bool = True,
) -> dict[str, Any]:
    """Seed a WB SKU with the official category rate without replacing actual finance data.

    New catalog items do not expose a reliable fulfillment model.  Use the higher
    FBS tariff as the conservative default until the operator selects FBW or a
    financial report supplies the SKU's weighted actual commission.  Repeated
    catalog syncs may refresh an existing official default, but must never replace
    a finance-calibrated or manually maintained commission.
    """
    sku = conn.execute(
        """SELECT s.*,a.platform FROM skus s
             JOIN accounts a ON a.id=s.account_id WHERE s.id=?""",
        (sku_id,),
    ).fetchone()
    if not sku:
        raise ValueError("SKU不存在")
    if sku["platform"] != "wb":
        return {"status": "not_applicable", "note": "仅WB商品使用类目佣金表"}

    current = conn.execute(
        """SELECT amount,note FROM cost_items
             WHERE sku_id=? AND category='commission' AND enabled=1
             ORDER BY id DESC LIMIT 1""",
        (sku_id,),
    ).fetchone()
    if current:
        note = str(current["note"] or "")
        if "来源：WB Finance API" in note:
            return {
                "status": "actual_preserved",
                "rate": float(current["amount"]),
                "note": "已保留财务报告实际佣金",
            }
        if "WB官方类目佣金" not in note:
            return {
                "status": "existing_preserved",
                "rate": float(current["amount"]),
                "note": "已保留现有人工或历史佣金",
            }

    default_assigned = False
    model = str(sku["fulfillment_model"] or "").upper()
    if model not in {"FBS", "FBW"}:
        conn.execute(
            "UPDATE skus SET fulfillment_model='FBS',updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (sku_id,),
        )
        default_assigned = True

    result = apply_sku_commission(
        conn,
        sku_id,
        effective_from=effective_from,
        recalculate=recalculate,
    )
    result["source"] = "wb_official_default"
    result["default_fulfillment_assigned"] = default_assigned
    if default_assigned and result.get("status") == "applied":
        result["note"] = "无履约信息，暂按较高的FBS官方类目佣金；财务报告后自动按实际佣金覆盖"
    return result


def tariff_status() -> dict[str, Any]:
    with connect() as conn:
        api = conn.execute(
            "SELECT COUNT(*) count,MAX(source_date) source_date,MAX(updated_at) updated_at FROM wb_commission_tariffs"
        ).fetchone()
        references = conn.execute(
            """SELECT COUNT(*) count,COUNT(DISTINCT source_hash) files,
                      MAX(source_date) source_date,MAX(imported_at) imported_at
                 FROM wb_commission_reference_cn"""
        ).fetchone()
    return {"api": dict(api), "reference": dict(references)}
