"""Deterministic safety gate, non-downgrade matcher, and whole-order SMT net-savings planner."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from . import __version__
from .eda_bridge import eda_session, fetch_lib_devices, temp_project_copy
from .pricing import calculate_feeder_fees, fee_for_part_class, load_pricing_profile
from .resources import resolve_data_file
from .scanner import designator_sort_key, is_global_power_rail
from .spec_parser import (
    extract_resistor_spec_from_eda_props,
    normalize_lcsc_id,
    normalize_part_class,
)

DEFAULT_POLICY_REL = Path("rules/safety_policy.yaml")
DEFAULT_CATALOG_REL = Path("catalog/resistors_basic_snapshot.json")
STALENESS_WARNING_DAYS = 90


def _resolve_repo_file(explicit: str | Path | None, rel_path: Path) -> Path:
    return resolve_data_file(rel_path, explicit)


def _check_date_staleness(label: str, raw_date: Any, ref_iso: str, max_age_days: int = STALENESS_WARNING_DAYS) -> str | None:
    if not raw_date:
        return None
    try:
        item_d = date.fromisoformat(str(raw_date).strip()[:10])
        ref_d = date.fromisoformat(str(ref_iso).strip()[:10])
    except ValueError:
        return None
    age_days = (ref_d - item_d).days
    if age_days > max_age_days:
        return f"{label}日期为 {item_d.isoformat()}，距今已 {age_days} 天（超过 {max_age_days} 天），请核对最新官方分类/费率或重新刷新快照。"
    return None


def _format_savings_formula(
    eliminated_cnt: int,
    ext_unit_fee: float,
    currency: str | None,
    introduced_paid_count: int,
    feeder_fee_saved: float,
) -> str:
    return (
        f"消除 {eliminated_cnt} 种扩展库唯一料号 × {ext_unit_fee:g} {currency}/种"
        f" − 新增 {introduced_paid_count} 种收费料号 = {feeder_fee_saved:g} {currency}（仅计换料费，按单固定收取，不含阻容本体单价差）"
    )


def _build_alternative_profile_hint(
    profile: dict[str, Any],
    after_unique_values: list[dict[str, Any]],
    eco_after: float,
) -> dict[str, Any] | None:
    if profile.get("profile_id") != "jlc_cn_economy":
        return None
    try:
        std_profile = load_pricing_profile("jlc_cn_standard")
        std_after = calculate_feeder_fees(after_unique_values, std_profile)
        std_total = float(std_after["estimated_feeder_fee_total"])
        if std_profile.get("currency") == profile.get("currency") and std_total < eco_after:
            diff = round(eco_after - std_total, 4)
            return {
                "profile_id": "jlc_cn_standard",
                "estimated_feeder_fee_total": std_total,
                "currency": std_profile.get("currency"),
                "delta_vs_current_after": diff,
                "message": (
                    f"仅对比换料费单项：同 BOM 按 `jlc_cn_standard`（标准型，每料种参考 "
                    f"{fee_for_part_class(std_profile, 'extended'):g} {std_profile.get('currency')}）"
                    f"估算换料费为 {std_total:g} {std_profile.get('currency')}，低于经济型优化后的 "
                    f"{eco_after:g} {profile.get('currency')}（换料费单项差额 {diff:g} {profile.get('currency')}）。"
                    "注意：2026-12-10 嘉立创官网实测显示，国内标准型在满足经济型条件的小批量单面订单上还会额外叠加工程费、钢网费、包装费与“差价费”，"
                    "实付总价可能反而高于经济型，切档前请务必以官网实付总价明细为准。"
                ),
            }
    except (FileNotFoundError, ValueError):
        return None
    return None


def _fmt_spec_num(val: Any, suffix: str) -> str:
    if val is None:
        return "?"
    try:
        return f"{float(val):g}{suffix}"
    except (TypeError, ValueError):
        return "?"


def load_safety_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
    path = _resolve_repo_file(policy_path, DEFAULT_POLICY_REL)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid safety policy YAML: {path}")
    data = dict(data)
    data["_source_path"] = str(path)
    return data


def load_catalog_snapshot(catalog_path: str | Path | None = None) -> dict[str, Any]:
    path = _resolve_repo_file(catalog_path, DEFAULT_CATALOG_REL)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError(f"Invalid resistor catalog snapshot JSON: {path}")
    data = dict(data)
    data["_source_path"] = str(path)
    return data


def _find_blocked_keywords(texts: list[Any], keywords: list[str]) -> list[str]:
    haystack = " ".join(str(t) for t in texts if t).lower()
    if not haystack:
        return []
    hits: list[str] = []
    for kw in keywords:
        token = str(kw).strip().lower()
        if not token:
            continue
        # Match purely ASCII alphanumeric/percent keywords with loose non-word guards to avoid substrings like 'array' inside unrelated text.
        if re.fullmatch(r"[a-z0-9._%-]+", token):
            pattern = rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])"
            if re.search(pattern, haystack):
                hits.append(str(kw))
        elif token in haystack:
            hits.append(str(kw))
    return hits


def _resistances_equal(left: float, right: float, rel_tol: float) -> bool:
    if left == 0.0 and right == 0.0:
        return True
    denom = max(abs(left), abs(right))
    if denom == 0.0:
        return True
    return abs(left - right) / denom <= rel_tol


def check_replacement_non_downgrade(
    source_spec: dict[str, Any],
    candidate_spec: dict[str, Any],
    policy: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Strictly verify that candidate_spec equals source package/resistance with zero electrical downgrade."""
    rules = policy.get("non_downgrade") or {}
    required = list(
        rules.get("required_fields_resistor")
        or ("package", "resistance_ohms", "tolerance_fraction", "power_mw", "voltage_v")
    )
    rel_tol = float(rules.get("resistance_rel_tol", 1.0e-6))
    keywords = list(policy.get("blocked_part_keywords") or [])
    reasons: list[str] = []

    cand_kw_hits = _find_blocked_keywords(
        [
            candidate_spec.get("mfr"),
            candidate_spec.get("resistor_type"),
            candidate_spec.get("description"),
        ],
        keywords,
    )
    if cand_kw_hits:
        reasons.append(f"candidate_blocked_keyword:{','.join(cand_kw_hits)}")

    if rules.get("reject_if_any_required_spec_missing", True):
        src_missing = [f for f in required if source_spec.get(f) is None]
        if src_missing:
            reasons.append(f"source_missing_required_spec:{','.join(src_missing)}")
        cand_missing = [f for f in required if candidate_spec.get(f) is None]
        if cand_missing:
            reasons.append(f"candidate_missing_required_spec:{','.join(cand_missing)}")

    src_pkg = source_spec.get("package")
    cand_pkg = candidate_spec.get("package")
    if rules.get("require_exact_package", True) and src_pkg is not None and cand_pkg is not None:
        if src_pkg != cand_pkg:
            reasons.append(f"package_mismatch:{src_pkg}->{cand_pkg}")

    src_res = source_spec.get("resistance_ohms")
    cand_res = candidate_spec.get("resistance_ohms")
    if rules.get("require_exact_resistance", True) and src_res is not None and cand_res is not None:
        if not _resistances_equal(float(src_res), float(cand_res), rel_tol):
            reasons.append(f"resistance_mismatch:{src_res}->{cand_res}")

    src_tol = source_spec.get("tolerance_fraction")
    cand_tol = candidate_spec.get("tolerance_fraction")
    if rules.get("require_tolerance_equal_or_tighter", True) and src_tol is not None and cand_tol is not None:
        if float(cand_tol) > float(src_tol) + 1e-12:
            reasons.append(f"tolerance_downgrade:{src_tol*100:g}%->{cand_tol*100:g}%")

    src_pwr = source_spec.get("power_mw")
    cand_pwr = candidate_spec.get("power_mw")
    if rules.get("require_power_equal_or_higher", True) and src_pwr is not None and cand_pwr is not None:
        if float(cand_pwr) < float(src_pwr) - 1e-9:
            reasons.append(f"power_downgrade:{src_pwr:g}mW->{cand_pwr:g}mW")

    src_v = source_spec.get("voltage_v")
    cand_v = candidate_spec.get("voltage_v")
    if rules.get("require_voltage_equal_or_higher", True) and src_v is not None and cand_v is not None:
        if float(cand_v) < float(src_v) - 1e-9:
            reasons.append(f"voltage_downgrade:{src_v:g}V->{cand_v:g}V")

    return (len(reasons) == 0, reasons)


