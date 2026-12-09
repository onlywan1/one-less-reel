"""Command-line interface for one-less-reel (少换一盘：SMT成本优化Agent)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .eda_bridge import (
    EdaCliError,
    doctor,
    find_cli_executable,
    get_ascii_temp_dir,
    mode_query,
    session_list,
)
from .planner import create_plan, render_plan_markdown, verify_plan_targets_in_eda
from .scanner import render_scan_markdown, scan_project

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CATALOG_REL = Path("catalog/resistors_basic_snapshot.json")


def _resolve_default_catalog(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    cwd_candidate = Path.cwd() / _DEFAULT_CATALOG_REL
    if cwd_candidate.is_file():
        return cwd_candidate
    return _REPO_ROOT / _DEFAULT_CATALOG_REL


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


def _cmd_not_implemented(args: argparse.Namespace) -> int:
    print(
        f"`one-less-reel {args.command}` 尚未实现，已在 ACCEPTANCE.md 中排期跟踪（下一阶段 W4 交付）。",
        file=sys.stderr,
    )
    return 2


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

    for name, help_text in (
        ("apply", "在独立 .eprj3 副本中执行批量替换并同步 PCB（待实现）"),
        ("verify", "关闭重开副本并执行 ERC/网表/PCB/DRC/BOM 无损复验（待实现）"),
        ("rollback", "清理失败或不需要的派生副本并核对原工程完整性（待实现）"),
    ):
        stub = sub.add_parser(name, help=help_text)
        stub.set_defaults(func=_cmd_not_implemented)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
