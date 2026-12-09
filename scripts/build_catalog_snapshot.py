"""Build a dated offline basic/preferred SMD resistor snapshot from jlcsearch.

Usage:
    python scripts/build_catalog_snapshot.py [--output catalog/resistors_basic_snapshot.json]
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from one_less_reel.spec_parser import extract_resistor_spec_from_jlcsearch  # noqa: E402

ENDPOINT = "https://jlcsearch.tscircuit.com/resistors/list.json"
PACKAGES = ("0402", "0603", "0805")
CLASSES = ("is_basic", "is_preferred")
USER_AGENT = "one-less-reel/0.1.0 (+https://github.com/onlywan1/one-less-reel)"


def fetch_rows(package: str, class_flag: str, timeout_s: float = 30.0) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"package": package, class_flag: "true", "limit": "500"})
    url = f"{ENDPOINT}?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read().decode("utf-8")
    payload = json.loads(raw)
    rows = payload.get("resistors")
    if not isinstance(rows, list):
        raise RuntimeError(f"Unexpected payload structure from {url}: keys={list(payload.keys())}")
    return rows


def build_snapshot(snapshot_date: str) -> dict[str, Any]:
    by_lcsc: dict[str, dict[str, Any]] = {}
    warnings: list[str] = [
        "jlcsearch often leaves `stock` as null (and pairs it with `in_stock: false`); "
        "null means stock is unknown and MUST be verified on the official JLC SMT order page before ordering.",
        "Power values are strictly parsed from explicit units in `attributes`/`description` into `power_mw` "
        "(ignoring jlcsearch's ambiguous unitless `power_watts` integer column).",
        "Snapshot covers fixed SMD 0402/0603/0805 resistors returned by jlcsearch's public endpoint; "
        "always verify chosen C-codes via `eda.lib_Device.getByLcscIds` inside JLCEDA Pro.",
    ]
    skipped_non_fixed = 0
    skipped_unsupported_pkg = 0
    query_counts: dict[str, int] = {}

    for pkg in PACKAGES:
        for flag in CLASSES:
            rows = fetch_rows(pkg, flag)
            key = f"{pkg}:{flag}"
            query_counts[key] = len(rows)
            if len(rows) >= 500:
                warnings.append(f"Query `{key}` returned {len(rows)} rows (may have hit limit=500).")
            for row in rows:
                if row.get("is_potentiometer") or row.get("is_multi_resistor_chip"):
                    skipped_non_fixed += 1
                    continue
                if row.get("is_surface_mount") is False:
                    skipped_non_fixed += 1
                    continue
                spec = extract_resistor_spec_from_jlcsearch(row)
                if not spec["lcsc"]:
                    continue
                if spec["package"] != pkg:
                    skipped_unsupported_pkg += 1
                    continue
                existing = by_lcsc.get(spec["lcsc"])
                # Prefer "basic" if a part appears under both queries.
                if existing is None or (existing["part_class"] != "basic" and spec["part_class"] == "basic"):
                    by_lcsc[spec["lcsc"]] = spec

    items = sorted(
        by_lcsc.values(),
        key=lambda item: (
            item["package"] or "",
            item["resistance_ohms"] if item["resistance_ohms"] is not None else float("inf"),
            0 if item["part_class"] == "basic" else 1,
            int(item["lcsc"][1:]),
        ),
    )

    counts_by_package = dict(sorted(Counter(item["package"] for item in items).items()))
    counts_by_class = dict(sorted(Counter(item["part_class"] for item in items).items()))
    missing_spec_count = sum(
        1
        for item in items
        if any(
            item[field] is None
            for field in ("package", "resistance_ohms", "tolerance_fraction", "power_mw", "voltage_v")
        )
    )
    unknown_stock_count = sum(1 for item in items if item["stock"] is None)

    return {
        "schema_version": "0.1",
        "snapshot_date": snapshot_date,
        "source": ENDPOINT,
        "note": "Dated offline reference catalog for one-less-reel. Estimates only; verify stock, part class, and live quote on JLC SMT before ordering.",
        "query_counts": query_counts,
        "skipped": {
            "non_fixed_or_non_smd": skipped_non_fixed,
            "package_mismatch": skipped_unsupported_pkg,
        },
        "total_items": len(items),
        "counts_by_package": counts_by_package,
        "counts_by_class": counts_by_class,
        "missing_required_spec_count": missing_spec_count,
        "unknown_stock_count": unknown_stock_count,
        "warnings": warnings,
        "items": items,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build offline jlcsearch basic/preferred SMD resistor snapshot.")
    parser.add_argument(
        "--output",
        default=str(REPO_ROOT / "catalog" / "resistors_basic_snapshot.json"),
        help="Destination JSON file path",
    )
    parser.add_argument(
        "--date",
        default=date.today().isoformat(),
        help="Snapshot date stamp (YYYY-MM-DD)",
    )
    args = parser.parse_args(argv)

    snapshot = build_snapshot(args.date)
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(
        f"Wrote {snapshot['total_items']} resistors to {out_path} "
        f"(date={snapshot['snapshot_date']}, pkg={snapshot['counts_by_package']}, "
        f"class={snapshot['counts_by_class']}, missing_spec={snapshot['missing_required_spec_count']}, "
        f"unknown_stock={snapshot['unknown_stock_count']})"
    )
    print("Query counts:", json.dumps(snapshot["query_counts"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
