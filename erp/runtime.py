from __future__ import annotations

import os
from pathlib import Path


APP_ROOT = Path(__file__).resolve().parents[1]
TEMP_ROOT = APP_ROOT / "data" / "tmp"


def prepare_runtime_environment() -> Path:
    """Keep collector temporary files on the ERP data drive, not Windows TEMP."""

    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    temp_path = str(TEMP_ROOT)
    os.environ["TEMP"] = temp_path
    os.environ["TMP"] = temp_path
    return TEMP_ROOT


def collector_environment(base: dict[str, str] | None = None) -> dict[str, str]:
    temp_root = prepare_runtime_environment()
    environment = dict(base or os.environ)
    environment["TEMP"] = str(temp_root)
    environment["TMP"] = str(temp_root)
    return environment