def _check_hard_locks(
    component: dict[str, Any],
    pin_patterns: list[re.Pattern[str]],
    net_patterns: list[re.Pattern[str]],
) -> list[dict[str, str]]:
    """Return all deterministic net-name and non-power-rail peer IC pin-name hard-lock hits."""
    hits: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for net in component.get("net_names") or []:
        net_str = str(net).strip()
        if not net_str:
            continue
        for pat in net_patterns:
            if pat.search(net_str):
                key = ("hard_lock_net", net_str)
                if key not in seen:
                    seen.add(key)
                    hits.append(
                        {
                            "code": f"hard_lock_net:{net_str}",
                            "pattern": pat.pattern,
                            "evidence": f"直接连接到受保护网络 `{net_str}`",
                        }
                    )
                break

    for peer in component.get("connected_peers") or []:
        net_str = str(peer.get("net") or "").strip()
        if not net_str:
            continue
        if peer.get("is_power_rail") or is_global_power_rail(net_str):
            continue
        pin_name = str(peer.get("pin_name") or "").strip()
        if not pin_name or pin_name.isdigit():
            continue
        peer_des = str(peer.get("designator") or "?")
        peer_pin_num = str(peer.get("pin_number") or "?")
        # Split composite MCU pin labels such as "PA12/USB_DP/TIM1_ETR" and inspect every token.
        tokens = [tok.strip() for tok in re.split(r"[/\\|,\s()]+", pin_name) if tok.strip()]
        candidates_to_test = [pin_name, *tokens]
        matched_pat: str | None = None
        for token in candidates_to_test:
            for pat in pin_patterns:
                if pat.search(token):
                    matched_pat = pat.pattern
                    break
            if matched_pat:
                break
        if matched_pat:
            label = f"{peer_des}.{pin_name}"
            key = ("hard_lock_peer_pin", f"{net_str}:{label}")
            if key not in seen:
                seen.add(key)
                hits.append(
                    {
                        "code": f"hard_lock_peer_pin:{label}@{net_str}",
                        "pattern": matched_pat,
                        "evidence": f"经网络 `{net_str}` 连接到 `{peer_des}` 引脚 {peer_pin_num} (`{pin_name}`)",
                    }
                )

    return hits


