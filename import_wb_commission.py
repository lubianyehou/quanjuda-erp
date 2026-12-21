from __future__ import annotations

import argparse
import json

from erp.db import init_db
from erp.wb_commission import import_reference_xlsx, tariff_status


def main() -> None:
    parser = argparse.ArgumentParser(description="Import a dated WB commission workbook")
    parser.add_argument("path")
    parser.add_argument("--source-date")
    args = parser.parse_args()
    init_db()
    result = import_reference_xlsx(args.path, args.source_date)
    result["status"] = tariff_status()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
