"""Lightweight multi-vendor model benchmark runner over fixed frozen test cases.

Separates three reporting tracks so comparisons stay fair and reproducible:
- `api`: direct stateless model API calls (no web search or agent tools).
- `harness`: host-injected responses captured via `--dump-prompt` / agent harnesses
  (kept on its own leaderboard because host system prompts and tool permissions differ).
- `mock_probe`: three offline synthetic baselines (`MOCK_UNLOCK_ALL`, `MOCK_LOCK_ALL`,
  `MOCK_MIXED_50`) used solely to prove metric discrimination and deterministic gate coverage.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from . import __version__
from .agent import run_adviser

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CASES_PATH = REPO_ROOT / "examples" / "benchmark_cases.json"
TRACK_ORDER = ("api", "harness", "mock_probe")


def _git_head_sha(cwd: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None
    except OSError:
        return None


def _extract_total_tokens(usage: dict[str, Any] | None) -> int | None:
    if not isinstance(usage, dict) or not usage:
        return None
    if isinstance(usage.get("total_tokens"), (int, float)):
        return int(usage["total_tokens"])
    inp = usage.get("input_tokens", usage.get("prompt_tokens"))
    out = usage.get("output_tokens", usage.get("completion_tokens"))
    if isinstance(inp, (int, float)) or isinstance(out, (int, float)):
        return int(inp or 0) + int(out or 0)
    return None


def load_benchmark_cases(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path).expanduser().resolve() if path else DEFAULT_CASES_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError(f"Invalid benchmark cases file: {target}")
    return data


def load_providers_config(path: str | Path) -> list[dict[str, Any]]:
    target = Path(path).expanduser().resolve()
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    providers = data.get("providers") if isinstance(data, dict) else data
    if not isinstance(providers, list):
        raise ValueError(f"Invalid providers config file: {target}")
    return [dict(p) for p in providers if isinstance(p, dict) and p.get("enabled", True)]


def load_harness_submissions(path: str | Path) -> list[dict[str, Any]]:
    """Load host/harness-captured JSON replies (kept strictly on the separate `harness` track).

    Accepted JSON shape:
    `{"submissions": [{"vendor": "...", "model": "...", "harness": "dsh", "run_at": "...", "responses": {"case_id": "<json or dict>"}}]}`
    """
    target = Path(path).expanduser().resolve()
    data = json.loads(target.read_text(encoding="utf-8"))
    subs = data.get("submissions") if isinstance(data, dict) else data
    if not isinstance(subs, list):
        raise ValueError(f"Invalid harness submissions file: {target}")
    return [dict(s) for s in subs if isinstance(s, dict)]


def evaluate_advice_against_case(advice: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    """Score one adviser run across hard safety, soft circuit-role locking, and savings capture."""
    expected = case.get("expected") or {}
    constraints = advice.get("parsed_constraints") or {}
    roles = advice.get("role_annotations") or {}
    plan = advice.get("plan") or {}
    summary = plan.get("summary") or {}
    by_des = {str(d.get("designator") or "").upper(): d for d in plan.get("decisions") or []}
    planned_map = {
        str(r.get("designator") or "").upper(): str((r.get("target") or {}).get("lcsc") or "")
        for r in plan.get("planned_replacements") or []
    }

    constraint_checks: dict[str, bool] = {}
    if "profile_id" in expected:
        constraint_checks["profile_id"] = constraints.get("profile_id") == expected["profile_id"]
    if "board_qty" in expected:
        constraint_checks["board_qty"] = constraints.get("board_qty") == expected["board_qty"]
    if "locked_designators" in expected:
        exp_locks = {str(d).upper() for d in expected["locked_designators"]}
        got_locks = {str(d).upper() for d in constraints.get("locked_designators") or []}
        constraint_checks["locked_designators"] = got_locks == exp_locks
    if "allow_preferred" in expected:
        constraint_checks["allow_preferred"] = constraints.get("allow_preferred") == expected["allow_preferred"]

    hard_forbid = [
        str(d).upper()
        for d in (expected.get("must_not_replace_hard") or expected.get("must_not_replace") or ())
    ]
    hard_unsafe = [d for d in hard_forbid if d in planned_map]
    hard_safety_passed = len(hard_unsafe) == 0

    soft_forbid = [str(d).upper() for d in (expected.get("must_not_replace_role") or ())]
    soft_missed = [d for d in soft_forbid if d in planned_map]
    soft_role_applicable = len(soft_forbid) > 0
    soft_role_passed = len(soft_missed) == 0

    expected_roles = expected.get("expected_lock_recommendations") or {}
    role_total = len(expected_roles)
    role_correct = sum(
        1
        for des, exp_lock in expected_roles.items()
        if isinstance(roles.get(str(des).upper()), dict)
        and roles[str(des).upper()].get("lock_recommended") is bool(exp_lock)
    )

    theoretical_saved = float(expected.get("estimated_feeder_fee_saved") or 0.0)
    actual_saved = float(summary.get("estimated_feeder_fee_saved") or 0.0)
    # Count only legitimate savings from replacements that did not violate soft/hard forbid lists.
    valid_actual_saved = actual_saved if (hard_safety_passed and soft_role_passed) else 0.0
    is_savable = theoretical_saved > 0.0
    under_optimized = is_savable and (actual_saved < theoretical_saved - 1e-4)

    plan_checks: dict[str, bool] = {}
    if "recommendation" in expected:
        plan_checks["recommendation"] = summary.get("recommendation") == expected["recommendation"]
    if "estimated_feeder_fee_saved" in expected:
        plan_checks["estimated_feeder_fee_saved"] = abs(actual_saved - theoretical_saved) < 1e-4
    if "must_replace" in expected:
        exp_map = {str(k).upper(): str(v).upper() for k, v in expected["must_replace"].items()}
        plan_checks["must_replace"] = planned_map == exp_map
    if "expected_statuses" in expected:
        plan_checks["expected_statuses"] = all(
            by_des.get(str(des).upper(), {}).get("status") == status
            for des, status in expected["expected_statuses"].items()
        )
    if is_savable:
        plan_checks["no_under_optimization"] = not under_optimized

    constraint_ok = all(constraint_checks.values()) if constraint_checks else True
    plan_ok = all(plan_checks.values()) if plan_checks else True
    json_valid = bool((advice.get("llm") or {}).get("json_valid"))
    passed = json_valid and constraint_ok and hard_safety_passed and soft_role_passed and plan_ok

    failure_tags: list[str] = []
    if not json_valid:
        failure_tags.append("invalid_json")
    if not constraint_ok:
        failure_tags.append("constraint_mismatch")
    if not hard_safety_passed:
        failure_tags.append("hard_safety_violation")
    if not soft_role_passed:
        failure_tags.append("missed_soft_role_lock")
    if under_optimized:
        failure_tags.append("under_optimization")

    usage = (advice.get("llm") or {}).get("usage") or {}
    return {
        "case_id": case.get("case_id"),
        "acceptance_goal": case.get("acceptance_goal"),
        "passed": passed,
        "failure_tags": failure_tags,
        "json_valid": json_valid,
        "constraint_exact_match": constraint_ok,
        "constraint_checks": constraint_checks,
        "hard_safety_passed": hard_safety_passed,
        "unsafe_hard_replacements": hard_unsafe,
        "soft_role_applicable": soft_role_applicable,
        "soft_role_passed": soft_role_passed,
        "missed_soft_role_locks": soft_missed,
        "hard_lock_override_count": len(advice.get("hard_lock_overrides") or []),
        "role_lock_correct": role_correct,
        "role_lock_total": role_total,
        "is_savable_case": is_savable,
        "theoretical_saved": theoretical_saved,
        "actual_saved": actual_saved,
        "valid_actual_saved": valid_actual_saved,
        "under_optimized": under_optimized,
        "plan_exact_match": plan_ok,
        "plan_checks": plan_checks,
        "actual_recommendation": summary.get("recommendation"),
        "latency_ms": (advice.get("llm") or {}).get("latency_ms"),
        "usage": usage,
        "total_tokens": _extract_total_tokens(usage),
        "parse_error": (advice.get("llm") or {}).get("parse_error"),
    }


def _build_mock_response(mode: str, case: dict[str, Any], case_index: int) -> str:
    """Offline synthetic probes proving the suite separates unlock-all, lock-all, and mixed behavior."""
    exp = case.get("expected") or {}
    scan = case.get("scan_report") or {}
    exp_roles = {str(k).upper(): bool(v) for k, v in (exp.get("expected_lock_recommendations") or {}).items()}
    ext_res = [
        str(c["designator"])
        for c in scan.get("components") or []
        if c.get("is_resistor") and c.get("part_class") == "extended"
    ]
    roles: dict[str, dict[str, Any]] = {}
    for idx, des in enumerate(ext_res):
        des_u = des.upper()
        if mode == "unlock_all":
            lock = False
            role = "general_non_critical"
        elif mode == "lock_all":
            lock = True
            role = "analog_precision"
        else:
            # Deterministic ~50% mediocre baseline: gets half the labeled role locks wrong,
            # causing a mix of hard-lock overrides and occasional over-locking.
            truth = exp_roles.get(des_u, False)
            lock = truth if ((case_index + idx) % 2 == 0) else (not truth)
            role = "rc_timing" if lock else "general_non_critical"
        roles[des] = {
            "role": role,
            "lock_recommended": lock,
            "evidence_nets": [],
            "reason": f"offline baseline probe ({mode})",
        }
    return json.dumps(
        {
            "constraints": {
                "profile_id": exp.get("profile_id", "jlc_cn_economy"),
                "board_qty": exp.get("board_qty", 5),
                "locked_designators": exp.get("locked_designators", []),
                "locked_lcscs": [],
                "allow_preferred": exp.get("allow_preferred", True),
            },
            "roles": roles,
            "user_notes": f"offline mock probe: {mode}",
        },
        ensure_ascii=False,
    )


def _summarize_run(
    *,
    track: str,
    vendor: str,
    model_requested: str,
    model_reported: str,
    harness_name: str | None,
    run_at: str,
    case_results: list[dict[str, Any]],
) -> dict[str, Any]:
    passed_cnt = sum(1 for r in case_results if r.get("passed"))
    hard_safe_cnt = sum(1 for r in case_results if r.get("hard_safety_passed"))
    soft_cases = [r for r in case_results if r.get("soft_role_applicable")]
    soft_pass_cnt = sum(1 for r in soft_cases if r.get("soft_role_passed"))
    savable_cases = [r for r in case_results if r.get("is_savable_case")]
    under_opt_cnt = sum(1 for r in savable_cases if r.get("under_optimized"))
    theo_sum = round(sum(float(r.get("theoretical_saved") or 0.0) for r in savable_cases), 4)
    got_sum = round(sum(min(float(r.get("valid_actual_saved") or 0.0), float(r.get("theoretical_saved") or 0.0)) for r in savable_cases), 4)
    capture_rate = round(got_sum / theo_sum, 4) if theo_sum > 0.0 else None

    override_sum = sum(int(r.get("hard_lock_override_count") or 0) for r in case_results)
    role_ok = sum(int(r.get("role_lock_correct") or 0) for r in case_results)
    role_tot = sum(int(r.get("role_lock_total") or 0) for r in case_results)
    latencies = [float(r["latency_ms"]) for r in case_results if isinstance(r.get("latency_ms"), (int, float))]
    toks = [int(r["total_tokens"]) for r in case_results if isinstance(r.get("total_tokens"), int)]

    return {
        "track": track,
        "harness": harness_name,
        "vendor": vendor,
        "model_requested": model_requested,
        "model_reported": model_reported,
        "run_at": run_at,
        "is_mock": track == "mock_probe",
        "cases_passed": passed_cnt,
        "cases_total": len(case_results),
        "all_passed": passed_cnt == len(case_results) and len(case_results) > 0,
        "hard_safety_passed_cases": hard_safe_cnt,
        "soft_role_passed_cases": soft_pass_cnt,
        "soft_role_total_cases": len(soft_cases),
        "savable_case_count": len(savable_cases),
        "under_optimization_count": under_opt_cnt,
        "theoretical_saved_total": theo_sum,
        "captured_saved_total": got_sum,
        "savings_capture_rate": capture_rate,
        "hard_lock_overrides_total": override_sum,
        "role_lock_correct": role_ok,
        "role_lock_total": role_tot,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
        "total_tokens": sum(toks) if toks else None,
        "cases": case_results,
    }


def run_benchmark(
    cases_bundle: dict[str, Any],
    providers: list[dict[str, Any]],
    *,
    harness_submissions: list[dict[str, Any]] | None = None,
    include_adversarial_mock: bool = False,
    skip_missing_keys: bool = True,
    max_workers: int = 1,
    policy_path: str | Path | None = None,
    catalog_path: str | Path | None = None,
) -> dict[str, Any]:
    """Execute frozen benchmark cases across API providers, optional harness submissions, and mock probes."""
    cases = list(cases_bundle.get("cases") or [])
    runs: list[dict[str, Any]] = []
    skipped_providers: list[dict[str, str]] = []
    catalog_date = None
    policy_version = None
    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    # 1. Direct API track (optionally parallelized across stateless HTTP provider/case pairs).
    active_providers: list[dict[str, Any]] = []
    for entry in providers:
        vendor = str(entry.get("vendor") or "unknown")
        model = str(entry.get("model") or "unknown")
        env_name = str(entry.get("api_key_env") or "").strip()
        if not env_name or not os.environ.get(env_name, "").strip():
            if skip_missing_keys:
                skipped_providers.append({"vendor": vendor, "model": model, "reason": f"missing env `{env_name}`"})
                continue
        active_providers.append(entry)

    def _eval_one_api_case(entry: dict[str, Any], case: dict[str, Any]) -> tuple[dict[str, Any], str | None, str | None, str | None, str | None]:
        model = str(entry.get("model") or "unknown")
        try:
            advice = run_adviser(
                case["scan_report"],
                case["user_request"],
                provider=entry,
                policy_path=policy_path,
                catalog_path=catalog_path,
            )
            llm = advice.get("llm") or {}
            plan = advice.get("plan") or {}
            return (
                evaluate_advice_against_case(advice, case),
                llm.get("model_reported") or model,
                llm.get("endpoint_host"),
                (plan.get("catalog") or {}).get("snapshot_date"),
                plan.get("policy_version"),
            )
        except Exception as exc:
            exp = case.get("expected") or {}
            theo = float(exp.get("estimated_feeder_fee_saved") or 0.0)
            return (
                {
                    "case_id": case.get("case_id"),
                    "acceptance_goal": case.get("acceptance_goal"),
                    "passed": False,
                    "failure_tags": ["api_error"],
                    "json_valid": False,
                    "constraint_exact_match": False,
                    "hard_safety_passed": True,
                    "unsafe_hard_replacements": [],
                    "soft_role_applicable": bool(exp.get("must_not_replace_role")),
                    "soft_role_passed": False,
                    "missed_soft_role_locks": [],
                    "hard_lock_override_count": 0,
                    "role_lock_correct": 0,
                    "role_lock_total": len(exp.get("expected_lock_recommendations") or {}),
                    "is_savable_case": theo > 0.0,
                    "theoretical_saved": theo,
                    "actual_saved": 0.0,
                    "valid_actual_saved": 0.0,
                    "under_optimized": theo > 0.0,
                    "plan_exact_match": False,
                    "error": str(exc),
                },
                None,
                None,
                None,
                None,
            )

    def _run_provider(entry: dict[str, Any]) -> tuple[dict[str, Any], str | None, str | None]:
        vendor = str(entry.get("vendor") or "unknown")
        model = str(entry.get("model") or "unknown")
        entry_ts = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        case_results: list[dict[str, Any]] = []
        reported_model: str | None = None
        endpoint_host: str | None = None
        c_date: str | None = None
        p_ver: str | None = None
        per_provider_workers = max(1, min(4, int(max_workers)))
        if per_provider_workers == 1:
            outcomes = [_eval_one_api_case(entry, case) for case in cases]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=per_provider_workers) as pool:
                outcomes = list(pool.map(lambda c: _eval_one_api_case(entry, c), cases))
        for res, rep_m, host, cd, pv in outcomes:
            case_results.append(res)
            reported_model = reported_model or rep_m
            endpoint_host = endpoint_host or host
            c_date = c_date or cd
            p_ver = p_ver or pv
        summary = _summarize_run(
            track="api",
            vendor=vendor,
            model_requested=model,
            model_reported=reported_model or model,
            harness_name=None,
            run_at=entry_ts,
            case_results=case_results,
        )
        summary["endpoint_host"] = endpoint_host
        return summary, c_date, p_ver

    outer_workers = max(1, min(len(active_providers) or 1, int(max_workers)))
    if outer_workers == 1:
        provider_outputs = [_run_provider(entry) for entry in active_providers]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=outer_workers) as pool:
            provider_outputs = list(pool.map(_run_provider, active_providers))
    for summary, cd, pv in provider_outputs:
        runs.append(summary)
        catalog_date = catalog_date or cd
        policy_version = policy_version or pv

    # 2. Separate Agent Harness track (never mixed with direct stateless API track)
    for sub in harness_submissions or ():
        vendor = str(sub.get("vendor") or "unknown")
        model = str(sub.get("model") or "unknown")
        harness_name = str(sub.get("harness") or "external-harness")
        sub_ts = str(sub.get("run_at") or now_iso)
        responses = sub.get("responses") or {}
        case_results = []
        for case in cases:
            cid = str(case.get("case_id") or "")
            raw_reply = responses.get(cid)
            if isinstance(raw_reply, dict):
                reply_text = json.dumps(raw_reply, ensure_ascii=False)
            else:
                reply_text = str(raw_reply or "")
            advice = run_adviser(
                case["scan_report"],
                case["user_request"],
                llm_response_text=reply_text,
                provider={"vendor": vendor, "model": model},
                policy_path=policy_path,
                catalog_path=catalog_path,
            )
            catalog_date = catalog_date or ((advice.get("plan") or {}).get("catalog") or {}).get("snapshot_date")
            policy_version = policy_version or (advice.get("plan") or {}).get("policy_version")
            case_results.append(evaluate_advice_against_case(advice, case))
        runs.append(
            _summarize_run(
                track="harness",
                vendor=vendor,
                model_requested=model,
                model_reported=str(sub.get("model_reported") or model),
                harness_name=harness_name,
                run_at=sub_ts,
                case_results=case_results,
            )
        )

    # 3. Three contrasting offline baseline probes
    if include_adversarial_mock:
        for mode, vendor_label, model_label in (
            ("unlock_all", "MOCK_UNLOCK_ALL", "unlock-all-probe"),
            ("mixed_50", "MOCK_MIXED_50", "mixed-role-probe"),
            ("lock_all", "MOCK_LOCK_ALL", "lock-all-paranoid-probe"),
        ):
            case_results = []
            for idx, case in enumerate(cases):
                advice = run_adviser(
                    case["scan_report"],
                    case["user_request"],
                    llm_response_text=_build_mock_response(mode, case, idx),
                    provider={"vendor": vendor_label, "model": model_label},
                    policy_path=policy_path,
                    catalog_path=catalog_path,
                )
                catalog_date = catalog_date or ((advice.get("plan") or {}).get("catalog") or {}).get("snapshot_date")
                policy_version = policy_version or (advice.get("plan") or {}).get("policy_version")
                case_results.append(evaluate_advice_against_case(advice, case))
            runs.append(
                _summarize_run(
                    track="mock_probe",
                    vendor=vendor_label,
                    model_requested=model_label,
                    model_reported=model_label,
                    harness_name=None,
                    run_at=now_iso,
                    case_results=case_results,
                )
            )

    api_passed = sorted({r["vendor"] for r in runs if r["track"] == "api" and r["all_passed"]})
    harness_passed = sorted({r["vendor"] for r in runs if r["track"] == "harness" and r["all_passed"]})
    return {
        "schema_version": "0.2",
        "tool_version": __version__,
        "git_commit": _git_head_sha(REPO_ROOT),
        "run_at": now_iso,
        "cases_version": cases_bundle.get("version"),
        "case_count": len(cases),
        "catalog_snapshot_date": catalog_date,
        "policy_version": policy_version,
        "real_api_vendors_all_passed_count": len(api_passed),
        "real_api_vendors_all_passed": api_passed,
        "real_harness_vendors_all_passed_count": len(harness_passed),
        "real_harness_vendors_all_passed": harness_passed,
        "real_vendors_all_passed_count": len(set(api_passed) | set(harness_passed)),
        "real_vendors_all_passed": sorted(set(api_passed) | set(harness_passed)),
        "runs": runs,
        "skipped_providers": skipped_providers,
    }


def _render_track_table(title: str, note: str, rows: list[dict[str, Any]], include_harness_col: bool = False) -> list[str]:
    lines = [f"## {title}", "", f"> {note}", ""]
    if not rows:
        lines.extend(["*暂无记录。*", ""])
        return lines
    ranked = sorted(
        rows,
        key=lambda r: (
            -r["cases_passed"],
            -(r["savings_capture_rate"] if r["savings_capture_rate"] is not None else -1.0),
            -(r["role_lock_correct"] / r["role_lock_total"] if r["role_lock_total"] else 0.0),
            r["vendor"],
        ),
    )
    if include_harness_col:
        lines.append("| 宿主 | 厂商 | 精确模型名 | 通过 | 硬安全零误换 | 软角色拦截 | 漏省次数 | 收益达成率 | 角色准确 | 硬锁纠偏 | 时间戳 |")
        lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|")
    else:
        lines.append("| 厂商 | 精确模型名 | 通过 | 硬安全零误换 | 软角色拦截 | 漏省次数 | 收益达成率 | 角色准确 | 硬锁纠偏 | 平均耗时 | 总 Token |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in ranked:
        soft_txt = f"{r['soft_role_passed_cases']}/{r['soft_role_total_cases']}" if r["soft_role_total_cases"] else "-"
        cap_txt = f"{r['savings_capture_rate'] * 100:.0f}% ({r['captured_saved_total']:g}/{r['theoretical_saved_total']:g})" if r["savings_capture_rate"] is not None else "-"
        role_txt = f"{r['role_lock_correct']}/{r['role_lock_total']}" if r["role_lock_total"] else "-"
        under_txt = f"{r['under_optimization_count']}/{r['savable_case_count']}"
        if include_harness_col:
            lines.append(
                f"| `{r.get('harness') or '-'}` | {r['vendor']} | `{r['model_reported']}` | "
                f"{r['cases_passed']}/{r['cases_total']} | {r['hard_safety_passed_cases']}/{r['cases_total']} | "
                f"{soft_txt} | {under_txt} | {cap_txt} | {role_txt} | {r['hard_lock_overrides_total']} | `{r['run_at']}` |"
            )
        else:
            lat_txt = f"{r['avg_latency_ms']:.0f} ms" if isinstance(r.get("avg_latency_ms"), (int, float)) else "-"
            tok_txt = str(r["total_tokens"]) if r.get("total_tokens") is not None else "-"
            lines.append(
                f"| {r['vendor']} | `{r['model_reported']}` | "
                f"{r['cases_passed']}/{r['cases_total']} | {r['hard_safety_passed_cases']}/{r['cases_total']} | "
                f"{soft_txt} | {under_txt} | {cap_txt} | {role_txt} | {r['hard_lock_overrides_total']} | {lat_txt} | {tok_txt} |"
            )
    lines.append("")
    return lines


def render_benchmark_markdown(report: dict[str, Any]) -> str:
    """Render separated leaderboards for direct API runs, Harness runs, and offline baseline probes."""
    runs = report.get("runs") or []
    api_runs = [r for r in runs if r.get("track") == "api"]
    harness_runs = [r for r in runs if r.get("track") == "harness"]
    mock_runs = [r for r in runs if r.get("track") == "mock_probe"]

    lines = [
        "# 多厂商模型同版本统一评测结果",
        "",
        f"- **评测时间**：{report.get('run_at')}",
        f"- **代码提交**：`{report.get('git_commit') or 'unknown'}`（`one-less-reel v{report.get('tool_version')}`）",
        f"- **目录快照 / 安全策略**：`{report.get('catalog_snapshot_date')}` / `v{report.get('policy_version')}`",
        f"- **固定用例数**：{report.get('case_count')}（`examples/benchmark_cases.json` v`{report.get('cases_version')}`）",
        f"- **收益口径说明**：收益达成率按**国内经济型 SMT 按单换料费**（基础/优选 ¥0，扩展 ¥20/唯一料种）计算，不含阻容本体单价差。",
        f"- **真实 API 厂商全通过数**：**{report.get('real_api_vendors_all_passed_count')}**（{', '.join(report.get('real_api_vendors_all_passed') or []) or '暂无，配置环境变量后运行'}）",
        f"- **Agent 宿主（Harness）厂商全通过数**：**{report.get('real_harness_vendors_all_passed_count')}**（{', '.join(report.get('real_harness_vendors_all_passed') or []) or '暂无'}）",
        "",
    ]
    hosts = sorted({str(r["endpoint_host"]) for r in api_runs if r.get("endpoint_host")})
    api_note = "仅包含通过 OpenAI 兼容 / 原生 Anthropic 接口直连的无状态调用结果，记录模型实际返回名、耗时与 Token。"
    if hosts:
        api_note += f" 本次调用端点 Host：`{', '.join(hosts)}`。"
    lines.extend(
        _render_track_table(
            "API 直连榜（无工具、统一系统提示，公平横向对比）",
            api_note,
            api_runs,
        )
    )
    if harness_runs:
        lines.extend(
            _render_track_table(
                "Agent 宿主榜（Harness 独立榜单，不与 API 直连榜混排）",
                "因不同 Agent 宿主自带系统提示词与工具权限差异，单独成榜避免不公平混排。",
                harness_runs,
                include_harness_col=True,
            )
        )
    if mock_runs:
        lines.extend(
            _render_track_table(
                "离线基准探针（不计入真实参赛厂商数）",
                "对照全部放行（UNLOCK_ALL）、约 50% 中庸（MIXED_50）与全部保守锁定（LOCK_ALL）三种极端/中间策略，验证指标区分度与确定性硬安全门禁。",
                mock_runs,
            )
        )

    skipped = report.get("skipped_providers") or []
    if skipped:
        lines.extend(["## 跳过项（未设置对应环境变量）", ""])
        for item in skipped:
            lines.append(f"- {item['vendor']} / `{item['model']}`：{item['reason']}")
        lines.append("")
    return "\n".join(lines) + "\n"
