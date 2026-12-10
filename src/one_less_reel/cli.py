"""Command-line interface for one-less-reel (少换一盘：SMT成本优化Agent)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .agent import build_adviser_messages, render_adviser_markdown, run_adviser
from .applier import apply_plan, render_verify_markdown, rollback_variant, verify_variant
from .benchmark import (
    load_benchmark_cases,
    load_harness_submissions,
    load_providers_config,
    render_benchmark_markdown,
    run_benchmark,
)
from .eda_bridge import (
    EdaCliError,
    doctor,
    find_cli_executable,
    get_ascii_temp_dir,
    mode_query,
    session_list,
)
from .planner import create_plan, render_plan_markdown, verify_plan_targets_in_eda
from .resources import resolve_data_file
from .scanner import render_scan_markdown, scan_project

_DEFAULT_CATALOG_REL = Path("catalog/resistors_basic_snapshot.json")


def _resolve_default_catalog(explicit: str | None) -> Path:
    return resolve_data_file(_DEFAULT_CATALOG_REL, explicit)


def _summarize_catalog(catalog_path: Path) -> dict[str, Any]:
    if not catalog_path.is_file():
        return {"exists": False, "path": str(catalog_path)}
    try:
        data = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"exists": True, "path": str(catalog_path), "error": str(exc)}
    items = data.get("items", [])
    return {
        "exists": True,
        "path": str(catalog_path),
        "snapshot_date": data.get("snapshot_date"),
        "source": data.get("source"),
        "total_items": len(items) if isinstance(items, list) else 0,
        "counts_by_package": data.get("counts_by_package", {}),
        "counts_by_class": data.get("counts_by_class", {}),
    }


def _require_cli(explicit: str | None) -> Path:
    cli_path, _ = find_cli_executable(explicit)
    if cli_path is None:
        raise EdaCliError("未检测到本机嘉立创 EDA 专业版 CLI，请通过 --cli <路径> 或环境变量 LCEDA_PRO_CLI 指定。")
    return cli_path


def _write_text_file(path_str: str, content: str) -> Path:
    out_path = Path(path_str).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    return out_path


def _split_csv_tokens(values: list[str] | None) -> list[str]:
    tokens: list[str] = []
    for item in values or ():
        for part in str(item).replace("，", ",").split(","):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)
    return tokens


def _cmd_doctor(args: argparse.Namespace) -> int:
    cli_path, source = find_cli_executable(args.cli)
    report: dict[str, Any] = {
        "tool_version": __version__,
        "cli": {
            "found": cli_path is not None,
            "path": str(cli_path) if cli_path else None,
            "discovery": source,
        },
        "ascii_temp_dir": None,
        "bridge": None,
        "mode": None,
        "sessions": {"alive": 0, "total": 0, "items": []},
        "catalog": _summarize_catalog(_resolve_default_catalog(args.catalog)),
        "ok": False,
    }

    try:
        report["ascii_temp_dir"] = str(get_ascii_temp_dir())
    except EdaCliError as exc:
        report["ascii_temp_error"] = str(exc)

    if cli_path is not None:
        try:
            report["bridge"] = doctor(cli_path)
            report["mode"] = mode_query(cli_path)
            sessions = session_list(cli_path)
            alive = [s for s in sessions if s.get("status") == "alive"]
            report["sessions"] = {
                "alive": len(alive),
                "total": len(sessions),
                "items": alive,
            }
            report["ok"] = bool(
                report["bridge"].get("connected") and report["ascii_temp_dir"] is not None
            )
        except EdaCliError as exc:
            report["bridge_error"] = str(exc)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"one-less-reel v{__version__}")
        if cli_path:
            print(f"[OK] CLI executable : {cli_path} (via {source})")
        else:
            print("[FAIL] CLI executable not found. Pass --cli <path> or set LCEDA_PRO_CLI.")
        if report["ascii_temp_dir"]:
            print(f"[OK] ASCII temp dir : {report['ascii_temp_dir']}")
        else:
            print(f"[FAIL] ASCII temp dir: {report.get('ascii_temp_error')}")
        if report["bridge"]:
            bridge = report["bridge"]
            status = "OK" if bridge.get("connected") else "FAIL"
            print(
                f"[{status}] EDA bridge     : connected={bridge.get('connected')}, "
                f"version={bridge.get('bridgeVersion')}, endpoint={bridge.get('endpoint')}"
            )
        elif "bridge_error" in report:
            print(f"[FAIL] EDA bridge   : {report['bridge_error']}")
        if report["mode"]:
            print(f"[OK] Client mode    : {report['mode'].get('mode')}")
        sess = report["sessions"]
        print(f"[INFO] Sessions     : {sess['alive']} alive / {sess['total']} total")
        for item in sess["items"]:
            print(
                f"       - {item.get('sessionId')} "
                f"(origin={item.get('origin')}, headless={item.get('headless')}, "
                f"title={item.get('title')})"
            )
        cat = report["catalog"]
        if cat.get("exists") and "error" not in cat:
            print(
                f"[OK] Catalog        : {cat['total_items']} resistors "
                f"(date={cat.get('snapshot_date')}, "
                f"pkg={cat.get('counts_by_package')}, class={cat.get('counts_by_class')})"
            )
        elif cat.get("exists"):
            print(f"[WARN] Catalog error: {cat['error']} ({cat['path']})")
        else:
            print(f"[WARN] Catalog missing: {cat['path']} (run `python scripts/build_catalog_snapshot.py`)")

    return 0 if report["ok"] else 1


def _cmd_scan(args: argparse.Namespace) -> int:
    try:
        cli_path = _require_cli(args.cli)
        report = scan_project(
            cli_path,
            project_path=args.project,
            session_id=args.session,
            profile_ref=args.profile,
            headless=args.headless,
            record_hashes=not args.no_hashes,
        )
    except (EdaCliError, FileNotFoundError, ValueError) as exc:
        print(f"[ERROR] scan 失败：{exc}", file=sys.stderr)
        return 1

    json_text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    md_text = render_scan_markdown(report)
    if args.out:
        out_path = _write_text_file(args.out, json_text)
        print(f"[OK] 已写入扫描 JSON：{out_path}", file=sys.stderr)
    if args.md:
        md_path = _write_text_file(args.md, md_text)
        print(f"[OK] 已写入扫描报告：{md_path}", file=sys.stderr)

    if args.json:
        sys.stdout.write(json_text)
    else:
        sys.stdout.write(md_text)
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    try:
        if args.scan:
            scan_path = Path(args.scan).expanduser().resolve()
            scan_report = json.loads(scan_path.read_text(encoding="utf-8"))
        else:
            cli_path = _require_cli(args.cli)
            scan_report = scan_project(
                cli_path,
                project_path=args.project,
                session_id=args.session,
                profile_ref=args.profile or "jlc_cn_economy",
                headless=args.headless,
            )

        role_annotations = None
        if args.roles:
            role_path = Path(args.roles).expanduser().resolve()
            role_annotations = json.loads(role_path.read_text(encoding="utf-8"))

        plan = create_plan(
            scan_report,
            profile_ref=args.profile,
            policy_path=args.policy,
            catalog_path=args.catalog,
            board_qty=args.boards,
            locked_designators=_split_csv_tokens(args.lock),
            locked_lcscs=_split_csv_tokens(args.lock_lcsc),
            allow_preferred=not args.no_preferred,
            role_annotations=role_annotations,
        )
        if args.verify_targets:
            cli_path = _require_cli(args.cli)
            verify_plan_targets_in_eda(
                cli_path,
                plan,
                policy_path=args.policy,
                session_id=args.session,
                project_path=args.project,
                headless=args.headless,
            )
    except (EdaCliError, FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"[ERROR] plan 失败：{exc}", file=sys.stderr)
        return 1

    json_text = json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    md_text = render_plan_markdown(plan)
    if args.out:
        out_path = _write_text_file(args.out, json_text)
        print(f"[OK] 已写入方案 JSON：{out_path}", file=sys.stderr)
    if args.md:
        md_path = _write_text_file(args.md, md_text)
        print(f"[OK] 已写入方案报告：{md_path}", file=sys.stderr)

    if args.json:
        sys.stdout.write(json_text)
    else:
        sys.stdout.write(md_text)
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    try:
        if args.timeout <= 0:
            raise ValueError("--timeout 必须大于 0（单位：秒）。")
        if args.plan:
            conflicts = [
                flag
                for flag, active in (
                    ("--profile", args.profile is not None),
                    ("--boards", args.boards is not None),
                    ("--lock", bool(args.lock)),
                    ("--lock-lcsc", bool(args.lock_lcsc)),
                    ("--no-preferred", bool(args.no_preferred)),
                    ("--roles", args.roles is not None),
                    ("--catalog", args.catalog is not None),
                )
                if active
            ]
            if conflicts:
                raise ValueError(
                    f"--plan 已指定既有方案文件，不能与 {', '.join(conflicts)} 同时使用；"
                    "请去掉 --plan 重新规划，或先使用新参数重跑 `one-less-reel plan`。"
                )
            cli_path = _require_cli(args.cli)
            plan_path = Path(args.plan).expanduser().resolve()
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
        else:
            cli_path = _require_cli(args.cli)
            scan_report = scan_project(
                cli_path,
                project_path=args.project,
                profile_ref=args.profile or "jlc_cn_economy",
                headless=args.headless,
            )
            role_annotations = (
                json.loads(Path(args.roles).expanduser().resolve().read_text(encoding="utf-8"))
                if args.roles
                else None
            )
            plan = create_plan(
                scan_report,
                profile_ref=args.profile,
                policy_path=args.policy,
                catalog_path=args.catalog,
                board_qty=5 if args.boards is None else args.boards,
                locked_designators=_split_csv_tokens(args.lock),
                locked_lcscs=_split_csv_tokens(args.lock_lcsc),
                allow_preferred=not args.no_preferred,
                role_annotations=role_annotations,
            )

        result = apply_plan(
            cli_path,
            args.project,
            plan,
            output_dir=args.out_dir,
            policy_path=args.policy,
            force=args.force,
            sync_pcb=not args.no_pcb_sync,
            verify_reopen=not args.no_verify,
            keep_failed_staging=args.keep_failed_staging,
            inject_failure_at=args.inject_failure_at,
            headless=args.headless,
            timeout_ms=int(args.timeout * 1000),
        )
    except (EdaCliError, FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"[ERROR] apply 失败：{exc}", file=sys.stderr)
        return 1

    json_text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.report:
        rpath = _write_text_file(args.report, json_text)
        print(f"[OK] 已写入执行审计 JSON：{rpath}", file=sys.stderr)
    if args.md and result.get("verification"):
        mpath = _write_text_file(args.md, render_verify_markdown(result))
        print(f"[OK] 已写入复验 Markdown：{mpath}", file=sys.stderr)

    if args.json:
        sys.stdout.write(json_text)
    else:
        print(f"status: {result.get('status')}")
        print(f"source_dir: {result.get('source_dir')}")
        print(f"original_sha256_unchanged: {result.get('original_sha256_unchanged')} ({result.get('original_file_count')} files)")
        if result.get("ok"):
            if result.get("output_dir"):
                print(f"output_dir: {result.get('output_dir')}")
                print(f"manifest: {result.get('manifest_path')}")
            if result.get("message"):
                print(result["message"])
            if result.get("verification"):
                sys.stdout.write("\n" + render_verify_markdown(result))
        else:
            print(f"[ABORTED] {result.get('error')}", file=sys.stderr)
            print(f"staging_discarded: {result.get('staging_discarded')}", file=sys.stderr)
            if result.get("output_dir_polluted"):
                print("output_dir_polluted: True", file=sys.stderr)
    return 0 if result.get("ok") else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    try:
        cli_path = _require_cli(args.cli)
        plan = (
            json.loads(Path(args.plan).expanduser().resolve().read_text(encoding="utf-8"))
            if args.plan
            else None
        )
        result = verify_variant(
            cli_path,
            args.source,
            args.variant,
            plan=plan,
            manifest_path=args.manifest,
            headless=args.headless,
        )
    except (EdaCliError, FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"[ERROR] verify 失败：{exc}", file=sys.stderr)
        return 1

    json_text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    md_text = render_verify_markdown(result)
    if args.out:
        _write_text_file(args.out, json_text)
    if args.md:
        _write_text_file(args.md, md_text)
    sys.stdout.write(json_text if args.json else md_text)
    return 0 if result.get("passed") else 1


def _cmd_rollback(args: argparse.Namespace) -> int:
    try:
        result = rollback_variant(args.target, verify_only=args.verify_only)
    except (EdaCliError, FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"[ERROR] rollback 失败：{exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"source_dir: {result['source_dir']}")
        print(f"variant_dir: {result['variant_dir']}")
        print(f"variant_removed: {result['variant_removed']}")
        print(f"original_sha256_unchanged: {result['original_sha256_unchanged']} ({result['original_file_count']} files)")
    return 0 if result.get("ok") else 1


def _cmd_advise(args: argparse.Namespace) -> int:
    try:
        if args.scan:
            scan_report = json.loads(Path(args.scan).expanduser().resolve().read_text(encoding="utf-8"))
        else:
            cli_path = _require_cli(args.cli)
            scan_report = scan_project(
                cli_path,
                project_path=args.project,
                session_id=args.session,
                profile_ref=args.default_profile or "jlc_cn_economy",
                headless=args.headless,
            )

        if args.dump_prompt:
            msgs = build_adviser_messages(
                scan_report,
                args.request,
                default_profile=args.default_profile or "jlc_cn_economy",
                default_boards=args.default_boards,
            )
            text = json.dumps(msgs, ensure_ascii=False, indent=2) + "\n"
            if args.out:
                _write_text_file(args.out, text)
            sys.stdout.write(text)
            return 0

        response_text = None
        provider = None
        if args.response_file:
            response_text = Path(args.response_file).expanduser().resolve().read_text(encoding="utf-8")
            provider = {"vendor": args.vendor or "external-host", "model": args.model or "host-session"}
        else:
            if not args.base_url or not args.model:
                raise ValueError("请提供 --base-url 与 --model（及 --api-key-env），或改用 --response-file / --dump-prompt。")
            provider = {
                "vendor": args.vendor or "custom",
                "model": args.model,
                "provider_type": args.provider_type,
                "base_url": args.base_url,
                "api_key_env": args.api_key_env,
                "temperature": args.temperature,
            }

        cli_path = _require_cli(args.cli) if args.verify_targets else None
        advice = run_adviser(
            scan_report,
            args.request,
            llm_response_text=response_text,
            provider=provider,
            default_profile=args.default_profile,
            default_boards=args.default_boards,
            policy_path=args.policy,
            catalog_path=args.catalog,
            verify_targets=args.verify_targets,
            cli_path=cli_path,
            session_id=args.session,
            project_path=args.project,
        )
    except (EdaCliError, FileNotFoundError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"[ERROR] advise 失败：{exc}", file=sys.stderr)
        return 1

    json_text = json.dumps(advice, ensure_ascii=False, indent=2) + "\n"
    md_text = render_adviser_markdown(advice)
    if args.out:
        _write_text_file(args.out, json_text)
    if args.plan_out:
        _write_text_file(args.plan_out, json.dumps(advice["plan"], ensure_ascii=False, indent=2) + "\n")
    if args.md:
        _write_text_file(args.md, md_text)
    sys.stdout.write(json_text if args.json else md_text)
    return 0


def _cmd_benchmark(args: argparse.Namespace) -> int:
    try:
        cases_bundle = load_benchmark_cases(args.cases)
        providers = load_providers_config(args.providers) if args.providers else []
        harness_subs = load_harness_submissions(args.harness_file) if args.harness_file else []
        if not providers and not harness_subs and not args.include_mock:
            raise ValueError("请提供 --providers <yaml>、--harness-file <json>，或加上 --include-mock 运行离线基准探针。")
        report = run_benchmark(
            cases_bundle,
            providers,
            harness_submissions=harness_subs,
            include_adversarial_mock=args.include_mock,
            skip_missing_keys=not args.fail_missing_keys,
            max_workers=args.workers,
            policy_path=args.policy,
            catalog_path=args.catalog,
        )
    except (FileNotFoundError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"[ERROR] benchmark 失败：{exc}", file=sys.stderr)
        return 1

    json_text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    md_text = render_benchmark_markdown(report)
    if args.out:
        _write_text_file(args.out, json_text)
    if args.md:
        _write_text_file(args.md, md_text)
    sys.stdout.write(json_text if args.json else md_text)
    runs = report.get("runs") or []
    all_safe = all(r["hard_safety_passed_cases"] == r["cases_total"] for r in runs)
    api_runs = [r for r in runs if r.get("track") == "api"]
    any_api_reachable = not api_runs or any(
        any("api_error" not in (c.get("failure_tags") or ()) for c in (r.get("cases") or ()))
        for r in api_runs
    )
    return 0 if (all_safe and any_api_reachable) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="one-less-reel",
        description="少换一盘：面向嘉立创 EDA 专业版 (.eprj3) 的 SMT 小批量换料决策与低成本变体派生 CLI",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser("doctor", help="检测本机嘉立创 EDA 专业版 CLI 桥接、模式、会话与离线快照")
    p_doctor.add_argument("--cli", help="显式指定 lceda-pro.exe / easyeda-pro 路径")
    p_doctor.add_argument("--catalog", help="显式指定离线电阻快照 JSON 路径")
    p_doctor.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_scan = sub.add_parser("scan", help="只读扫描 .eprj3 工程的装机 BOM、库继承属性与换料费基线")
    p_scan.add_argument("project", nargs="?", help=".eprj3 清单文件或工程文件夹路径（省略时读取当前活动会话）")
    p_scan.add_argument("--session", help="显式指定已打开的 EDA 会话 ID")
    p_scan.add_argument("--profile", default="jlc_cn_economy", help="计费配置 ID 或 YAML 路径（默认 jlc_cn_economy）")
    p_scan.add_argument("--out", help="将完整 JSON 扫描结果保存到文件")
    p_scan.add_argument("--md", help="将 Markdown 基线报告保存到文件")
    p_scan.add_argument("--json", action="store_true", help="标准输出改为 JSON")
    p_scan.add_argument("--no-hashes", action="store_true", help="跳过计算原工程目录 SHA-256 清单")
    p_scan.add_argument("--headless", action="store_true", help="以无头模式打开工程（默认可见窗口，稳定性更高）")
    p_scan.add_argument("--cli", help="显式指定 lceda-pro.exe / easyeda-pro 路径")
    p_scan.set_defaults(func=_cmd_scan)

    p_plan = sub.add_parser("plan", help="结合安全闸门与整单去重净收益生成 SMT 换料方案")
    p_plan.add_argument("project", nargs="?", help=".eprj3 清单文件或工程文件夹路径（若提供 --scan 则无需打开 EDA）")
    p_plan.add_argument("--scan", help="直接读取 `one-less-reel scan --out` 导出的 JSON 文件")
    p_plan.add_argument("--session", help="显式指定已打开的 EDA 会话 ID")
    p_plan.add_argument("--profile", help="计费配置 ID 或 YAML 路径（如 jlc_cn_economy / jlc_cn_standard / jlcpcb_economy）")
    p_plan.add_argument("--boards", type=int, default=5, help="打样贴片板数（默认 5）")
    p_plan.add_argument("--lock", action="append", help="锁定禁止替换的位号，可重复或用逗号分隔（如 --lock R4,R5）")
    p_plan.add_argument("--lock-lcsc", action="append", help="锁定禁止替换的立创编号，可重复或用逗号分隔")
    p_plan.add_argument("--no-preferred", action="store_true", help="仅允许替换为基础库（Basic），不选优选合作库")
    p_plan.add_argument("--policy", help="显式指定安全护栏 YAML 路径")
    p_plan.add_argument("--catalog", help="显式指定离线电阻快照 JSON 路径")
    p_plan.add_argument("--roles", help="可选：LLM 生成的电路角色标注 JSON 路径（仅可收紧锁定，不可覆盖硬锁）")
    p_plan.add_argument("--verify-targets", action="store_true", help="调用本机 EDA lib_Device.getByLcscIds 实机核验目标料号")
    p_plan.add_argument("--out", help="将完整方案 JSON 保存到文件")
    p_plan.add_argument("--md", help="将 Markdown 决策报告保存到文件")
    p_plan.add_argument("--json", action="store_true", help="标准输出改为 JSON")
    p_plan.add_argument("--headless", action="store_true", help="以无头模式打开工程")
    p_plan.add_argument("--cli", help="显式指定 lceda-pro.exe / easyeda-pro 路径")
    p_plan.set_defaults(func=_cmd_plan)

    p_apply = sub.add_parser("apply", help="在独立 .eprj3 副本中执行原子批量替换、同步 PCB 并关闭重开复验")
    p_apply.add_argument("project", help="原始 .eprj3 工程文件夹或清单文件路径（绝不原地修改）")
    p_apply.add_argument("--plan", help="直接应用 `one-less-reel plan --out` 生成的方案 JSON")
    p_apply.add_argument("--out-dir", help="派生变体输出目录（默认同级 <工程名>_lowcost）")
    p_apply.add_argument("--profile", help="未传 --plan 时使用的计费配置 ID 或 YAML 路径")
    p_apply.add_argument("--boards", type=int, default=None, help="未传 --plan 时的打样板数（默认 5）")
    p_apply.add_argument("--lock", action="append", help="未传 --plan 时锁定的位号")
    p_apply.add_argument("--lock-lcsc", action="append", help="未传 --plan 时锁定的立创编号")
    p_apply.add_argument("--no-preferred", action="store_true", help="仅允许替换为基础库")
    p_apply.add_argument("--policy", help="安全护栏 YAML 路径")
    p_apply.add_argument("--catalog", help="离线电阻快照 JSON 路径")
    p_apply.add_argument("--roles", help="可选：LLM 电路角色标注 JSON 路径")
    p_apply.add_argument("--force", action="store_true", help="允许覆盖已存在的 --out-dir（仅在全批校验通过后原子替换）")
    p_apply.add_argument("--no-pcb-sync", action="store_true", help="跳过 pcb_Document.importChanges 同步")
    p_apply.add_argument("--no-verify", action="store_true", help="跳过关闭重开回读校验（不推荐）")
    p_apply.add_argument("--keep-failed-staging", action="store_true", help="失败时保留临时 staging 目录以便排障")
    p_apply.add_argument("--inject-failure-at", type=int, help="测试用：在第 N 步（从 1 起）注入无效 primitiveId 以验证原子中止")
    p_apply.add_argument("--report", help="将执行与复验审计 JSON 保存到文件")
    p_apply.add_argument("--md", help="将复验 Markdown 报告保存到文件")
    p_apply.add_argument("--json", action="store_true", help="标准输出改为 JSON")
    p_apply.add_argument("--timeout", type=float, default=120.0, help="单次 EDA 批量执行/快照调用超时秒数（默认 120）")
    p_apply.add_argument("--headless", action="store_true", help="以无头模式打开临时副本")
    p_apply.add_argument("--cli", help="显式指定 lceda-pro.exe / easyeda-pro 路径")
    p_apply.set_defaults(func=_cmd_apply)

    p_verify = sub.add_parser("verify", help="分别从磁盘重开原工程与派生副本，执行跨端无损复验")
    p_verify.add_argument("source", help="原始 .eprj3 工程文件夹或清单文件路径")
    p_verify.add_argument("variant", help="派生 .eprj3 副本文件夹或清单文件路径")
    p_verify.add_argument("--plan", help="可选：用于核对预期替换料号的 plan JSON")
    p_verify.add_argument("--manifest", help="可选：apply 生成的 .olr_manifest.json 路径")
    p_verify.add_argument("--out", help="保存复验 JSON 路径")
    p_verify.add_argument("--md", help="保存复验 Markdown 路径")
    p_verify.add_argument("--json", action="store_true", help="标准输出改为 JSON")
    p_verify.add_argument("--headless", action="store_true", help="以无头模式打开工程")
    p_verify.add_argument("--cli", help="显式指定 lceda-pro.exe / easyeda-pro 路径")
    p_verify.set_defaults(func=_cmd_verify)

    p_rollback = sub.add_parser("rollback", help="删除已追踪的派生副本并核验原工程 SHA-256 零变动")
    p_rollback.add_argument("target", help="派生副本目录路径或对应的 .olr_manifest.json 文件路径")
    p_rollback.add_argument("--verify-only", action="store_true", help="仅核验原工程 SHA-256，不删除副本")
    p_rollback.add_argument("--json", action="store_true", help="标准输出改为 JSON")
    p_rollback.set_defaults(func=_cmd_rollback)

    p_advise = sub.add_parser("advise", help="用大模型解析自然语言约束与电路角色，并经确定性安全闸门生成方案")
    p_advise.add_argument("project", nargs="?", help=".eprj3 工程路径（若提供 --scan 则无需打开 EDA）")
    p_advise.add_argument("--scan", help="已导出的 scan.json 路径")
    p_advise.add_argument("--session", help="已打开的 EDA 会话 ID")
    p_advise.add_argument("--request", "-r", default="", help="自然语言改版与成本评估要求")
    p_advise.add_argument("--default-profile", default="jlc_cn_economy", help="默认计费口径 ID")
    p_advise.add_argument("--default-boards", type=int, default=5, help="默认板数（默认 5）")
    p_advise.add_argument("--vendor", help="厂商名称标签（写入审计报告）")
    p_advise.add_argument("--model", help="模型 ID")
    p_advise.add_argument("--provider-type", choices=("openai_compatible", "anthropic"), default="openai_compatible", help="接口协议类型")
    p_advise.add_argument("--base-url", help="API Base URL（如 https://api.deepseek.com/v1）")
    p_advise.add_argument("--api-key-env", default="OPENAI_API_KEY", help="存放 API Key 的环境变量名（切勿直接传明文密钥）")
    p_advise.add_argument("--temperature", type=float, default=0.0, help="采样温度（默认 0.0）")
    p_advise.add_argument("--response-file", help="直接注入外部 Agent 宿主（DSH/Codex/Claude/Antigravity）返回的 JSON 文件")
    p_advise.add_argument("--dump-prompt", action="store_true", help="仅导出发给大模型的 messages JSON，不发起请求")
    p_advise.add_argument("--policy", help="安全护栏 YAML 路径")
    p_advise.add_argument("--catalog", help="离线电阻快照 JSON 路径")
    p_advise.add_argument("--verify-targets", action="store_true", help="调用本机 EDA 核验目标料号")
    p_advise.add_argument("--out", help="保存完整 advise JSON 路径")
    p_advise.add_argument("--plan-out", help="单独导出可直接喂给 `apply --plan` 的 plan JSON 路径")
    p_advise.add_argument("--md", help="保存 Markdown 摘要报告路径")
    p_advise.add_argument("--json", action="store_true", help="标准输出改为 JSON")
    p_advise.add_argument("--headless", action="store_true", help="以无头模式打开工程")
    p_advise.add_argument("--cli", help="显式指定 lceda-pro.exe / easyeda-pro 路径")
    p_advise.set_defaults(func=_cmd_advise)

    p_bench = sub.add_parser("benchmark", help="在冻结用例集上横向评测多家厂商大模型（支持离线对抗安全探针）")
    p_bench.add_argument("--providers", help="厂商直连 API 配置 YAML 路径（模板见 benchmarks/providers.example.yaml）")
    p_bench.add_argument("--harness-file", help="可选：外部 Agent 宿主提交 JSON（单独列入 Harness 榜，不与 API 榜混排）")
    p_bench.add_argument("--cases", help="评测用例 JSON 路径（默认 examples/benchmark_cases.json）")
    p_bench.add_argument("--include-mock", action="store_true", help="附加 3 组离线基准探针（UNLOCK_ALL / MIXED_50 / LOCK_ALL，不计入真实厂商数）")
    p_bench.add_argument("--fail-missing-keys", action="store_true", help="缺少环境变量时记为失败而非跳过")
    p_bench.add_argument("--workers", type=int, default=1, help="并发 HTTP 请求度（默认 1，建议 2–4）")
    p_bench.add_argument("--policy", help="安全护栏 YAML 路径")
    p_bench.add_argument("--catalog", help="离线电阻快照 JSON 路径")
    p_bench.add_argument("--out", help="保存评测 JSON 路径")
    p_bench.add_argument("--md", help="保存 Markdown 对比表路径")
    p_bench.add_argument("--json", action="store_true", help="标准输出改为 JSON")
    p_bench.set_defaults(func=_cmd_benchmark)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