def _select_best_candidate(
    source_spec: dict[str, Any],
    catalog_items: list[dict[str, Any]],
    policy: dict[str, Any],
    *,
    allow_preferred: bool,
    existing_board_lcscs: set[str],
    rel_tol: float,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    allowed_classes = {"basic", "preferred"} if allow_preferred else {"basic"}
    same_pkg_res_rejects: list[dict[str, Any]] = []
    passing: list[dict[str, Any]] = []
    src_pkg = source_spec.get("package")
    src_res = source_spec.get("resistance_ohms")

    for cand in catalog_items:
        if cand.get("part_class") not in allowed_classes:
            continue
        if cand.get("lcsc") == source_spec.get("lcsc"):
            continue
        if cand.get("package") != src_pkg:
            continue
        cand_res = cand.get("resistance_ohms")
        if src_res is None or cand_res is None or not _resistances_equal(float(src_res), float(cand_res), rel_tol):
            continue
        ok, reasons = check_replacement_non_downgrade(source_spec, cand, policy)
        if ok:
            passing.append(cand)
        else:
            same_pkg_res_rejects.append(
                {
                    "lcsc": cand.get("lcsc"),
                    "mfr": cand.get("mfr"),
                    "part_class": cand.get("part_class"),
                    "reasons": reasons,
                }
            )

    if not passing:
        return None, same_pkg_res_rejects

    def _rank(item: dict[str, Any]) -> tuple[Any, ...]:
        lcsc = str(item.get("lcsc") or "C999999999")
        num_id = int(lcsc[1:]) if lcsc.startswith("C") and lcsc[1:].isdigit() else 999_999_999
        price = item.get("price_usd")
        return (
            0 if lcsc in existing_board_lcscs else 1,
            0 if item.get("part_class") == "basic" else 1,
            float(price) if isinstance(price, (int, float)) else 999.0,
            -float(item.get("voltage_v") or 0.0),
            -float(item.get("power_mw") or 0.0),
            float(item.get("tolerance_fraction") or 1.0),
            num_id,
        )

    passing.sort(key=_rank)
    return passing[0], same_pkg_res_rejects


def _format_ohms(ohms: float | None) -> str:
    if ohms is None:
        return "?"
    if ohms == 0:
        return "0Ω"
    if ohms >= 1e6:
        return f"{ohms / 1e6:g}MΩ"
    if ohms >= 1e3:
        return f"{ohms / 1e3:g}kΩ"
    if ohms < 1:
        return f"{ohms * 1e3:g}mΩ"
    return f"{ohms:g}Ω"


def _apply_verified_lib_devices(
    plan: dict[str, Any],
    verified_devices: dict[str, dict[str, Any]],
    policy: dict[str, Any],
    *,
    allow_preferred: bool,
    profile: dict[str, Any] | None = None,
) -> list[str]:
    """Attach live lib_Device metadata, reject non-compliant source groups, and recompute bundle net savings."""
    allowed_classes = {"basic", "preferred"} if allow_preferred else {"basic"}
    resolved_profile = profile or load_pricing_profile(plan["constraints"]["profile_id"])
    warnings: list[str] = []
    # Track rejection reasons per source_lcsc so two distinct source specs targeting the same C-code
    # never falsely knock out the compliant source group.
    invalid_by_source: dict[str, str] = {}
    warned_keys: set[tuple[str, str]] = set()
    target_already_on_board: dict[str, bool] = {}

    for rep in plan["planned_replacements"]:
        src_lcsc = str(rep["source_lcsc"])
        target_lcsc = str(rep["target"]["lcsc"])
        target_already_on_board[target_lcsc] = bool(rep["target"].get("already_on_board"))
        dev = verified_devices.get(target_lcsc)
        reason: str | None = None
        if not dev or not dev.get("libraryUuid") or not dev.get("name"):
            reason = "not_found_in_eda_lib_Device"
        else:
            live_other = dev.get("otherProperty") or {}
            live_class = normalize_part_class(live_other.get("JLCPCB Part Class"))
            if live_class not in allowed_classes:
                reason = f"live_part_class_not_eligible:{live_class}"
            else:
                live_spec = extract_resistor_spec_from_eda_props(live_other, dev)
                ok, reasons = check_replacement_non_downgrade(rep["source_spec"], live_spec, policy)
                if not ok:
                    reason = f"live_spec_rejected:{';'.join(reasons)}"
                else:
                    rep["target"]["lib_verified"] = True
                    rep["target"]["library_uuid"] = dev.get("libraryUuid")
                    rep["target"]["device_uuid"] = dev.get("uuid")
                    rep["target"]["device_name"] = dev.get("name")
                    rep["target"]["live_part_class"] = live_class
                    rep["target"]["part_class"] = live_class

        if reason is not None:
            invalid_by_source.setdefault(src_lcsc, reason)
            wkey = (src_lcsc, target_lcsc)
            if wkey not in warned_keys:
                warned_keys.add(wkey)
                warnings.append(
                    f"Live EDA verification rejected {src_lcsc} -> {target_lcsc}: {reason}"
                )

    if not invalid_by_source:
        return warnings

    for dec in plan["decisions"]:
        src = str(dec.get("lcsc") or "")
        if src in invalid_by_source and dec["status"] == "PLANNED_REPLACE":
            dec["status"] = "REJECTED_LIVE_VERIFY"
            dec["reasons"].append(invalid_by_source[src])
            dec["evidence"].append(f"EDA 实机库核验未通过：{invalid_by_source[src]}")
    for grp in plan["lcsc_groups"]:
        src = str(grp.get("source_lcsc") or "")
        if src in invalid_by_source:
            grp["status"] = "REJECTED_LIVE_VERIFY"
            grp["eliminated"] = False
            grp["net_feeder_fee_saved"] = 0.0
            grp["note"] = f"EDA 实机库核验未通过：{invalid_by_source[src]}"

    # Re-evaluate bundle net savings for any surviving PLANNED_ELIMINATE groups (e.g. under jlc_cn_standard
    # when two extended reels only produced net savings by sharing a newly introduced target reel).
    surviving_by_target: dict[str, list[dict[str, Any]]] = defaultdict(list)
    live_class_by_target: dict[str, str] = {}
    for rep in plan["planned_replacements"]:
        if str(rep["source_lcsc"]) not in invalid_by_source:
            live_class_by_target[str(rep["target"]["lcsc"])] = str(rep["target"]["part_class"])
    for grp in plan["lcsc_groups"]:
        if grp.get("status") == "PLANNED_ELIMINATE" and grp.get("target_lcsc"):
            surviving_by_target[str(grp["target_lcsc"])].append(grp)

    demoted_no_savings: set[str] = set()
    currency = resolved_profile.get("currency")
    for target_lcsc, groups in sorted(surviving_by_target.items()):
        t_class = live_class_by_target.get(target_lcsc, str(groups[0].get("target_part_class") or "basic"))
        removed_fee = sum(float(g.get("source_feeder_fee") or 0.0) for g in groups)
        already_present = target_already_on_board.get(target_lcsc, False)
        added_fee = 0.0 if already_present else float(fee_for_part_class(resolved_profile, t_class) or 0.0)
        bundle_net_saved = round(removed_fee - added_fee, 4)
        if bundle_net_saved > 0.0:
            share = round(bundle_net_saved / len(groups), 4)
            for idx, grp in enumerate(groups):
                grp["target_part_class"] = t_class
                grp["net_feeder_fee_saved"] = (
                    round(bundle_net_saved - share * (len(groups) - 1), 4) if idx == len(groups) - 1 else share
                )
        else:
            joined = ", ".join(str(g["source_lcsc"]) for g in groups)
            note = (
                f"实机库核验剔除同目标其他扩展料后，消除 {joined} 可减 {removed_fee:g}，"
                f"引入新料号 {target_lcsc}（{t_class}）需增加 {added_fee:g}，换料费净节省为 0，维持原样"
            )
            for grp in groups:
                src = str(grp["source_lcsc"])
                demoted_no_savings.add(src)
                grp["eliminated"] = False
                grp["status"] = "SKIPPED_NO_SAVINGS"
                grp["net_feeder_fee_saved"] = 0.0
                grp["note"] = note
            for dec in plan["decisions"]:
                if str(dec.get("lcsc") or "") in demoted_no_savings and dec["status"] == "PLANNED_REPLACE":
                    dec["status"] = "SKIPPED_NO_SAVINGS"
                    dec["reasons"].append("zero_feeder_fee_savings_after_live_verify")
                    dec["evidence"].append(note)

    dropped_sources = set(invalid_by_source) | demoted_no_savings
    plan["planned_replacements"] = [
        rep for rep in plan["planned_replacements"] if str(rep["source_lcsc"]) not in dropped_sources
    ]

    # Recompute exact summary counts, unique part totals, formula, and profile hint after verification drops.
    after_unique_map: dict[str, dict[str, Any]] = {}
    for dec in plan["decisions"]:
        if dec["status"] == "PLANNED_REPLACE" and dec.get("target"):
            key = str(dec["target"]["lcsc"])
            p_class = str(dec["target"].get("part_class") or "unknown")
        elif dec.get("lcsc"):
            key = str(dec["lcsc"])
            p_class = str(dec.get("part_class") or "unknown")
        else:
            fp = dec.get("footprint_name") if dec.get("footprint_name") is not None else dec.get("package")
            key = f"NO_LCSC::{dec.get('mfr') or ''}::{dec.get('value') or ''}::{fp or ''}"
            p_class = str(dec.get("part_class") or "unknown")
        after_unique_map.setdefault(key, {"part_key": key, "part_class": p_class})

    after_unique_values = list(after_unique_map.values())
    saved = round(sum(float(g.get("net_feeder_fee_saved") or 0.0) for g in plan["lcsc_groups"]), 4)
    eliminated_cnt = sum(1 for g in plan["lcsc_groups"] if g.get("eliminated"))
    introduced_paid_reels = sorted(
        {
            str(r["target"]["lcsc"])
            for r in plan["planned_replacements"]
            if not r["target"].get("already_on_board")
            and (fee_for_part_class(resolved_profile, str(r["target"].get("part_class") or "")) or 0.0) > 0.0
        }
    )
    ext_unit_fee = fee_for_part_class(resolved_profile, "extended") or 0.0
    after_fee = round(float(plan["summary"]["before_feeder_fee"]) - saved, 4)
    summary = plan["summary"]
    summary["planned_replacement_count"] = len(plan["planned_replacements"])
    summary["eliminated_extended_unique_count"] = eliminated_cnt
    summary["skipped_no_savings_group_count"] = sum(
        1 for g in plan["lcsc_groups"] if g.get("status") == "SKIPPED_NO_SAVINGS"
    )
    summary["after_unique_part_count"] = len(after_unique_values)
    summary["estimated_feeder_fee_saved"] = saved
    summary["after_feeder_fee"] = after_fee
    summary["savings_formula"] = _format_savings_formula(
        eliminated_cnt,
        ext_unit_fee,
        currency,
        len(introduced_paid_reels),
        saved,
    )
    summary["alternative_profile_hint"] = _build_alternative_profile_hint(
        resolved_profile,
        after_unique_values,
        after_fee,
    )
    if not plan["planned_replacements"]:
        summary["estimated_unit_price_delta"] = None
        summary["unit_price_delta_note"] = None
    else:
        summary["estimated_unit_price_delta"] = None
        summary["unit_price_delta_note"] = (
            "经 EDA 实机库核验剔除部分候选后，器件本体价差记为 null（贴片电阻小批量本体差价通常远小于换料费，仍请以官网报价为准）。"
        )
    if not plan["planned_replacements"] or saved <= 0.0:
        summary["recommendation"] = "KEEP_ORIGINAL"
        summary["recommendation_text"] = (
            f"经 EDA 实机库核验剔除不合格候选后，当前无可节省换料费的替换项（{resolved_profile.get('profile_id')}），建议维持原样。"
        )
    else:
        summary["recommendation"] = "APPLY_VARIANT"
        summary["recommendation_text"] = (
            f"经 EDA 实机库核验后，建议替换 {len(plan['planned_replacements'])} 颗电阻，消除 "
            f"{eliminated_cnt} 种扩展库料号，预计节省换料费 {saved:g} {currency}。"
        )
    plan["warnings"].extend(warnings)
    return warnings


def create_plan(
    scan_report: dict[str, Any],
    *,
    profile_ref: str | Path | None = None,
    policy_path: str | Path | None = None,
    catalog_path: str | Path | None = None,
    board_qty: int = 5,
    locked_designators: set[str] | list[str] | None = None,
    locked_lcscs: set[str] | list[str] | None = None,
    allow_preferred: bool = True,
    role_annotations: dict[str, dict[str, Any]] | None = None,
    planned_at: str | None = None,
) -> dict[str, Any]:
    """Build a strictly non-downgrading, whole-order-deduplicated SMT replacement plan."""
    if board_qty < 1:
        raise ValueError("board_qty must be >= 1.")

    resolved_profile_ref = (
        profile_ref
        if profile_ref is not None
        else ((scan_report.get("pricing") or {}).get("profile_id") or "jlc_cn_economy")
    )
    profile = load_pricing_profile(resolved_profile_ref)
    policy = load_safety_policy(policy_path)
    catalog = load_catalog_snapshot(catalog_path)
    catalog_items: list[dict[str, Any]] = list(catalog.get("items") or [])

    supported_packages = set(policy.get("supported_packages") or ("0402", "0603", "0805"))
    non_dg = policy.get("non_downgrade") or {}
    required_fields = list(
        non_dg.get("required_fields_resistor")
        or ("package", "resistance_ohms", "tolerance_fraction", "power_mw", "voltage_v")
    )
    rel_tol = float(non_dg.get("resistance_rel_tol", 1.0e-6))
    precision_tol_cap = non_dg.get("reject_tolerance_at_or_below")
    precision_tol_cap_f = float(precision_tol_cap) if precision_tol_cap is not None else None
    blocked_keywords = list(policy.get("blocked_part_keywords") or [])
    pin_patterns = [re.compile(p, re.IGNORECASE) for p in (policy.get("hard_lock_pin_name_patterns") or ())]
    net_patterns = [re.compile(p, re.IGNORECASE) for p in (policy.get("hard_lock_net_name_patterns") or ())]

    locked_des_set = {str(d).strip().upper() for d in (locked_designators or ()) if str(d).strip()}
    locked_lcsc_set = {
        cid for raw in (locked_lcscs or ()) if (cid := normalize_lcsc_id(raw)) is not None
    }
    roles_by_des = {
        str(k).strip().upper(): v for k, v in (role_annotations or {}).items() if isinstance(v, dict)
    }

    components: list[dict[str, Any]] = list(scan_report.get("components") or [])
    unique_parts_before: list[dict[str, Any]] = list(scan_report.get("unique_parts") or [])
    existing_board_lcscs = {
        str(u["lcsc"]) for u in unique_parts_before if u.get("lcsc")
    }
    catalog_by_lcsc = {str(item["lcsc"]): item for item in catalog_items if item.get("lcsc")}

    before_fees = calculate_feeder_fees(unique_parts_before, profile)
    decisions: list[dict[str, Any]] = []
    warnings: list[str] = []

    resolved_planned_at = planned_at or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    for stale_label, stale_raw in (
        ("离线目录快照", catalog.get("snapshot_date")),
        (f"计费配置 `{profile.get('profile_id')}`", profile.get("verified_date")),
    ):
        stale_warn = _check_date_staleness(stale_label, stale_raw, resolved_planned_at)
        if stale_warn:
            warnings.append(stale_warn)

    if catalog.get("unknown_stock_count"):
        warnings.append(
            f"离线目录快照（{catalog.get('snapshot_date')}）中 {catalog.get('unknown_stock_count')}/"
            f"{catalog.get('total_items')} 颗料号无实时库存字段（stock=null 代表未知而非缺货），下单前请核对实时库存。"
        )

    ext_res_schematics_by_des: dict[str, set[str]] = defaultdict(set)
    for comp in components:
        if comp.get("is_resistor") and str(comp.get("part_class") or "unknown") == "extended":
            du = str(comp.get("designator") or "").strip().upper()
            if du:
                ext_res_schematics_by_des[du].add(str(comp.get("schematic_name") or "default"))
    dup_cross_schematic_des = {
        du: sorted(schs) for du, schs in sorted(ext_res_schematics_by_des.items()) if len(schs) > 1
    }
    for du, schs in dup_cross_schematic_des.items():
        warnings.append(
            f"检测到跨原理图重名扩展电阻位号 `{du}`（同时出现在 {', '.join(schs)}）；"
            "因首版锁定与角色标注按裸位号索引，为防跨板误锁/误放，已全部转 `PENDING_REVIEW`。"
        )

    for comp in components:
        des = str(comp.get("designator") or "")
        des_upper = des.upper()
        lcsc = comp.get("lcsc")
        part_class = str(comp.get("part_class") or "unknown")
        role_info = roles_by_des.get(des_upper)

        decision: dict[str, Any] = {
            "designator": des,
            "unique_id": comp.get("unique_id"),
            "schematic_name": comp.get("schematic_name"),
            "page_name": comp.get("page_name"),
            "primitive_id": comp.get("primitive_id"),
            "lcsc": lcsc,
            "mfr": comp.get("mfr"),
            "value": comp.get("value"),
            "footprint_name": comp.get("footprint_name"),
            "package": (comp.get("spec") or {}).get("package") or comp.get("supplier_footprint") or comp.get("footprint_name"),
            "part_class": part_class,
            "is_resistor": bool(comp.get("is_resistor")),
            "role": role_info.get("role") if role_info else None,
            "status": "",
            "reasons": [],
            "evidence": [],
            "source_spec": comp.get("spec"),
            "target": None,
            "rejected_candidates": [],
        }

        if part_class in ("basic", "preferred"):
            decision["status"] = "KEEP_ALREADY_PREFERRED"
            decision["reasons"].append(f"already_{part_class}")
            decisions.append(decision)
            continue

        if part_class == "unknown":
            decision["status"] = "PENDING_REVIEW"
            decision["reasons"].append("unknown_part_class")
            decision["evidence"].append("器件缺少 JLCPCB Part Class 分类，需人工确认是否收取换料费")
            decisions.append(decision)
            continue

        if not comp.get("is_resistor"):
            decision["status"] = "OUT_OF_SCOPE"
            decision["reasons"].append("non_resistor")
            decisions.append(decision)
            continue

        if not lcsc:
            decision["status"] = "PENDING_REVIEW"
            decision["reasons"].append("missing_lcsc_id")
            decision["evidence"].append("缺少立创编号（Supplier Part），无法按去重料号核算换料费")
            decisions.append(decision)
            continue

        if des_upper in dup_cross_schematic_des:
            sch_list_txt = ", ".join(dup_cross_schematic_des[des_upper])
            decision["status"] = "PENDING_REVIEW"
            decision["reasons"].append(f"cross_schematic_duplicate_designator:{sch_list_txt}")
            decision["evidence"].append(
                f"位号 `{des}` 同时出现在多张原理图（{sch_list_txt}），首版锁定/角色标注按裸位号索引，为避免跨板串扰已转人工复核"
            )
            decisions.append(decision)
            continue

        # Evaluate deterministic safety checks BEFORE optional LLM role input so an LLM can never unlock a hard lock.
        if des_upper in locked_des_set:
            decision["status"] = "LOCKED_BY_USER"
            decision["reasons"].append("user_locked_designator")
            decision["evidence"].append(f"用户显式锁定禁止替换位号 `{des}`")
            decisions.append(decision)
            continue

        if lcsc in locked_lcsc_set:
            decision["status"] = "LOCKED_BY_USER"
            decision["reasons"].append("user_locked_lcsc")
            decision["evidence"].append(f"用户显式锁定禁止替换料号 `{lcsc}`")
            decisions.append(decision)
            continue

        spec = comp.get("spec") or {}
        kw_hits = _find_blocked_keywords(
            [
                comp.get("mfr"),
                comp.get("value"),
                comp.get("lcsc_part_name"),
                comp.get("footprint_name"),
                spec.get("resistor_type"),
                spec.get("description"),
            ],
            blocked_keywords,
        )
        if kw_hits:
            decision["status"] = "REJECTED_SAFETY"
            decision["reasons"].append(f"blocked_keyword:{','.join(kw_hits)}")
            decision["evidence"].append(f"器件型号或描述命中禁用特殊电阻关键词：{', '.join(kw_hits)}")
            decisions.append(decision)
            continue

        lock_hits = _check_hard_locks(comp, pin_patterns, net_patterns)
        if lock_hits:
            decision["status"] = "REJECTED_SAFETY"
            decision["reasons"].extend(h["code"] for h in lock_hits)
            decision["evidence"].extend(h["evidence"] for h in lock_hits)
            if role_info and role_info.get("lock_recommended") is False:
                decision["evidence"].append("注：大模型角色标注未建议锁定，但已被确定性高危引脚硬锁覆盖")
            decisions.append(decision)
            continue

        pkg = spec.get("package")
        if pkg not in supported_packages:
            raw_pkg = comp.get("supplier_footprint") or comp.get("footprint_name") or "未知"
            decision["status"] = "OUT_OF_SCOPE"
            decision["reasons"].append(f"unsupported_package:{raw_pkg}")
            decision["evidence"].append(
                f"封装 `{raw_pkg}` 不在首版支持范围（{', '.join(sorted(supported_packages))}）内"
            )
            decisions.append(decision)
            continue

        missing_fields = [f for f in required_fields if spec.get(f) is None]
        if missing_fields or spec.get("parse_warnings"):
            decision["status"] = "PENDING_REVIEW"
            if missing_fields:
                decision["reasons"].append(f"missing_required_spec:{','.join(missing_fields)}")
                advisory_msg = (
                    f"缺少关键额定参数（{', '.join(missing_fields)}），按安全规则绝不推断猜数、暂不自动替换（原料号照常计入当前换料费估算）"
                )
                if not spec.get("parse_warnings") and set(missing_fields) <= {"power_mw", "voltage_v"}:
                    partial_matches = [
                        cand
                        for cand in catalog_items
                        if cand.get("part_class") in ({"basic", "preferred"} if allow_preferred else {"basic"})
                        and cand.get("package") == pkg
                        and cand.get("resistance_ohms") is not None
                        and spec.get("resistance_ohms") is not None
                        and _resistances_equal(float(spec["resistance_ohms"]), float(cand["resistance_ohms"]), rel_tol)
                        and all(cand.get(f) is not None for f in required_fields)
                        and not _find_blocked_keywords(
                            [cand.get("mfr"), cand.get("resistor_type"), cand.get("description")],
                            blocked_keywords,
                        )
                        and (
                            spec.get("tolerance_fraction") is None
                            or float(cand["tolerance_fraction"]) <= float(spec["tolerance_fraction"]) + 1e-12
                        )
                    ]
                    if partial_matches:
                        partial_matches.sort(key=lambda x: (0 if x.get("part_class") == "basic" else 1, -float(x.get("voltage_v") or 0), -float(x.get("power_mw") or 0)))
                        top = partial_matches[0]
                        decision["advisory_candidate_if_verified"] = {
                            "lcsc": top["lcsc"],
                            "mfr": top.get("mfr"),
                            "part_class": top.get("part_class"),
                            "power_mw": top.get("power_mw"),
                            "voltage_v": top.get("voltage_v"),
                            "tolerance_fraction": top.get("tolerance_fraction"),
                            "fields_to_verify": missing_fields,
                        }
                        advisory_msg += (
                            f"；若人工核对规格书确认 {', '.join(missing_fields)} 不高于候选 `{top['lcsc']}`"
                            f"（{top['power_mw']:g}mW / {top['voltage_v']:g}V，{top['part_class']}），可考虑人工替换"
                        )
                decision["evidence"].append(advisory_msg)
            for pw in spec.get("parse_warnings") or ():
                decision["reasons"].append(f"spec_parse_warning:{pw}")
                decision["evidence"].append(f"规格解析存在字段冲突：{pw}")
            decisions.append(decision)
            continue

        src_tol_val = spec.get("tolerance_fraction")
        if precision_tol_cap_f is not None and src_tol_val is not None and float(src_tol_val) <= precision_tol_cap_f + 1e-12:
            decision["status"] = "REJECTED_SAFETY"
            decision["reasons"].append(
                f"precision_tolerance_numeric:{float(src_tol_val)*100:g}%<={precision_tol_cap_f*100:g}%"
            )
            decision["evidence"].append(
                f"数值公差 ±{float(src_tol_val)*100:g}% 达到精密电阻硬保护阈值（≤±{precision_tol_cap_f*100:g}%），拒换转人工"
            )
            decisions.append(decision)
            continue

        # Evaluate deterministic candidate non-downgrade gate before soft LLM role lock so physics-based
        # rejections (e.g. 200V -> 75V voltage downgrade) always retain deterministic evidence.
        best, rejects = _select_best_candidate(
            spec,
            catalog_items,
            policy,
            allow_preferred=allow_preferred,
            existing_board_lcscs=existing_board_lcscs,
            rel_tol=rel_tol,
        )
        decision["rejected_candidates"] = rejects[:10]
        if best is None:
            decision["status"] = "NO_SAFE_CANDIDATE"
            decision["reasons"].append("no_non_downgrade_candidate_in_snapshot")
            if rejects:
                summary_rej = "; ".join(f"{r['lcsc']}({','.join(r['reasons'])})" for r in rejects[:5])
                decision["evidence"].append(
                    f"快照中同封装同阻值候选均未通过不降级闸门：{summary_rej}"
                )
            else:
                decision["evidence"].append(
                    f"离线快照（{catalog.get('snapshot_date')}）中无 {pkg} {_format_ohms(spec.get('resistance_ohms'))} 的可用基础/优选候选"
                )
            decisions.append(decision)
            continue

        if role_info and role_info.get("lock_recommended") is True:
            decision["status"] = "LOCKED_BY_ROLE"
            decision["reasons"].append(f"role_locked:{role_info.get('role') or 'critical'}")
            reason_text = role_info.get("reason") or "大模型结合网表上下文判定为关键电路角色"
            decision["evidence"].append(str(reason_text))
            decisions.append(decision)
            continue

        decision["status"] = "ELIGIBLE"
        decision["target"] = {
            "lcsc": best["lcsc"],
            "mfr": best.get("mfr"),
            "package": best.get("package"),
            "resistance_ohms": best.get("resistance_ohms"),
            "tolerance_fraction": best.get("tolerance_fraction"),
            "power_mw": best.get("power_mw"),
            "voltage_v": best.get("voltage_v"),
            "part_class": best.get("part_class"),
            "price_usd": best.get("price_usd"),
            "stock": best.get("stock"),
            "already_on_board": best["lcsc"] in existing_board_lcscs,
            "lib_verified": False,
        }
        decisions.append(decision)

    # Whole-order deduplicated LCSC elimination check.
    ext_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for dec in decisions:
        if dec["part_class"] == "extended" and dec["lcsc"]:
            ext_groups[str(dec["lcsc"])].append(dec)

    fully_eligible_by_target: dict[str, list[str]] = defaultdict(list)
    group_records: dict[str, dict[str, Any]] = {}

    for src_lcsc, members in sorted(ext_groups.items()):
        eligible = [m for m in members if m["status"] == "ELIGIBLE"]
        blockers = [m for m in members if m["status"] != "ELIGIBLE"]
        is_res_group = any(m["is_resistor"] for m in members)
        src_fee = fee_for_part_class(profile, "extended") or 0.0

        rec: dict[str, Any] = {
            "source_lcsc": src_lcsc,
            "mfr": members[0].get("mfr"),
            "value": members[0].get("value"),
            "package": members[0].get("package"),
            "is_resistor": is_res_group,
            "total_instances": len(members),
            "eligible_instances": len(eligible),
            "designators": [m["designator"] for m in members],
            "blocking_designators": [
                {"designator": b["designator"], "status": b["status"], "reasons": list(b["reasons"])}
                for b in blockers
            ],
            "target_lcsc": None,
            "target_mfr": None,
            "target_part_class": None,
            "source_feeder_fee": src_fee,
            "net_feeder_fee_saved": 0.0,
            "eliminated": False,
            "status": "",
            "note": "",
        }

        if not eligible:
            if not is_res_group:
                rec["status"] = "OUT_OF_SCOPE"
                rec["note"] = "非贴片电阻，不在首版自动替换范围内"
            else:
                rec["status"] = "BLOCKED_ALL"
                rec["note"] = "该料号全部位号均因锁定、安全拦截、缺参或无合格候选而保留"
        elif blockers:
            rec["status"] = "SKIPPED_PARTIAL_LOCK"
            blocker_names = ", ".join(b["designator"] for b in blockers)
            rec["note"] = (
                f"同料号 {src_lcsc} 在 {blocker_names} 处无法替换（残留 {len(blockers)}/{len(members)} 处）；"
                f"若仅替换其余位号，BOM 仍保留该料号，换料费节省为 0"
            )
            for m in eligible:
                m["status"] = "SKIPPED_PARTIAL_LOCK"
                m["reasons"].append(f"partial_elimination_blocked_by:{','.join(b['designator'] for b in blockers)}")
                m["evidence"].append(rec["note"])
        else:
            unique_target_lcscs = sorted({str(m["target"]["lcsc"]) for m in eligible if m.get("target")})
            if len(unique_target_lcscs) != 1:
                rec["status"] = "PENDING_REVIEW"
                rec["note"] = (
                    f"同料号 {src_lcsc} 在不同位号上解析出多个不同目标候选（{', '.join(unique_target_lcscs)}），"
                    "可能存在手动覆盖实例属性，已拦截转人工复核"
                )
                for m in eligible:
                    m["status"] = "PENDING_REVIEW"
                    m["reasons"].append("inconsistent_targets_within_same_lcsc_group")
                    m["evidence"].append(rec["note"])
            else:
                target = eligible[0]["target"]
                assert target is not None
                rec["target_lcsc"] = target["lcsc"]
                rec["target_mfr"] = target.get("mfr")
                rec["target_part_class"] = target.get("part_class")
                fully_eligible_by_target[str(target["lcsc"])].append(src_lcsc)

        group_records[src_lcsc] = rec

    # Net savings grouped by target_lcsc to account cleanly for newly introduced target reel fees
    # as well as multi-extended-reel consolidation under standard pricing profiles.
    for target_lcsc, src_lcscs in sorted(fully_eligible_by_target.items()):
        target_class = str(group_records[src_lcscs[0]]["target_part_class"])
        removed_fee = sum(float(group_records[cid]["source_feeder_fee"]) for cid in src_lcscs)
        already_present = target_lcsc in existing_board_lcscs
        added_fee = 0.0 if already_present else float(fee_for_part_class(profile, target_class) or 0.0)
        bundle_net_saved = round(removed_fee - added_fee, 4)

        if bundle_net_saved > 0.0:
            per_group_share = round(bundle_net_saved / len(src_lcscs), 4)
            for idx, cid in enumerate(src_lcscs):
                rec = group_records[cid]
                rec["eliminated"] = True
                rec["status"] = "PLANNED_ELIMINATE"
                rec["net_feeder_fee_saved"] = (
                    round(bundle_net_saved - per_group_share * (len(src_lcscs) - 1), 4)
                    if idx == len(src_lcscs) - 1
                    else per_group_share
                )
                if added_fee > 0.0 and len(src_lcscs) > 1:
                    rec["note"] = (
                        f"与 {', '.join(x for x in src_lcscs if x != cid)} 合并为同一 {target_class} 料号 {target_lcsc}，"
                        f"合并后净省换料费 {bundle_net_saved:g} {profile.get('currency')}"
                    )
                elif already_present:
                    rec["note"] = (
                        f"全组 {rec['total_instances']} 处合并复用板上既有 {target_class} 料号 {target_lcsc}，"
                        f"净消除换料费 {rec['net_feeder_fee_saved']:g} {profile.get('currency')}"
                    )
                else:
                    rec["note"] = (
                        f"全组 {rec['total_instances']} 处替换为 {target_class} 料号 {target_lcsc}，"
                        f"净消除换料费 {rec['net_feeder_fee_saved']:g} {profile.get('currency')}"
                    )
                for m in ext_groups[cid]:
                    m["status"] = "PLANNED_REPLACE"
        else:
            joined_sources = ", ".join(src_lcscs)
            note = (
                f"当前计费口径（{profile.get('profile_id')}）下消除 {joined_sources} 可减 {removed_fee:g}，"
                f"但引入新料号 {target_lcsc}（{target_class}）需增加 {added_fee:g}，换料费净节省为 0，维持原样"
            )
            for cid in src_lcscs:
                rec = group_records[cid]
                rec["eliminated"] = False
                rec["status"] = "SKIPPED_NO_SAVINGS"
                rec["net_feeder_fee_saved"] = 0.0
                rec["note"] = note
                for m in ext_groups[cid]:
                    m["status"] = "SKIPPED_NO_SAVINGS"
                    m["reasons"].append("zero_feeder_fee_savings_under_profile")
                    m["evidence"].append(note)

    planned_replacements: list[dict[str, Any]] = []
    unit_price_delta_sum = 0.0
    unit_price_all_known = True
    fx = float(profile.get("usd_to_cny_ref") or 1.0)

    for dec in decisions:
        if dec["status"] != "PLANNED_REPLACE":
            continue
        target = dec["target"]
        assert target is not None
        src_cat = catalog_by_lcsc.get(str(dec["lcsc"]))
        src_price_usd = src_cat.get("price_usd") if src_cat else None
        tgt_price_usd = target.get("price_usd")
        if isinstance(src_price_usd, (int, float)) and isinstance(tgt_price_usd, (int, float)):
            unit_price_delta_sum += (float(tgt_price_usd) - float(src_price_usd)) * fx * board_qty
        else:
            unit_price_all_known = False
        planned_replacements.append(
            {
                "designator": dec["designator"],
                "unique_id": dec["unique_id"],
                "schematic_name": dec["schematic_name"],
                "page_name": dec["page_name"],
                "primitive_id": dec["primitive_id"],
                "source_lcsc": dec["lcsc"],
                "source_mfr": dec["mfr"],
                "source_spec": dec["source_spec"],
                "target": dict(target),
            }
        )

    planned_replacements.sort(key=lambda r: (r["schematic_name"] or "", designator_sort_key(r["designator"])))
    after_unique_map: dict[str, dict[str, Any]] = {}
    planned_by_uid = {(r["schematic_name"], r["unique_id"]): r for r in planned_replacements}
    for comp in components:
        rep = planned_by_uid.get((comp.get("schematic_name"), comp.get("unique_id")))
        if rep:
            key = rep["target"]["lcsc"]
            p_class = rep["target"]["part_class"]
        elif comp.get("lcsc"):
            key = comp["lcsc"]
            p_class = comp.get("part_class", "unknown")
        else:
            key = f"NO_LCSC::{comp.get('mfr') or ''}::{comp.get('value') or ''}::{comp.get('footprint_name') or ''}"
            p_class = comp.get("part_class", "unknown")
        after_unique_map.setdefault(key, {"part_key": key, "part_class": p_class})

    after_fees = calculate_feeder_fees(list(after_unique_map.values()), profile)
    feeder_fee_saved = round(
        float(before_fees["estimated_feeder_fee_total"]) - float(after_fees["estimated_feeder_fee_total"]),
        4,
    )
    eliminated_cnt = sum(1 for g in group_records.values() if g["eliminated"])
    introduced_paid_reels = sorted(
        {
            r["target"]["lcsc"]
            for r in planned_replacements
            if not r["target"].get("already_on_board")
            and (fee_for_part_class(profile, str(r["target"].get("part_class") or "")) or 0.0) > 0.0
        }
    )
    ext_unit_fee = fee_for_part_class(profile, "extended") or 0.0
    savings_formula = _format_savings_formula(
        eliminated_cnt,
        ext_unit_fee,
        profile.get("currency"),
        len(introduced_paid_reels),
        feeder_fee_saved,
    )
    alternative_profile_hint = _build_alternative_profile_hint(
        profile,
        list(after_unique_map.values()),
        float(after_fees["estimated_feeder_fee_total"]),
    )

    recommendation = "APPLY_VARIANT" if (planned_replacements and feeder_fee_saved > 0.0) else "KEEP_ORIGINAL"
    recommendation_text = (
        f"建议派生低成本副本：替换 {len(planned_replacements)} 颗电阻，消除 "
        f"{eliminated_cnt} 种扩展库料号，预计节省换料费 {feeder_fee_saved:g} {profile.get('currency')}（按单换料费，不含阻容本体单价差）。"
        if recommendation == "APPLY_VARIANT"
        else "当前约束与计费口径下无法消除任何换料费，建议维持原工程不动、一颗不换。"
    )

    lcsc_groups = sorted(
        group_records.values(),
        key=lambda g: (
            0 if g["eliminated"] else (1 if g["is_resistor"] else 2),
            designator_sort_key(g["designators"][0]) if g["designators"] else ("", 0, ""),
        ),
    )

    return {
        "schema_version": "0.1",
        "tool_version": __version__,
        "planned_at": resolved_planned_at,
        "project": {
            "uuid": (scan_report.get("project") or {}).get("uuid"),
            "friendlyName": (scan_report.get("project") or {}).get("friendlyName"),
            "source_path": (scan_report.get("project") or {}).get("source_path"),
        },
        "constraints": {
            "profile_id": profile.get("profile_id"),
            "profile_display_name": profile.get("display_name"),
            "profile_verified_date": profile.get("verified_date"),
            "currency": profile.get("currency"),
            "board_qty": board_qty,
            "allow_preferred": allow_preferred,
            "locked_designators": sorted(locked_des_set, key=designator_sort_key),
            "locked_lcscs": sorted(locked_lcsc_set),
            "has_role_annotations": bool(roles_by_des),
        },
        "catalog": {
            "snapshot_date": catalog.get("snapshot_date"),
            "source": catalog.get("source"),
            "total_items": catalog.get("total_items"),
        },
        "policy_version": policy.get("version"),
        "summary": {
            "recommendation": recommendation,
            "recommendation_text": recommendation_text,
            "planned_replacement_count": len(planned_replacements),
            "eliminated_extended_unique_count": sum(1 for g in lcsc_groups if g["eliminated"]),
            "skipped_partial_lock_group_count": sum(1 for g in lcsc_groups if g["status"] == "SKIPPED_PARTIAL_LOCK"),
            "skipped_no_savings_group_count": sum(1 for g in lcsc_groups if g["status"] == "SKIPPED_NO_SAVINGS"),
            "rejected_safety_component_count": sum(1 for d in decisions if d["status"] == "REJECTED_SAFETY"),
            "locked_by_user_component_count": sum(1 for d in decisions if d["status"] == "LOCKED_BY_USER"),
            "locked_by_role_component_count": sum(1 for d in decisions if d["status"] == "LOCKED_BY_ROLE"),
            "pending_review_component_count": sum(1 for d in decisions if d["status"] == "PENDING_REVIEW"),
            "no_safe_candidate_component_count": sum(1 for d in decisions if d["status"] == "NO_SAFE_CANDIDATE"),
            "before_unique_part_count": before_fees["total_unique_parts"],
            "after_unique_part_count": after_fees["total_unique_parts"],
            "before_feeder_fee": before_fees["estimated_feeder_fee_total"],
            "after_feeder_fee": after_fees["estimated_feeder_fee_total"],
            "estimated_feeder_fee_saved": feeder_fee_saved,
            "savings_formula": savings_formula,
            "alternative_profile_hint": alternative_profile_hint,
            "estimated_unit_price_delta": (
                round(unit_price_delta_sum, 4) if (planned_replacements and unit_price_all_known) else None
            ),
            "unit_price_delta_note": (
                None
                if (not planned_replacements or unit_price_all_known)
                else "部分原扩展料号无快照单价，器件本体价差记为 null（贴片电阻小批量本体差价通常远小于换料费，仍请以官网报价为准）。"
            ),
            "targets_live_verified": False,
        },
        "quote_disclaimer": (
            f"估算基于计费配置 `{profile.get('profile_id')}`（核对日期 `{profile.get('verified_date')}`）"
            f"与离线电阻快照（日期 `{catalog.get('snapshot_date')}`）；正式下单前请以嘉立创 SMT 官网实时报价与库存为准。"
        ),
        "warnings": warnings,
        "planned_replacements": planned_replacements,
        "lcsc_groups": lcsc_groups,
        "decisions": decisions,
    }


def verify_plan_targets_in_eda(
    cli_path: str | Path,
    plan: dict[str, Any],
    *,
    policy_path: str | Path | None = None,
    session_id: str | None = None,
    project_path: str | Path | None = None,
    headless: bool = False,
) -> dict[str, Any]:
    """Query JLCEDA Pro `eda.lib_Device.getByLcscIds` to verify each planned replacement target."""
    target_ids = sorted({rep["target"]["lcsc"] for rep in plan.get("planned_replacements") or []})
    if not target_ids:
        plan["summary"]["targets_live_verified"] = True
        return plan

    policy = load_safety_policy(policy_path)
    profile = load_pricing_profile(plan["constraints"]["profile_id"])
    allow_preferred = bool(plan["constraints"].get("allow_preferred", True))
    src_path = project_path or (plan.get("project") or {}).get("source_path")

    if src_path is not None and session_id is None:
        # Open an isolated throwaway copy so two-way sync never touches older .eprj3/.ecfg metadata on disk.
        with temp_project_copy(src_path) as (_, ro_manifest):
            with eda_session(
                cli_path,
                project_path=ro_manifest,
                headless=headless,
                reuse_existing=False,
            ) as (sid, _):
                verified = fetch_lib_devices(cli_path, sid, target_ids, timeout_ms=45000)
    else:
        with eda_session(cli_path, project_path=src_path, session_id=session_id, headless=headless) as (sid, _):
            verified = fetch_lib_devices(cli_path, sid, target_ids, timeout_ms=45000)

    _apply_verified_lib_devices(
        plan,
        verified,
        policy,
        allow_preferred=allow_preferred,
        profile=profile,
    )
    plan["summary"]["targets_live_verified"] = True
    return plan


def render_plan_markdown(plan: dict[str, Any]) -> str:
    """Format a replacement plan as a readable Chinese Markdown decision memo."""
    proj = plan.get("project") or {}
    constraints = plan.get("constraints") or {}
    summary = plan.get("summary") or {}
    currency = constraints.get("currency") or ""
    lines = [
        f"# SMT 换料优化方案：{proj.get('friendlyName') or '未命名工程'}",
        "",
        f"- **结论**：`{summary.get('recommendation')}` — {summary.get('recommendation_text')}",
        f"- **计费口径**：{constraints.get('profile_display_name')}（`{constraints.get('profile_id')}`，核对日期 `{constraints.get('profile_verified_date')}`，板数 `{constraints.get('board_qty')}`）",
        f"- **目录快照**：`{plan.get('catalog', {}).get('snapshot_date')}`（共 {plan.get('catalog', {}).get('total_items')} 颗基础/优选电阻）",
        f"- **换料费估算**：{summary.get('before_feeder_fee')} → **{summary.get('after_feeder_fee')} {currency}**（预计节省 **{summary.get('estimated_feeder_fee_saved')} {currency}**；{summary.get('savings_formula') or '仅计按单换料费，不含阻容本体单价差'}）",
        f"- **用户锁定**：位号 `{', '.join(constraints.get('locked_designators') or []) or '无'}` / 料号 `{', '.join(constraints.get('locked_lcscs') or []) or '无'}`",
        f"- **目标料号 EDA 实机核验**：{'已核验' if summary.get('targets_live_verified') else '未联网核验（可执行 `apply` 或加 `--verify-targets` 核验）'}",
        "",
    ]

    reps = plan.get("planned_replacements") or []
    if reps:
        lines.extend(
            [
                "## 计划替换清单",
                "",
                "| 位号 | 原料号 | 原规格 | 目标料号 | 目标型号 | 目标分类 | 目标规格 |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for rep in reps:
            s = rep.get("source_spec") or {}
            t = rep.get("target") or {}
            s_tol = _fmt_spec_num(s["tolerance_fraction"] * 100, "%") if s.get("tolerance_fraction") is not None else "?"
            t_tol = _fmt_spec_num(t["tolerance_fraction"] * 100, "%") if t.get("tolerance_fraction") is not None else "?"
            s_txt = f"{s.get('package') or '?'} {_format_ohms(s.get('resistance_ohms'))} ±{s_tol} {_fmt_spec_num(s.get('power_mw'), 'mW')} {_fmt_spec_num(s.get('voltage_v'), 'V')}"
            t_txt = f"{t.get('package') or '?'} {_format_ohms(t.get('resistance_ohms'))} ±{t_tol} {_fmt_spec_num(t.get('power_mw'), 'mW')} {_fmt_spec_num(t.get('voltage_v'), 'V')}"
            lines.append(
                f"| `{rep['designator']}` | `{rep['source_lcsc']}` | {s_txt} | `{t['lcsc']}` | {t.get('mfr') or '-'} | {t.get('part_class')} | {t_txt} |"
            )
        lines.append("")

    res_groups = [g for g in plan.get("lcsc_groups") or [] if g.get("is_resistor")]
    if res_groups:
        lines.extend(
            [
                "## 扩展库电阻去重料号核算",
                "",
                "| 原料号 | 值/封装 | 位号（可换/总数） | 状态 | 净省换料费 | 说明 |",
                "|---|---|---|---|---:|---|",
            ]
        )
        for grp in res_groups:
            des_str = ", ".join(grp.get("designators") or [])
            lines.append(
                f"| `{grp['source_lcsc']}` | {grp.get('value') or '-'} / {grp.get('package') or '-'} | "
                f"{des_str} ({grp['eligible_instances']}/{grp['total_instances']}) | `{grp['status']}` | "
                f"{grp['net_feeder_fee_saved']} {currency} | {grp['note']} |"
            )
        lines.append("")

    audit_rows = [
        d
        for d in plan.get("decisions") or []
        if d.get("is_resistor")
        and d.get("status")
        in (
            "REJECTED_SAFETY",
            "LOCKED_BY_USER",
            "LOCKED_BY_ROLE",
            "PENDING_REVIEW",
            "NO_SAFE_CANDIDATE",
            "SKIPPED_PARTIAL_LOCK",
            "SKIPPED_NO_SAVINGS",
            "REJECTED_LIVE_VERIFY",
        )
    ]
    if audit_rows:
        lines.extend(
            [
                "## 拒换 / 跳过 / 待复核审计证据",
                "",
                "| 位号 | 料号 | 状态 | 原因 / 证据 |",
                "|---|---|---|---|",
            ]
        )
        for row in audit_rows:
            ev = "；".join(row.get("evidence") or row.get("reasons") or [])
            lines.append(f"| `{row['designator']}` | `{row.get('lcsc') or '-'}` | `{row['status']}` | {ev} |")
        lines.append("")

    if summary.get("alternative_profile_hint"):
        lines.append(f"- **工艺档位对比提示**：{summary['alternative_profile_hint']['message']}")
    if summary.get("unit_price_delta_note"):
        lines.append(f"- **本体价差提示**：{summary['unit_price_delta_note']}")
    for warn in plan.get("warnings") or ():
        lines.append(f"- **提示**：{warn}")
    lines.append("")
    lines.append(f"> {plan.get('quote_disclaimer')}")
    return "\n".join(lines) + "\n"
