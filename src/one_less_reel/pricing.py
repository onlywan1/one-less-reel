"""Load editable YAML SMT feeder-fee pricing profiles and calculate baseline fees."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PRICING_DIR = REPO_ROOT / "pricing"
KNOWN_CLASSES = ("basic", "preferred", "extended", "unknown")


def resolve_pricing_dir(explicit_dir: str | Path | None = None) -> Path:
    if explicit_dir:
        return Path(explicit_dir).expanduser().resolve()
    cwd_dir = Path.cwd() / "pricing"
    if cwd_dir.is_dir():
        return cwd_dir
    return DEFAULT_PRICING_DIR


def load_pricing_profile(profile_ref: str | Path = "jlc_cn_economy") -> dict[str, Any]:
    """Load a pricing profile either by profile_id (e.g. 'jlc_cn_economy') or explicit YAML path."""
    candidate = Path(profile_ref).expanduser()
    if candidate.is_file():
        path = candidate.resolve()
    else:
        pricing_dir = resolve_pricing_dir()
        stem = str(profile_ref).removesuffix(".yaml").removesuffix(".yml")
        path = (pricing_dir / f"{stem}.yaml").resolve()
        if not path.is_file():
            available = sorted(p.stem for p in pricing_dir.glob("*.yaml"))
            raise FileNotFoundError(
                f"Pricing profile '{profile_ref}' not found at {path}. Available: {', '.join(available)}"
            )
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "feeder_fee_per_unique_part" not in data:
        raise ValueError(f"Invalid pricing profile YAML: {path}")
    data = dict(data)
    data["_source_path"] = str(path)
    return data


def list_pricing_profiles(pricing_dir: str | Path | None = None) -> list[dict[str, Any]]:
    directory = resolve_pricing_dir(pricing_dir)
    if not directory.is_dir():
        return []
    return [load_pricing_profile(path) for path in sorted(directory.glob("*.yaml"))]


def fee_for_part_class(profile: dict[str, Any], part_class: str) -> float | None:
    fees = profile.get("feeder_fee_per_unique_part") or {}
    raw = fees.get(part_class)
    if raw is None:
        return None
    return float(raw)


def calculate_feeder_fees(
    unique_parts: list[dict[str, Any]],
    profile: dict[str, Any],
) -> dict[str, Any]:
    """Calculate total deduplicated feeder fee across unique BOM parts under one pricing profile."""
    counts = Counter(part.get("part_class", "unknown") for part in unique_parts)
    counts_by_class = {cls: int(counts.get(cls, 0)) for cls in KNOWN_CLASSES}
    fee_by_class: dict[str, float | None] = {}
    known_total = 0.0
    for cls in KNOWN_CLASSES:
        unit_fee = fee_for_part_class(profile, cls)
        cnt = counts_by_class[cls]
        if unit_fee is None:
            fee_by_class[cls] = 0.0 if cnt == 0 else None
        else:
            subtotal = round(unit_fee * cnt, 4)
            fee_by_class[cls] = subtotal
            known_total += subtotal

    return {
        "profile_id": profile.get("profile_id"),
        "display_name": profile.get("display_name"),
        "currency": profile.get("currency"),
        "usd_to_cny_ref": profile.get("usd_to_cny_ref"),
        "verified_date": profile.get("verified_date"),
        "assembly_sides": profile.get("assembly_sides"),
        "feeder_fee_per_unique_part": dict(profile.get("feeder_fee_per_unique_part") or {}),
        "unique_counts_by_class": counts_by_class,
        "total_unique_parts": len(unique_parts),
        "fee_by_class": fee_by_class,
        "estimated_feeder_fee_total": round(known_total, 4),
        "unknown_class_unique_count": counts_by_class["unknown"],
        "is_estimate_complete": counts_by_class["unknown"] == 0,
    }
