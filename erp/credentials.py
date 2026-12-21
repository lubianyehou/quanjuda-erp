from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

from .db import APP_ROOT


POWERSHELL = os.environ.get("ERP_POWERSHELL") or shutil.which("pwsh") or "powershell"
CREDENTIAL_DIR = APP_ROOT / "data" / "credentials"


def _request_id_from_error(text: str) -> str | None:
    match = re.search(
        r'(?:"requestId"\s*:\s*"|requestId\s*[：:]\s*)([^"；;\s\r\n]+)',
        text or "",
        re.IGNORECASE,
    )
    return match.group(1) if match else None


def _friendly_provision_error(platform: str, stdout: str, stderr: str) -> str:
    text = (stderr or stdout or "API验证失败").strip()
    request_id = _request_id_from_error(text)
    request_note = f"；requestId：{request_id}" if request_id else ""
    status_match = re.search(r'(?i)(?:HTTP\s*|"status"\s*:\s*)(401|403|429|5\d\d)', text)
    status = int(status_match.group(1)) if status_match else None

    if platform == "wb" and ("ag-common" in text or status is not None):
        if status == 401:
            return (
                "WB Token 无效或格式不完整（HTTP 401）。请重新复制完整 Token，"
                f"确认没有空格、换行或中文标点{request_note}"
            )
        if status == 403:
            return (
                "WB Token 没有访问店铺信息的权限（HTTP 403）。请在 WB 卖家后台"
                f"重新生成或调整 Token，并开通店铺信息/common-api 权限{request_note}"
            )
        if status == 429:
            return f"WB API 请求过于频繁（HTTP 429），请稍后重试{request_note}"
        if status and status >= 500:
            return f"WB API 网关暂时异常（HTTP {status}），请稍后重试{request_note}"
        return (
            "WB API 拒绝了店铺验证请求。请检查 Token 是否完整、有效且具有"
            f"店铺信息/common-api 权限{request_note}"
        )

    # The PowerShell exception message is normally the last non-formatting line.
    lines = [line.strip().lstrip("|").strip() for line in text.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith(("+", "CategoryInfo", "FullyQualifiedErrorId", "at <ScriptBlock>")):
            continue
        if line.startswith("{") and line.endswith("}"):
            continue
        return line[:500]
    return "API验证失败"


def resolve_credential_path(reference: str | None, filename: str | None = None) -> Path | None:
    if not reference or reference == "WB_API_TOKEN":
        return None
    path = Path(reference)
    if not path.is_absolute():
        base = APP_ROOT.parent if str(path).replace("\\", "/").startswith("work/") else APP_ROOT
        path = base / path
    if filename and (path.is_dir() or not path.suffix):
        path = path / filename
    return path.resolve()


def provision_credentials(platform: str, values: dict[str, Any]) -> dict[str, Any]:
    if platform not in {"ozon", "wb", "kaspi"}:
        raise ValueError("不支持的平台")
    CREDENTIAL_DIR.mkdir(parents=True, exist_ok=True)
    target = (CREDENTIAL_DIR / f"{platform}-{uuid.uuid4().hex}.dpapi.json").resolve()
    script = APP_ROOT / "scripts" / "Provision-MarketplaceCredential.ps1"
    payload = json.dumps(values, ensure_ascii=False).encode("utf-8")
    result = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Platform",
            platform,
            "-OutputPath",
            str(target),
        ],
        input=payload,
        capture_output=True,
        timeout=90,
    )
    stdout = result.stdout.decode("utf-8-sig", errors="replace").strip()
    stderr = result.stderr.decode("utf-8-sig", errors="replace").strip()
    if result.returncode != 0:
        target.unlink(missing_ok=True)
        raise ValueError(_friendly_provision_error(platform, stdout, stderr)[:500])
    try:
        data = json.loads(stdout.splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as exc:
        target.unlink(missing_ok=True)
        raise ValueError("API验证脚本没有返回有效结果") from exc
    data["credential_ref"] = str(target.relative_to(APP_ROOT)).replace("\\", "/")
    return data


def provision_ozon_performance_credentials(
    reference: str | None, values: dict[str, Any]
) -> dict[str, Any]:
    credential = resolve_credential_path(reference)
    if not credential:
        raise ValueError("该Ozon店铺没有Seller API凭证，无法追加Performance API")
    is_legacy_directory = credential.is_dir()
    if is_legacy_directory or not credential.suffix:
        credential = credential / "performance_credentials.dpapi.json"
    if (
        not credential.exists()
        and not is_legacy_directory
        and credential.parent != CREDENTIAL_DIR.resolve()
    ):
        raise ValueError("找不到该Ozon店铺的凭证文件")

    script = APP_ROOT / "scripts" / "Update-OzonPerformanceCredential.ps1"
    payload = json.dumps(values, ensure_ascii=False).encode("utf-8")
    result = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-CredentialPath",
            str(credential),
        ],
        input=payload,
        capture_output=True,
        timeout=90,
    )
    stdout = result.stdout.decode("utf-8-sig", errors="replace").strip()
    stderr = result.stderr.decode("utf-8-sig", errors="replace").strip()
    if result.returncode != 0:
        message = (stderr or stdout or "Performance API验证失败").splitlines()[-1]
        raise ValueError(message[:500])
    try:
        return json.loads(stdout.splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as exc:
        raise ValueError("Performance API验证脚本没有返回有效结果") from exc


def remove_credential(reference: str | None) -> None:
    path = resolve_credential_path(reference)
    if path and CREDENTIAL_DIR.resolve() in path.parents:
        path.unlink(missing_ok=True)


GEMINI_CREDENTIAL_PATH = CREDENTIAL_DIR / "gemini-api.dpapi.json"


def has_gemini_api_key() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY") or GEMINI_CREDENTIAL_PATH.exists())


def save_gemini_api_key(api_key: str) -> None:
    cleaned = str(api_key or "").strip()
    if not cleaned:
        raise ValueError("Gemini API Key 不能为空")
    CREDENTIAL_DIR.mkdir(parents=True, exist_ok=True)
    script = APP_ROOT / "scripts" / "Protect-Secret.ps1"
    result = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Action",
            "Protect",
            "-Path",
            str(GEMINI_CREDENTIAL_PATH),
        ],
        input=cleaned.encode("utf-8"),
        capture_output=True,
        timeout=30,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8-sig", errors="replace").strip()
        raise ValueError(f"加密保存 Gemini API Key 失败：{detail[:300]}")


def load_gemini_api_key() -> str | None:
    env_key = str(os.environ.get("GEMINI_API_KEY") or "").strip()
    if env_key:
        return env_key
    if not GEMINI_CREDENTIAL_PATH.exists():
        return None
    script = APP_ROOT / "scripts" / "Protect-Secret.ps1"
    result = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Action",
            "Unprotect",
            "-Path",
            str(GEMINI_CREDENTIAL_PATH),
        ],
        capture_output=True,
        timeout=30,
    )
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8-sig", errors="replace").strip() or None
