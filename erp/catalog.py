from __future__ import annotations

import json
import threading
from datetime import date, timedelta
from typing import Any

from .collectors import (
    CollectorError,
    ERP_ROOT,
    POWERSHELL,
    _ozon_seller_request,
    _ozon_validate,
    _run,
    collect_kaspi,
)
from .db import connect, transaction, utc_now
from .wb_commission import apply_default_sku_commission, refresh_wb_tariffs


_CATALOG_LOCK = threading.Lock()


def _fetch_wb(account: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str]:
    script = ERP_ROOT / "scripts" / "WbCatalog.ps1"
    from .credentials import resolve_credential_path
    command = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    credential = resolve_credential_path(account.get("credential_ref"))
    if credential:
        command.extend(["-CredentialPath", str(credential)])
    command.extend(["-ExpectedIdentity", str(account.get("identity_expected") or "")])
    data = _run(command, 360)
    return data.get("identity") or "", data.get("items") or [], "full_catalog"


def _fetch_ozon(account: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str]:
    identity = _ozon_validate(account)
    products: list[dict[str, Any]] = []
    last_id = ""
    while True:
        payload: dict[str, Any] = {"filter": {"visibility": "ALL"}, "limit": 1000}
        if last_id:
            payload["last_id"] = last_id
        data = _ozon_seller_request("/v3/product/list", payload, account)
        result = data.get("result") or data
        batch = result.get("items") or []
        products.extend(batch)
        new_last = str(result.get("last_id") or "")
        if not batch or not new_last or new_last == last_id or len(batch) < 1000:
            break
        last_id = new_last
    info_by_offer: dict[str, dict[str, Any]] = {}
    offers = [str(item.get("offer_id") or "").strip() for item in products]
    offers = [item for item in offers if item]
    for offset in range(0, len(offers), 100):
        data = _ozon_seller_request(
            "/v3/product/info/list",
            {"offer_id": offers[offset : offset + 100], "product_id": [], "sku": []},
            account,
        )
        result = data.get("result") or data
        for item in result.get("items") or []:
            info_by_offer[str(item.get("offer_id") or "")] = item
    items = []
    for product in products:
        offer = str(product.get("offer_id") or "").strip()
        if not offer:
            continue
        info = info_by_offer.get(offer, {})
        external = info.get("sku") or product.get("product_id") or info.get("id")
        items.append(
            {
                "platform_sku": offer,
                "external_id": str(external or ""),
                "name": info.get("name") or info.get("description_category_name") or offer,
            }
        )
    return identity, items, "full_catalog"


def _fetch_kaspi(account: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str]:
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=89)
    discovered: dict[str, dict[str, Any]] = {}
    cursor = start
    while cursor <= end:
        # Kaspi's order endpoint rejects a creation-date window wider than 14 days;
        # the collector already adds a 7-day lookback before the requested shipment range.
        chunk_end = min(cursor + timedelta(days=5), end)
        data = collect_kaspi(cursor.isoformat(), chunk_end.isoformat(), account)
        discovered.update(data.get("items") or {})
        cursor = chunk_end + timedelta(days=1)
    items = [
        {"platform_sku": code, "external_id": "", "name": value.get("name") or code}
        for code, value in discovered.items()
    ]
    return "Kaspi", items, "orders_only"


