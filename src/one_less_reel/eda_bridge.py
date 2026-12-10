"""Safe wrapper around the JLCEDA Pro / EasyEDA Pro desktop CLI."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator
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


def resolve_eprj3_path(path: str | Path) -> tuple[Path, Path]:
    """Resolve either an .eprj3 manifest file or its containing folder to (project_dir, eprj3_file)."""
    target = Path(path).expanduser().resolve()
    if target.is_file():
        if target.suffix.lower() != ".eprj3":
            raise EdaCliError(f"Expected an .eprj3 project file or directory, got: {target}")
        return target.parent, target
    if target.is_dir():
        manifests = sorted(target.glob("*.eprj3"))
        if len(manifests) == 1:
            return target, manifests[0]
        if len(manifests) == 0:
            raise EdaCliError(f"No .eprj3 manifest file found inside directory: {target}")
        raise EdaCliError(
            f"Multiple .eprj3 files found inside {target}; pass the explicit .eprj3 file path."
        )
    raise EdaCliError(f"Project path does not exist: {target}")


def compute_project_hashes(project_dir: str | Path) -> dict[str, str]:
    """Return sorted POSIX-relative file path -> SHA-256 hex digest for every file under project_dir."""
    root = Path(project_dir).expanduser().resolve()
    if not root.is_dir():
        raise EdaCliError(f"Project directory does not exist: {root}")
    hashes: dict[str, str] = {}
    for file_path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = file_path.relative_to(root).as_posix()
        digest = hashlib.sha256()
        with file_path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        hashes[rel] = digest.hexdigest()
    return hashes


def count_disk_documents(project_dir: str | Path, manifest_file: str | Path | None = None) -> tuple[int, int]:
    """Return (schematic_sheet_count, pcb_count) declared in the .eprj3 JSON manifest.

    Prefer `profile.sheets` (linked to `profile.schematics`) and `profile.pcbs` over raw
    directory globbing because `.eprj3` folders may also hold simulation pages or CBB blocks
    under `sch/` that `dmt_Schematic.getAllSchematicsInfo()` does not list as board sheets.
    """
    root = Path(project_dir).expanduser().resolve()
    manifest = Path(manifest_file).expanduser().resolve() if manifest_file else None
    if manifest is None:
        manifests = sorted(root.glob("*.eprj3"))
        if len(manifests) == 1:
            manifest = manifests[0]

    if manifest and manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            profile = data.get("profile") if isinstance(data, dict) else None
            if isinstance(profile, dict) and ("sheets" in profile or "pcbs" in profile):
                schematics = profile.get("schematics")
                sheets = profile.get("sheets")
                pcbs = profile.get("pcbs")
                if isinstance(sheets, dict) and isinstance(schematics, dict):
                    valid_sch_uuids = set(schematics.keys())
                    sheet_count = sum(
                        1
                        for s in sheets.values()
                        if isinstance(s, dict)
                        and (not valid_sch_uuids or s.get("schematic_uuid") in valid_sch_uuids)
                    )
                elif isinstance(sheets, dict):
                    sheet_count = len(sheets)
                else:
                    sheet_count = 0
                pcb_count = len(pcbs) if isinstance(pcbs, dict) else 0
                return sheet_count, pcb_count
        except (OSError, json.JSONDecodeError):
            pass

    sch_dir = root / "sch"
    pcb_dir = root / "pcb"
    sch_pages = len(list(sch_dir.rglob("*.esch2"))) if sch_dir.is_dir() else 0
    pcbs = len(list(pcb_dir.rglob("*.epcb2"))) if pcb_dir.is_dir() else 0
    return sch_pages, pcbs


def wait_for_project_ready(
    cli_path: str | Path,
    session_id: str,
    *,
    expected_sch_pages: int = 0,
    expected_pcbs: int = 0,
    timeout_s: float = 45.0,
) -> dict[str, Any]:
    """Wait until a freshly opened EDA session finishes loading its project tree and pages."""
    code = r"""
    const args = __CLI__.args || {};
    const budgetMs = args.timeoutMs || 45000;
    const minPages = args.expectedSchPages || 0;
    const minPcbs = args.expectedPcbs || 0;
    const deadline = Date.now() + budgetMs;
    let lastState = null;
    while (Date.now() < deadline) {
      try {
        const proj = await eda.dmt_Project.getCurrentProjectInfo();
        if (proj && proj.uuid) {
          const schs = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
          const pcbs = (await eda.dmt_Pcb.getAllPcbsInfo()) || [];
          const pageCount = Array.isArray(schs)
            ? schs.reduce((sum, s) => sum + (Array.isArray(s && s.page) ? s.page.length : 0), 0)
            : 0;
          const pcbCount = Array.isArray(pcbs) ? pcbs.length : 0;
          lastState = { uuid: proj.uuid, schematicCount: schs.length, pageCount, pcbCount };
          if (pageCount >= minPages && pcbCount >= minPcbs && (minPages > 0 || minPcbs > 0 || Array.isArray(schs))) {
            return {
              uuid: proj.uuid,
              friendlyName: proj.friendlyName || proj.name || null,
              schematicCount: schs.length,
              pageCount,
              pcbCount,
            };
          }
        }
      } catch (e) {
        lastState = { error: String(e) };
      }
      await new Promise((resolve) => setTimeout(resolve, 400));
    }
    throw new Error(
      `Project did not finish loading within ${budgetMs}ms (expected pages>=${minPages}, pcbs>=${minPcbs}, last=${JSON.stringify(lastState)})`
    );
    """
    result = invoke_js(
        cli_path,
        session_id,
        code,
        args={
            "timeoutMs": int(timeout_s * 1000),
            "expectedSchPages": int(expected_sch_pages),
            "expectedPcbs": int(expected_pcbs),
        },
        timeout_ms=int((timeout_s + 10.0) * 1000),
    )
    if not isinstance(result, dict) or not result.get("uuid"):
        raise EdaCliError(f"Project failed to report ready metadata: {result}")
    return result


def open_project(
    cli_path: str | Path,
    eprj3_file: str | Path,
    headless: bool = False,
    timeout_s: float = 90.0,
    wait_ready: bool = True,
) -> str:
    """Open an .eprj3 project via the desktop CLI and return its sessionId."""
    project_dir, manifest = resolve_eprj3_path(eprj3_file)
    expected_pages, expected_pcbs = count_disk_documents(project_dir, manifest)
    path_str = manifest.as_posix()
    cli_args = ["open", "--path", path_str, "--headless", "true" if headless else "false"]
    value = _require_ok(run_cli(cli_path, cli_args, timeout_s=timeout_s), "open")
    if isinstance(value, dict) and value.get("sessionId"):
        sid = str(value["sessionId"])
    elif isinstance(value, str) and value:
        sid = value
    else:
        raise EdaCliError(f"Unexpected `open` return payload: {json.dumps(value, ensure_ascii=False)}")
    if wait_ready:
        time.sleep(1.0)
        try:
            wait_for_project_ready(
                cli_path,
                sid,
                expected_sch_pages=expected_pages,
                expected_pcbs=expected_pcbs,
                timeout_s=min(45.0, timeout_s),
            )
        except Exception:
            try:
                close_session(cli_path, sid, destroy=True)
            except EdaCliError:
                pass
            raise
    return sid


def close_session(
    cli_path: str | Path,
    session_id: str,
    destroy: bool = True,
    timeout_s: float = 30.0,
) -> None:
    """Close a CLI-owned session (pass destroy=True to reclaim visible renderer windows)."""
    cli_args = [
        "session",
        "close",
        "--session",
        str(session_id),
        "--destroy",
        "true" if destroy else "false",
    ]
    _require_ok(run_cli(cli_path, cli_args, timeout_s=timeout_s), "session close")


def _same_path(left: str | None, right: Path) -> bool:
    if not left:
        return False
    try:
        return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(str(right.resolve()))
    except OSError:
        return False


@contextlib.contextmanager
def temp_project_copy(
    project_path: str | Path,
) -> Iterator[tuple[Path, Path]]:
    """Copy an .eprj3 folder project into a throwaway ASCII directory for truly zero-mutation reads.

    JLCEDA Pro opens `.eprj3` folders in two-way sync mode and can rewrite manifest/`.ecfg`
    metadata even during read-only inspection of older projects.
    """
    src_dir, src_manifest = resolve_eprj3_path(project_path)
    base = get_ascii_temp_dir() / f"olr_ro_{uuid.uuid4().hex[:8]}"
    copy_dir = base / "proj"
    base.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_dir, copy_dir)
    try:
        yield copy_dir, copy_dir / src_manifest.name
    finally:
        for delay in (0.25, 0.5, 1.0, 0.0):
            try:
                if base.exists():
                    shutil.rmtree(base)
                break
            except OSError:
                if delay > 0:
                    time.sleep(delay)
                else:
                    shutil.rmtree(base, ignore_errors=True)


@contextlib.contextmanager
def eda_session(
    cli_path: str | Path,
    *,
    project_path: str | Path | None = None,
    session_id: str | None = None,
    headless: bool = False,
    reuse_existing: bool = True,
) -> Iterator[tuple[str, bool]]:
    """Yield (session_id, owned_by_cli). Never closes sessions not opened by this context manager."""
    if session_id:
        yield str(session_id), False
        return

    if project_path is not None:
        _, eprj3_file = resolve_eprj3_path(project_path)
        if reuse_existing:
            for existing in get_alive_sessions(cli_path):
                if _same_path(existing.get("path"), eprj3_file):
                    yield str(existing["sessionId"]), False
                    return
        opened_id = open_project(cli_path, eprj3_file, headless=headless)
        try:
            yield opened_id, True
        finally:
            try:
                close_session(cli_path, opened_id, destroy=True)
            except EdaCliError:
                pass
        return

    active = get_active_user_session(cli_path)
    if not active or not active.get("sessionId"):
        raise EdaCliError(
            "No alive JLCEDA Pro session found. Open a project in JLCEDA Pro or pass --project <path.eprj3>."
        )
    yield str(active["sessionId"]), False


FETCH_LIB_DEVICES_JS_HELPER = r"""
async function fetchLibDevicesWithRetry(lcscIds, chunkSize = 25, retryChunkSize = 5) {
  const devices = {};
  const errors = [];
  const uniqueIds = Array.from(
    new Set((Array.isArray(lcscIds) ? lcscIds : []).map((x) => String(x || '').trim().toUpperCase()).filter(Boolean))
  ).sort();

  function store(resp) {
    const list = Array.isArray(resp) ? resp : (resp ? [resp] : []);
    for (const dev of list) {
      if (!dev || typeof dev !== 'object') continue;
      const other = dev.otherProperty || {};
      const cid = String(other['Supplier Part'] || '').trim().toUpperCase();
      if (cid && !devices[cid]) {
        devices[cid] = {
          uuid: dev.uuid || null,
          libraryUuid: dev.libraryUuid || null,
          name: dev.name || null,
          description: dev.description || '',
          otherProperty: other,
        };
      }
    }
  }

  for (let i = 0; i < uniqueIds.length; i += chunkSize) {
    const batch = uniqueIds.slice(i, i + chunkSize);
    try {
      store(await eda.lib_Device.getByLcscIds(batch));
    } catch (e) {
      errors.push({ batch, error: String(e) });
    }
  }

  const missing = uniqueIds.filter((cid) => !devices[cid]);
  for (let i = 0; i < missing.length; i += retryChunkSize) {
    const batch = missing.slice(i, i + retryChunkSize);
    try {
      store(await eda.lib_Device.getByLcscIds(batch));
    } catch (e) {
      errors.push({ batch, retry: true, error: String(e) });
    }
  }

  return { devices, errors };
}
"""

_FETCH_LIB_DEVICES_SNIPPET = (
    FETCH_LIB_DEVICES_JS_HELPER
    + "\nconst ids = (__CLI__.args && Array.isArray(__CLI__.args.lcscIds)) ? __CLI__.args.lcscIds : [];\n"
    + "return await fetchLibDevicesWithRetry(ids);\n"
)


def fetch_lib_devices(
    cli_path: str | Path,
    session_id: str,
    lcsc_ids: list[str] | set[str],
    *,
    timeout_ms: int = 45000,
) -> dict[str, dict[str, Any]]:
    """Fetch authoritative `eda.lib_Device` entries with chunking and a retry pass for missed IDs."""
    normalized = sorted({str(x).strip().upper() for x in lcsc_ids if str(x).strip()})
    if not normalized:
        return {}
    result = invoke_js(
        cli_path,
        session_id,
        _FETCH_LIB_DEVICES_SNIPPET,
        args={"lcscIds": normalized},
        timeout_ms=timeout_ms,
    )
    if not isinstance(result, dict) or not isinstance(result.get("devices"), dict):
        raise EdaCliError(f"Unexpected lib_Device fetch payload: {type(result).__name__}")
    return result["devices"]
