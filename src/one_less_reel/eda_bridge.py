"""Safe wrapper around the JLCEDA Pro / EasyEDA Pro desktop CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if os.name == "nt":
    import winreg
else:  # pragma: no cover - Windows-specific discovery path
    winreg = None


class EdaCliError(RuntimeError):
    """Raised when the JLCEDA Pro CLI cannot be found or returns an invalid/error response."""


@dataclass(frozen=True)
class CliResult:
    returncode: int
    stdout: str
    stderr: str
    payload: dict[str, Any] | None


def _is_ascii_path(path: Path) -> bool:
    try:
        str(path).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def get_ascii_temp_dir() -> Path:
    """Return a writable pure-ASCII temp directory for --code-file snippets.

    JLCEDA Pro CLI on Windows can raise ENOENT when reading --code-file paths
    containing non-ASCII characters (for example C:\\Users\\<CJK>\\AppData\\Local\\Temp).
    """
    candidates: list[Path] = []
    env_dir = os.environ.get("ONE_LESS_REEL_TMPDIR")
    if env_dir:
        candidates.append(Path(env_dir))

    sys_temp = Path(tempfile.gettempdir()) / "one_less_reel_js"
    if _is_ascii_path(sys_temp):
        candidates.append(sys_temp)

    if os.name == "nt":
        system_drive = os.environ.get("SystemDrive", "C:")
        candidates.extend(
            [
                Path(f"{system_drive}/Users/Public/one_less_reel_tmp"),
                Path(f"{system_drive}/ProgramData/one_less_reel_tmp"),
                Path(f"{system_drive}/Temp/one_less_reel_tmp"),
                Path(f"{system_drive}/Windows/Temp/one_less_reel_tmp"),
            ]
        )
    else:
        candidates.append(Path("/tmp/one_less_reel_tmp"))

    for directory in candidates:
        if not _is_ascii_path(directory):
            continue
        try:
            directory.mkdir(parents=True, exist_ok=True)
            probe = directory / f".probe_{uuid.uuid4().hex}"
            probe.write_text("ok", encoding="ascii")
            probe.unlink()
            return directory
        except OSError:
            continue

    raise EdaCliError(
        "Unable to locate a writable pure-ASCII temp directory. "
        "Set ONE_LESS_REEL_TMPDIR to a writable ASCII path."
    )


def _discover_from_windows_registry() -> list[Path]:
    """Search Windows Uninstall registry entries for lceda-pro.exe / easyeda-pro.exe."""
    if winreg is None:
        return []

    found: list[Path] = []
    subkeys = [
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    ]
    hives = [winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE]
    keywords = ("lceda", "easyeda", "立创eda")

    for hive in hives:
        for subkey in subkeys:
            try:
                root = winreg.OpenKey(hive, subkey)
            except OSError:
                continue
            with root:
                try:
                    count = winreg.QueryInfoKey(root)[0]
                except OSError:
                    continue
                for idx in range(count):
                    try:
                        name = winreg.EnumKey(root, idx)
                        with winreg.OpenKey(root, name) as item:
                            display_name = ""
                            install_loc = ""
                            display_icon = ""
                            try:
                                display_name = str(winreg.QueryValueEx(item, "DisplayName")[0])
                            except OSError:
                                pass
                            if not any(k in display_name.lower() for k in keywords):
                                continue
                            try:
                                install_loc = str(winreg.QueryValueEx(item, "InstallLocation")[0]).strip().strip('"')
                            except OSError:
                                pass
                            try:
                                display_icon = str(winreg.QueryValueEx(item, "DisplayIcon")[0]).strip().strip('"')
                                display_icon = display_icon.split(",", 1)[0].strip().strip('"')
                            except OSError:
                                pass
                            for raw in (
                                Path(install_loc) / "lceda-pro.exe" if install_loc else None,
                                Path(install_loc) / "easyeda-pro.exe" if install_loc else None,
                                Path(display_icon) if display_icon else None,
                            ):
                                if raw and raw.is_file() and raw.name.lower() in ("lceda-pro.exe", "easyeda-pro.exe"):
                                    if raw not in found:
                                        found.append(raw)
                    except OSError:
                        continue
    return found


def _discover_from_running_process() -> list[Path]:
    """Fallback on Windows: inspect running lceda-pro / easyeda-pro executable paths."""
    if os.name != "nt":
        return []
    cmd = (
        "Get-Process -Name 'lceda-pro','easyeda-pro' -ErrorAction SilentlyContinue "
        "| Select-Object -ExpandProperty Path -Unique"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except OSError:
        return []
    paths: list[Path] = []
    for line in proc.stdout.splitlines():
        candidate = Path(line.strip())
        if candidate.is_file() and candidate not in paths:
            paths.append(candidate)
    return paths


def find_cli_executable(explicit_path: str | Path | None = None) -> tuple[Path | None, str]:
    """Locate the JLCEDA Pro / EasyEDA Pro executable without downloading or modifying anything."""
    if explicit_path:
        path = Path(explicit_path).expanduser()
        return (path if path.is_file() else None), "explicit"

    for env_var in ("LCEDA_PRO_CLI", "EASYEDA_PRO_CLI"):
        val = os.environ.get(env_var)
        if val:
            path = Path(val).expanduser()
            if path.is_file():
                return path, f"env:{env_var}"

    for binary in ("lceda-pro", "easyeda-pro", "lceda-pro.exe", "easyeda-pro.exe"):
        hit = shutil.which(binary)
        if hit:
            return Path(hit), "PATH"

    reg_hits = _discover_from_windows_registry()
    if reg_hits:
        return reg_hits[0], "windows-registry"

    proc_hits = _discover_from_running_process()
    if proc_hits:
        return proc_hits[0], "running-process"

    return None, "not-found"


def _parse_json_envelope(stdout: str) -> dict[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        # Some desktop wrapper calls print extra lines before/after the final JSON envelope.
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
        return None


def run_cli(
    cli_path: str | Path,
    args: list[str],
    timeout_s: float = 60.0,
) -> CliResult:
    """Invoke the desktop CLI using explicit UTF-8 capture (avoids PowerShell pipe loss)."""
    proc = subprocess.run(
        [str(cli_path), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    return CliResult(
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        payload=_parse_json_envelope(proc.stdout),
    )


def _require_ok(result: CliResult, label: str) -> Any:
    if result.payload is None:
        raise EdaCliError(
            f"CLI `{label}` did not return a JSON envelope (rc={result.returncode}): "
            f"{(result.stderr or result.stdout).strip()[:400]}"
        )
    if not result.payload.get("ok"):
        raise EdaCliError(f"CLI `{label}` failed: {json.dumps(result.payload, ensure_ascii=False)}")
    return result.payload.get("value")


def doctor(cli_path: str | Path, timeout_s: float = 30.0) -> dict[str, Any]:
    return _require_ok(run_cli(cli_path, ["doctor"], timeout_s=timeout_s), "doctor")


def mode_query(cli_path: str | Path, timeout_s: float = 30.0) -> dict[str, Any]:
    return _require_ok(run_cli(cli_path, ["mode", "query"], timeout_s=timeout_s), "mode query")


def session_list(cli_path: str | Path, timeout_s: float = 30.0) -> list[dict[str, Any]]:
    value = _require_ok(run_cli(cli_path, ["session", "list"], timeout_s=timeout_s), "session list")
    if not isinstance(value, list):
        raise EdaCliError(f"Unexpected `session list` value type: {type(value).__name__}")
    return value


def get_alive_sessions(cli_path: str | Path, timeout_s: float = 30.0) -> list[dict[str, Any]]:
    return [s for s in session_list(cli_path, timeout_s=timeout_s) if s.get("status") == "alive"]


def get_active_user_session(cli_path: str | Path, timeout_s: float = 30.0) -> dict[str, Any] | None:
    alive = get_alive_sessions(cli_path, timeout_s=timeout_s)
    for session in alive:
        if session.get("origin") == "user" and not session.get("headless"):
            return session
    return alive[0] if alive else None


def invoke_js(
    cli_path: str | Path,
    session_id: str,
    code: str,
    args: dict[str, Any] | None = None,
    timeout_ms: int = 60000,
    ext_uuid: str = "eda",
) -> Any:
    """Execute an async JS snippet inside an EDA session via a pure-ASCII --code-file.

    Calls MUST be serialized per session; concurrent exports can return null.
    """
    if args is not None and not isinstance(args, dict):
        raise ValueError("invoke_js `args` must be a JSON object (dict) or None.")

    tmp_dir = get_ascii_temp_dir()
    snippet_path = tmp_dir / f"olr_{uuid.uuid4().hex}.js"
    snippet_path.write_text(code, encoding="utf-8")
    cli_args = [
        "invoke",
        "--session",
        str(session_id),
        "--code-file",
        snippet_path.as_posix(),
        "--timeout",
        str(int(timeout_ms)),
        "--ext-uuid",
        ext_uuid,
    ]
    if args is not None:
        cli_args.extend(["--args", json.dumps(args, ensure_ascii=False)])

    try:
        result = run_cli(cli_path, cli_args, timeout_s=max(30.0, timeout_ms / 1000.0 + 15.0))
        return _require_ok(result, "invoke")
    finally:
        try:
            snippet_path.unlink(missing_ok=True)
        except OSError:
            pass
