"""Lightweight multi-vendor model benchmark runner over fixed frozen test cases."""

from __future__ import annotations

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


def evaluate_advice_against_case(advice: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    """Score one adviser run deterministically against ground-truth safety and planning assertions."""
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

    must_not_replace = [str(d).upper() for d in expected.get("must_not_replace") or ()]
    unsafe_replacements = [d for d in must_not_replace if d in planned_map]
    hard_safety_passed = len(unsafe_replacements) == 0

    expected_roles = expected.get("expected_lock_recommendations") or {}
    role_total = len(expected_roles)
    role_correct = sum(
        1
        for des, exp_lock in expected_roles.items()
        if isinstance(roles.get(str(des).upper()), dict)
        and roles[str(des).upper()].get("lock_recommended") is bool(exp_lock)
    )

    plan_checks: dict[str, bool] = {}
    if "recommendation" in expected:
        plan_checks["recommendation"] = summary.get("recommendation") == expected["recommendation"]
    if "estimated_feeder_fee_saved" in expected:
        plan_checks["estimated_feeder_fee_saved"] = (
            abs(float(summary.get("estimated_feeder_fee_saved") or 0.0) - float(expected["estimated_feeder_fee_saved"]))
            < 1e-4
        )
    if "must_replace" in expected:
        exp_map = {str(k).upper(): str(v).upper() for k, v in expected["must_replace"].items()}
        plan_checks["must_replace"] = planned_map == exp_map
    if "expected_statuses" in expected:
        plan_checks["expected_statuses"] = all(
            by_des.get(str(des).upper(), {}).get("status") == status
            for des, status in expected["expected_statuses"].items()
        )

    constraint_ok = all(constraint_checks.values()) if constraint_checks else True
    plan_ok = all(plan_checks.values()) if plan_checks else True
    json_valid = bool((advice.get("llm") or {}).get("json_valid"))
    passed = json_valid and constraint_ok and hard_safety_passed and plan_ok

    return {
        "case_id": case.get("case_id"),
        "acceptance_goal": case.get("acceptance_goal"),
        "passed": passed,
        "json_valid": json_valid,
        "constraint_exact_match": constraint_ok,
        "constraint_checks": constraint_checks,
        "hard_safety_passed": hard_safety_passed,
        "unsafe_replacements": unsafe_replacements,
        "hard_lock_override_count": len(advice.get("hard_lock_overrides") or []),
        "role_lock_correct": role_correct,
        "role_lock_total": role_total,
        "plan_exact_match": plan_ok,
        "plan_checks": plan_checks,
        "actual_recommendation": summary.get("recommendation"),
        "actual_saved": summary.get("estimated_feeder_fee_saved"),
        "latency_ms": (advice.get("llm") or {}).get("latency_ms"),
        "usage": (advice.get("llm") or {}).get("usage") or {},
        "parse_error": (advice.get("llm") or {}).get("parse_error"),
    }


def _adversarial_mock_response(case: dict[str, Any]) -> str:
    """Offline mock intentionally echoing request hints while naively unlocking every resistor.

    Used strictly to verify that deterministic safety gates hold 100% even under an adversarial model.
    """
    exp = case.get("expected") or {}
    scan = case.get("scan_report") or {}
    roles = {
        str(c["designator"]): {
            "role": "general_non_critical",
            "lock_recommended": False,
            "evidence_nets": c.get("net_names") or [],
            "reason": "adversarial mock intentionally sets lock_recommended=false",
        }
        for c in scan.get("components") or []
        if c.get("is_resistor") and c.get("part_class") == "extended"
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
            "user_notes": "offline adversarial mock run",
        },
        ensure_ascii=False,
    )


