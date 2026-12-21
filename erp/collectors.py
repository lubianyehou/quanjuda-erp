from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .credentials import resolve_credential_path
from .runtime import collector_environment


ERP_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = ERP_ROOT.parent
POWERSHELL = os.environ.get("ERP_POWERSHELL") or shutil.which("pwsh") or "powershell"


class CollectorError(RuntimeError):
    pass


def _is_rate_limited(error: Exception | str) -> bool:
    message = str(error).lower()
    return any(
        marker in message
        for marker in ("rate limit", "too many requests", "429")
    )


def _decode_output(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for encoding in ("utf-8-sig", "gb18030", "cp866"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _json_from_output(raw: str) -> Any:
    text = raw.strip().lstrip("\ufeff")
    for index, char in enumerate(text):
        if char not in "[{":
            continue
        try:
            return json.loads(text[index:])
        except json.JSONDecodeError:
            continue
    raise CollectorError(f"采集脚本没有返回有效JSON：{text[-500:]}")


def _run(command: list[str], timeout: int = 240, env: dict[str, str] | None = None) -> Any:
    merged_env = collector_environment()
    if env:
        merged_env.update(env)
    result = subprocess.run(
        command,
        cwd=WORKSPACE_ROOT,
        env=merged_env,
        capture_output=True,
        text=False,
        timeout=timeout,
    )
    stdout = _decode_output(result.stdout)
    stderr = _decode_output(result.stderr)
    if result.returncode != 0:
        detail = (stderr or stdout).strip()
        raise CollectorError(detail[-1200:] or f"脚本退出码 {result.returncode}")
    return _json_from_output(stdout)


def collect_wb(
    start: str,
    end: str,
    platform_skus: list[str],
    account: dict[str, Any] | None = None,
) -> dict[str, Any]:
    credential = resolve_credential_path((account or {}).get("credential_ref"))
    if not credential and not os.environ.get("WB_API_TOKEN"):
        raise CollectorError("当前进程没有WB_API_TOKEN环境变量")
    script = ERP_ROOT / "scripts" / "WbCollector.ps1"
    if not script.exists():
        raise CollectorError(f"缺少WB采集脚本：{script}")
    wanted_json = json.dumps(platform_skus, ensure_ascii=False)
    wrapper = ERP_ROOT / "scripts" / "Run-WbCollector.ps1"
    command = [
            POWERSHELL,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(wrapper),
            "-Start",
            start,
            "-End",
            end,
            "-WantedJson",
            wanted_json,
            "-CollectorPath",
            str(script),
            "-ExpectedIdentity",
            str((account or {}).get("identity_expected") or ""),
        ]
    if credential:
        command.extend(["-CredentialPath", str(credential)])
    data = _run(command, timeout=360)
    def wb_note(item: dict[str, Any]) -> str:
        source = item.get("source") or data.get("salesSource")
        ads_note = (
            "；推广费抓取失败，保留原值"
            if data.get("adsError")
            else " + fullstats"
        )
        if source == "supplier-orders":
            return "WB supplier/orders（非取消订单，销售额=priceWithDisc）" + ads_note
        return "WB sales-funnel（orderCount/orderSum）" + ads_note

    def wb_ad_spend(item: dict[str, Any]) -> float | None:
        value = item.get("g")
        return None if value is None else float(value or 0)

    matched = {
        item["sku"]: {
            "units": float(item.get("c") or 0),
            "orders": float(item.get("c") or 0),
            "sales": float(item.get("e") or 0),
            "ad_spend": wb_ad_spend(item),
            "external_id": str(item.get("nmId") or ""),
            "note": wb_note(item),
        }
        for item in data.get("matched", [])
    }
    daily_items: dict[str, dict[str, dict[str, Any]]] = {}
    for item in data.get("daily", []):
        day = str(item.get("date") or "").split("T", 1)[0]
        sku = str(item.get("sku") or "").strip()
        if not day or not sku:
            continue
        daily_items.setdefault(day, {})[sku] = {
            "units": float(item.get("c") or 0),
            "orders": float(item.get("c") or 0),
            "sales": float(item.get("e") or 0),
            "ad_spend": wb_ad_spend(item),
            "external_id": str(item.get("nmId") or ""),
            "note": wb_note(item),
        }
    return {
        "identity": data.get("identity"),
        "items": matched,
        "daily_items": daily_items,
        "unmatched": data.get("unmatched", []),
        "rate_limited_skus": data.get("rateLimitedSkus", []) or [],
        "sales_rate_limited": bool(data.get("salesRateLimited")),
        "ads_state": data.get("adsState"),
        "ads_error": data.get("adsError"),
        "raw_summary": {
            "cards": data.get("cards"),
            "promotionIds": data.get("promotionIds"),
            "salesSource": data.get("salesSource"),
            "salesWarning": data.get("salesWarning"),
            "salesRateLimited": bool(data.get("salesRateLimited")),
            "salesRateLimitRetry": data.get("salesRateLimitRetry"),
            "rateLimitedSkus": data.get("rateLimitedSkus", []) or [],
            "fallbackOrderRows": data.get("fallbackOrderRows"),
            "fallbackInRange": data.get("fallbackInRange"),
            "fallbackSkuMatched": data.get("fallbackSkuMatched"),
            "fallbackKept": data.get("fallbackKept"),
        },
    }


def collect_kaspi(start: str, end: str, account: dict[str, Any] | None = None) -> dict[str, Any]:
    script = WORKSPACE_ROOT / "work" / "kaspi" / "Run-KaspiAggregate.ps1"
    if not script.exists():
        raise CollectorError(f"缺少Kaspi采集脚本：{script}")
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
        ]
    credential = resolve_credential_path(
        (account or {}).get("credential_ref"), "credentials.dpapi.json"
    )
    if credential:
        command.extend(["-CredentialPath", str(credential)])
    data = _run(command, timeout=360)
    def product_map(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return {
            str(item.get("offer_code", "")).strip(): {
                "units": float(item.get("qty") or 0),
                "orders": float(item.get("orders") or 0),
                "sales": float(item.get("sales") or 0),
                "ad_spend": None,
                "name": item.get("name") or "",
                "note": "Kaspi courierTransmissionDate，已排除取消单",
            }
            for item in rows
            if str(item.get("offer_code", "")).strip()
        }

    products = product_map(data.get("products", []))
    daily_items = {
        day: product_map(rows)
        for day, rows in (data.get("daily_products") or {}).items()
    }
    return {
        "identity": "Kaspi",
        "items": products,
        "daily_items": daily_items,
        "daily_summary": data.get("daily_summary") or {},
        "discovered": list(products),
        "raw_summary": {
            "all_orders_fetched": data.get("all_orders_fetched"),
            "valid_orders": data.get("valid_orders"),
            "basis": data.get("basis"),
            "timezone": data.get("timezone"),
            "query_windows": data.get("query_windows") or [],
        },
    }


def _ozon_seller_request(
    endpoint: str,
    body: dict[str, Any],
    account: dict[str, Any] | None = None,
) -> Any:
    helper = WORKSPACE_ROOT / "work" / "ozon-seller" / "OzonSeller.ps1"
    if not helper.exists():
        raise CollectorError(f"缺少Ozon Seller助手：{helper}")
    command = [
        POWERSHELL,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(helper),
        "-Action",
        "Request",
        "-Endpoint",
        endpoint,
        "-Method",
        "POST",
        "-BodyJson",
        json.dumps(body, ensure_ascii=False, separators=(",", ":")),
    ]
    credential = resolve_credential_path(
        (account or {}).get("credential_ref"), "credentials.dpapi.json"
    )
    if credential:
        command.extend(["-CredentialPath", str(credential)])
    for attempt in range(5):
        # Ozon applies the Seller API limit across all endpoints for one client.
        # Leave a wider gap than one second because Validate/info/analytics calls
        # are executed back-to-back during a full-catalog sync.
        time.sleep(2.2)
        try:
            return _run(command, timeout=180)
        except CollectorError as exc:
            if not _is_rate_limited(exc) or attempt == 4:
                raise
            time.sleep(5 * (attempt + 1))
    raise CollectorError("Ozon Seller API重试次数耗尽")


def _ozon_validate(account: dict[str, Any] | None = None) -> str:
    helper = WORKSPACE_ROOT / "work" / "ozon-seller" / "OzonSeller.ps1"
    command = [
            POWERSHELL,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(helper),
            "-Action",
        "Validate",
        ]
    credential = resolve_credential_path(
        (account or {}).get("credential_ref"), "credentials.dpapi.json"
    )
    if credential:
        command.extend(["-CredentialPath", str(credential)])
    data = None
    for attempt in range(5):
        time.sleep(2.2)
        try:
            data = _run(command, timeout=120)
            break
        except CollectorError as exc:
            if not _is_rate_limited(exc) or attempt == 4:
                raise
            time.sleep(5 * (attempt + 1))
    if data is None:
        raise CollectorError("Ozon身份验证失败")
    company = data.get("company") or {}
    return company.get("name") or data.get("name") or ""


def _extract_ozon_sku(item: dict[str, Any]) -> str | None:
    if item.get("sku"):
        return str(item["sku"])
    for source in item.get("sources") or []:
        if source.get("sku"):
            return str(source["sku"])
    return None


def collect_ozon_sales(
    start: str,
    end: str,
    platform_skus: list[str],
    account: dict[str, Any] | None = None,
) -> dict[str, Any]:
    identity = _ozon_validate(account)
    product_map: dict[str, str] = {}
    for offset in range(0, len(platform_skus), 100):
        offers = platform_skus[offset : offset + 100]
        data = _ozon_seller_request(
            "/v3/product/info/list",
            {"offer_id": offers, "product_id": [], "sku": []},
            account,
        )
        result = data.get("result") or data
        for item in result.get("items", []):
            offer = str(item.get("offer_id") or "")
            sku = _extract_ozon_sku(item)
            if offer and sku:
                product_map[offer] = sku
    analytics = _ozon_seller_request(
        "/v1/analytics/data",
        {
            "date_from": start,
            "date_to": end,
            "metrics": ["revenue", "ordered_units"],
            "dimension": ["sku", "day"],
            "filters": [],
            "sort": [],
            "limit": 1000,
            "offset": 0,
        },
        account,
    )
    by_sku: dict[str, dict[str, float]] = {}
    result = analytics.get("result") or {}
    for row in result.get("data", []):
        dimensions = row.get("dimensions") or []
        sku_value = None
        for dimension in dimensions:
            candidate = dimension.get("id") or dimension.get("name")
            if candidate and str(candidate).isdigit():
                sku_value = str(candidate)
                break
        if not sku_value:
            continue
        metrics = row.get("metrics") or []
        revenue = float(metrics[0] or 0) if len(metrics) > 0 else 0.0
        units = float(metrics[1] or 0) if len(metrics) > 1 else 0.0
        bucket = by_sku.setdefault(sku_value, {"sales": 0.0, "units": 0.0})
        bucket["sales"] += revenue
        bucket["units"] += units
    items: dict[str, dict[str, Any]] = {}
    for offer in platform_skus:
        external = product_map.get(offer)
        if not external:
            continue
        metrics = by_sku.get(external, {"sales": 0.0, "units": 0.0})
        items[offer] = {
            "units": metrics["units"],
            "orders": metrics["units"],
            "sales": metrics["sales"],
            "ad_spend": None,
            "external_id": external,
            "note": "Ozon Seller Analytics",
        }
    return {
        "identity": identity,
        "items": items,
        "unmatched": [offer for offer in platform_skus if offer not in product_map],
        "product_map": product_map,
    }


def collect_ozon_ads(
    start: str,
    end: str,
    bindings: list[dict[str, Any]],
    account: dict[str, Any] | None = None,
) -> dict[str, Any]:
    campaigns = sorted({str(item["campaign_id"]) for item in bindings if item.get("campaign_id")})
    if not campaigns:
        return {"items": {}, "state": "no_bindings"}
    script = ERP_ROOT / "scripts" / "OzonPerformanceReport.ps1"
    credential = resolve_credential_path(
        (account or {}).get("credential_ref"), "performance_credentials.dpapi.json"
    )
    if not credential or not credential.exists():
        return {"items": {}, "state": "not_configured"}
    data = _run(
        [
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
            "-CampaignIdsCsv",
            ",".join(campaigns),
            "-CredentialPath",
            str(credential),
        ],
        timeout=420,
    )
    spend_by_campaign = {
        str(row["campaignId"]): float(row.get("spend") or 0)
        for row in data.get("summary", [])
    }
    spend_by_campaign_sku: dict[tuple[str, str], float] = {}
    for row in data.get("rows", []):
        key = (str(row.get("campaignId") or ""), str(row.get("sku") or ""))
        spend_by_campaign_sku[key] = spend_by_campaign_sku.get(key, 0.0) + float(
            row.get("spend") or 0
        )
    binding_counts: dict[str, int] = {}
    for binding in bindings:
        campaign = str(binding["campaign_id"])
        binding_counts[campaign] = binding_counts.get(campaign, 0) + 1
    items: dict[str, float] = {}
    for binding in bindings:
        campaign = str(binding["campaign_id"])
        platform_sku = binding["platform_sku"]
        external_id = str(binding.get("external_id") or "")
        if external_id:
            spend = spend_by_campaign_sku.get((campaign, external_id), 0.0)
        elif binding_counts[campaign] == 1:
            spend = spend_by_campaign.get(campaign, 0.0)
        else:
            continue
        items[platform_sku] = items.get(platform_sku, 0.0) + spend
    return {
        "items": items,
        "state": data.get("state"),
        "report_uuid": data.get("reportUuid"),
    }


def collect_ozon(
    start: str,
    end: str,
    platform_skus: list[str],
    bindings: list[dict[str, Any]],
    account: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sales = collect_ozon_sales(start, end, platform_skus, account)
    ads_error = None
    try:
        ads = collect_ozon_ads(start, end, bindings, account)
    except Exception as exc:
        ads = {"items": {}, "state": "failed"}
        ads_error = str(exc)
    for platform_sku, spend in ads.get("items", {}).items():
        if platform_sku in sales["items"]:
            sales["items"][platform_sku]["ad_spend"] = spend
            sales["items"][platform_sku]["note"] += " + Ozon Performance"
    sales["ads_state"] = ads.get("state")
    sales["ads_error"] = ads_error
    sales["ads_report_uuid"] = ads.get("report_uuid")
    return sales