def sync_account_catalog(account_id: int) -> int:
    if not _CATALOG_LOCK.acquire(blocking=False):
        raise RuntimeError("已有商品目录同步正在运行")
    run_id = 0
    try:
        with connect() as conn:
            account = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not account:
            raise ValueError("店铺不存在")
        with transaction() as conn:
            run_id = int(
                conn.execute(
                    "INSERT INTO catalog_sync_runs(started_at,account_id,platform,status) VALUES(?,?,?,'running')",
                    (utc_now(), account_id, account["platform"]),
                ).lastrowid
            )
        account_data = dict(account)
        fetcher = {"wb": _fetch_wb, "ozon": _fetch_ozon, "kaspi": _fetch_kaspi}[account["platform"]]
        identity, items, scope = fetcher(account_data)
        expected = account["identity_expected"]
        if expected and identity != expected:
            raise CollectorError(f"店铺身份不一致：预期 {expected}，实际 {identity}")
        tariff_result: dict[str, Any] = {}
        if account["platform"] == "wb":
            with connect() as conn:
                tariff_row = conn.execute(
                    "SELECT COUNT(*) AS count, MAX(source_date) AS latest_date FROM wb_commission_tariffs"
                ).fetchone()
            local_count = int(tariff_row["count"] or 0) if tariff_row else 0
            local_latest = str(tariff_row["latest_date"] or "") if tariff_row else ""
            if local_count > 0 and local_latest == date.today().isoformat():
                tariff_result = {
                    "source_date": local_latest,
                    "written": 0,
                    "cached": True,
                    "local_count": local_count,
                }
            else:
                try:
                    tariff_result = refresh_wb_tariffs(account_data)
                except Exception as tariff_exc:
                    if local_count > 0:
                        tariff_result = {
                            "source_date": local_latest,
                            "written": 0,
                            "cached": True,
                            "local_count": local_count,
                            "warning": f"WB佣金API刷新失败，已复用本地佣金表：{tariff_exc}",
                        }
                    else:
                        raise
        created = updated = 0
        commissions_applied = 0
        commissions_preserved = 0
        commission_pending = 0
        with transaction() as conn:
            for item in items:
                code = str(item.get("platform_sku") or "").strip()
                if not code:
                    continue
                row = conn.execute(
                    "SELECT id FROM skus WHERE account_id=? AND platform_sku=?", (account_id, code)
                ).fetchone()
                if row:
                    conn.execute(
                        """UPDATE skus SET name=?,external_id=COALESCE(NULLIF(?,''),external_id),
                           wb_subject_id=COALESCE(?,wb_subject_id),
                           wb_subject_name=COALESCE(NULLIF(?,''),wb_subject_name),
                           updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                        (
                            item.get("name") or code,
                            item.get("external_id") or "",
                            item.get("subject_id"),
                            item.get("subject_name") or "",
                            row["id"],
                        ),
                    )
                    sku_id = int(row["id"])
                    updated += 1
                else:
                    cursor = conn.execute(
                        """INSERT INTO skus
                           (account_id,internal_sku,platform_sku,external_id,name,wb_subject_id,
                            wb_subject_name,managed,note)
                           VALUES(?,?,?,?,?,?,?,0,?)""",
                        (
                            account_id,
                            code,
                            code,
                            item.get("external_id") or None,
                            item.get("name") or code,
                            item.get("subject_id"),
                            item.get("subject_name") or None,
                            "自动发现，等待分配运营",
                        ),
                    )
                    sku_id = int(cursor.lastrowid)
                    created += 1
                if account["platform"] == "wb":
                    commission = apply_default_sku_commission(
                        conn, sku_id, effective_from=date.today().isoformat(), recalculate=True
                    )
                    if commission["status"] == "applied":
                        commissions_applied += 1
                    elif commission["status"] in {"actual_preserved", "existing_preserved"}:
                        commissions_preserved += 1
                    else:
                        commission_pending += 1
            conn.execute(
                """UPDATE catalog_sync_runs SET finished_at=?,status='success',fetched=?,created=?,updated=?,details_json=?
                   WHERE id=?""",
                (
                    utc_now(),
                    len(items),
                    created,
                    updated,
                    json.dumps(
                        {
                            "scope": scope,
                            "tariffs": tariff_result,
                            "commissions_applied": commissions_applied,
                            "commissions_preserved": commissions_preserved,
                            "commission_pending": commission_pending,
                        },
                        ensure_ascii=False,
                    ),
                    run_id,
                ),
            )
        return run_id
    except Exception as exc:
        if run_id:
            with transaction() as conn:
                conn.execute(
                    "UPDATE catalog_sync_runs SET finished_at=?,status='failed',details_json=? WHERE id=?",
                    (utc_now(), json.dumps({"error": str(exc)}, ensure_ascii=False), run_id),
                )
        raise
    finally:
        _CATALOG_LOCK.release()


def start_catalog_sync(account_id: int) -> threading.Thread:
    thread = threading.Thread(
        target=sync_account_catalog,
        args=(account_id,),
        name=f"erp-catalog-{account_id}",
        daemon=True,
    )
    thread.start()
    return thread