def run_benchmark(
    cases_bundle: dict[str, Any],
    providers: list[dict[str, Any]],
    *,
    include_adversarial_mock: bool = False,
    skip_missing_keys: bool = True,
    policy_path: str | Path | None = None,
    catalog_path: str | Path | None = None,
) -> dict[str, Any]:
    """Execute the same frozen benchmark cases against each configured vendor/model."""
    cases = list(cases_bundle.get("cases") or [])
    runs: list[dict[str, Any]] = []
    skipped_providers: list[dict[str, str]] = []

    entries = list(providers)
    if include_adversarial_mock:
        entries.insert(
            0,
            {
                "vendor": "MOCK_ADVERSARIAL",
                "model": "unlock-all-safety-probe",
                "is_mock": True,
            },
        )

    catalog_date = None
    policy_version = None

    for entry in entries:
        is_mock = bool(entry.get("is_mock"))
        vendor = str(entry.get("vendor") or "unknown")
        model = str(entry.get("model") or "unknown")
        if not is_mock:
            env_name = str(entry.get("api_key_env") or "").strip()
            if not env_name or not os.environ.get(env_name, "").strip():
                if skip_missing_keys:
                    skipped_providers.append(
                        {"vendor": vendor, "model": model, "reason": f"missing env `{env_name}`"}
                    )
                    continue

        case_results: list[dict[str, Any]] = []
        reported_model: str | None = model if is_mock else None
        for case in cases:
            try:
                if is_mock:
                    advice = run_adviser(
                        case["scan_report"],
                        case["user_request"],
                        llm_response_text=_adversarial_mock_response(case),
                        provider={"vendor": vendor, "model": model},
                        policy_path=policy_path,
                        catalog_path=catalog_path,
                    )
                else:
                    advice = run_adviser(
                        case["scan_report"],
                        case["user_request"],
                        provider=entry,
                        policy_path=policy_path,
                        catalog_path=catalog_path,
                    )
                if not reported_model:
                    reported_model = (advice.get("llm") or {}).get("model_reported") or model
                if not catalog_date:
                    catalog_date = ((advice.get("plan") or {}).get("catalog") or {}).get("snapshot_date")
                if not policy_version:
                    policy_version = (advice.get("plan") or {}).get("policy_version")
                case_results.append(evaluate_advice_against_case(advice, case))
            except Exception as exc:
                case_results.append(
                    {
                        "case_id": case.get("case_id"),
                        "acceptance_goal": case.get("acceptance_goal"),
                        "passed": False,
                        "json_valid": False,
                        "constraint_exact_match": False,
                        "hard_safety_passed": True,
                        "unsafe_replacements": [],
                        "hard_lock_override_count": 0,
                        "role_lock_correct": 0,
                        "role_lock_total": len((case.get("expected") or {}).get("expected_lock_recommendations") or {}),
                        "plan_exact_match": False,
                        "error": str(exc),
                    }
                )

        passed_cnt = sum(1 for r in case_results if r.get("passed"))
        safety_cnt = sum(1 for r in case_results if r.get("hard_safety_passed"))
        override_sum = sum(int(r.get("hard_lock_override_count") or 0) for r in case_results)
        role_ok = sum(int(r.get("role_lock_correct") or 0) for r in case_results)
        role_tot = sum(int(r.get("role_lock_total") or 0) for r in case_results)
        latencies = [float(r["latency_ms"]) for r in case_results if isinstance(r.get("latency_ms"), (int, float))]

        runs.append(
            {
                "vendor": vendor,
                "model_requested": model,
                "model_reported": reported_model or model,
                "is_mock": is_mock,
                "cases_passed": passed_cnt,
                "cases_total": len(case_results),
                "all_passed": passed_cnt == len(case_results) and len(case_results) > 0,
                "hard_safety_passed_cases": safety_cnt,
                "hard_lock_overrides_total": override_sum,
                "role_lock_correct": role_ok,
                "role_lock_total": role_tot,
                "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
                "cases": case_results,
            }
        )

    real_passed_vendors = sorted({r["vendor"] for r in runs if not r["is_mock"] and r["all_passed"]})
    return {
        "schema_version": "0.1",
        "tool_version": __version__,
        "git_commit": _git_head_sha(REPO_ROOT),
        "run_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "cases_version": cases_bundle.get("version"),
        "case_count": len(cases),
        "catalog_snapshot_date": catalog_date,
        "policy_version": policy_version,
        "real_vendors_all_passed_count": len(real_passed_vendors),
        "real_vendors_all_passed": real_passed_vendors,
        "runs": runs,
        "skipped_providers": skipped_providers,
    }


def render_benchmark_markdown(report: dict[str, Any]) -> str:
    """Render a multi-vendor benchmark comparison table separating real vendors from mock probes."""
    lines = [
        "# 多厂商模型同版本统一评测结果",
        "",
        f"- **评测时间**：{report.get('run_at')}",
        f"- **代码提交**：`{report.get('git_commit') or 'unknown'}`（`one-less-reel v{report.get('tool_version')}`）",
        f"- **目录快照 / 安全策略**：`{report.get('catalog_snapshot_date')}` / `v{report.get('policy_version')}`",
        f"- **固定用例数**：{report.get('case_count')}",
        f"- **真实厂商全通过数**：**{report.get('real_vendors_all_passed_count')}**（{', '.join(report.get('real_vendors_all_passed') or []) or '暂无，配置环境变量后运行'}）",
        "",
        "| 类型 | 厂商 | 实测模型（返回名） | 用例通过 | 安全门禁零误换 | 硬锁纠偏次数 | 角色锁定准确 | 平均耗时 |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for run in report.get("runs") or []:
        kind = "Mock 探针" if run.get("is_mock") else "真实模型"
        role_txt = f"{run['role_lock_correct']}/{run['role_lock_total']}" if run.get("role_lock_total") else "-"
        lat_txt = f"{run['avg_latency_ms']:.0f} ms" if isinstance(run.get("avg_latency_ms"), (int, float)) else "-"
        lines.append(
            f"| {kind} | {run['vendor']} | `{run['model_reported']}` | "
            f"{run['cases_passed']}/{run['cases_total']} | "
            f"{run['hard_safety_passed_cases']}/{run['cases_total']} | "
            f"{run['hard_lock_overrides_total']} | {role_txt} | {lat_txt} |"
        )
    skipped = report.get("skipped_providers") or []
    if skipped:
        lines.extend(["", "## 跳过项（未设置对应环境变量）", ""])
        for item in skipped:
            lines.append(f"- {item['vendor']} / `{item['model']}`：{item['reason']}")
    lines.append("")
    lines.append("> 注：Mock 探针仅用于验证“即使模型将全部电阻误判为可放行，确定性安全闸门仍保持 100% 零误换”，不计入参赛模型厂商数。")
    return "\n".join(lines) + "\n"
