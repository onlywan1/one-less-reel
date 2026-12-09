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
                f"[{status}] EDA bridge    : connected={bridge.get('connected')}, "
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


def _cmd_not_implemented(args: argparse.Namespace) -> int:
    print(
        f"`one-less-reel {args.command}` 尚未实现，已在 ACCEPTANCE.md 中排期跟踪（当前已完成 Day-1 基础脚手架与 `doctor`）。",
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

    for name, help_text in (
        ("scan", "扫描 .eprj3 工程的装机 BOM、库继承属性与换料费基线（待实现）"),
        ("plan", "结合安全闸门与整单去重净收益生成换料方案（待实现）"),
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
