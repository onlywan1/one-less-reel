"""LLM-assisted constraint parser and netlist circuit-role adviser for one-less-reel.

Safety contract: the model may interpret natural-language constraints and recommend locking
additional critical resistors based on schematic net/pin context, but it can NEVER relax or
override the deterministic safety gate in `planner.py` (`rules/safety_policy.yaml`).
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .planner import create_plan, load_pricing_profile, render_plan_markdown, verify_plan_targets_in_eda
from .pricing import list_pricing_profiles
from .spec_parser import normalize_lcsc_id

STANDARD_ROLES = (
    "led_current_limit",
    "pull_up_pull_down",
    "reset_boot_strap",
    "power_feedback",
    "usb_cc_protocol",
    "current_sense",
    "charge_prog",
    "oscillator_timing",
    "usb_diff_series",
    "rf_matching",
    "voltage_reference",
    "analog_precision",
    "rc_timing",
    "general_non_critical",
    "unknown",
)

CRITICAL_ROLES = frozenset(
    {
        "power_feedback",
        "usb_cc_protocol",
        "current_sense",
        "charge_prog",
        "oscillator_timing",
        "usb_diff_series",
        "rf_matching",
        "voltage_reference",
        "analog_precision",
        "rc_timing",
    }
)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_UNCLOSED_THINK_RE = re.compile(r"<think>.*$", re.IGNORECASE | re.DOTALL)
_FENCE_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.IGNORECASE | re.DOTALL)

SYSTEM_PROMPT = """\
你是硬件 SMT 换料决策助手“少换一盘（one-less-reel）”的语义解析与电路角色判读模块。
你的任务只有两项：
1. 把用户的自然语言要求解析为结构化 `constraints`。
2. 结合每个扩展库贴片电阻的 `net_names`（所连网络）和 `signal_peers`（非电源轨对端器件引脚），标注其最可能的电路角色 `role` 及是否建议锁定 `lock_recommended`。

严格要求：
- 只能输出 **单个合法 JSON 对象**，不要输出任何额外解释、Markdown 标题或前后缀文字。
- `constraints.locked_designators` **只填写用户原文里明确点出位号编号的器件**（例如用户写“R5 保留不要换”才填 `["R5"]`）；若用户只说“关键引脚 / 精密电阻 / 定时网络别动”而未点名具体位号，`locked_designators` **必须留空 `[]`**，改为在对应的 `roles.<位号>` 中设 `"lock_recommended": true`。
- `constraints.locked_lcscs` 同样只填写用户原文明确点名的立创 `Cxxxx` 编号。
- 不得编造不存在的位号、网络名或引脚名；若连接证据不足，请填 `"role": "unknown"` 并谨慎处理。
- 涉及以下电路角色时必须设 `"lock_recommended": true`：电源反馈分压（power_feedback）、USB-C CC 下拉/协议（usb_cc_protocol）、电流采样（current_sense）、充电电流设定（charge_prog）、晶振/时钟（oscillator_timing）、USB 差分串阻（usb_diff_series）、射频匹配（rf_matching）、电压基准（voltage_reference）、精密模拟/薄膜电阻（analog_precision）、RC 定时网络（rc_timing）。
- 仅 LED 限流（led_current_limit）、普通按键/GPIO 上下拉（pull_up_pull_down）、普通非关键偏置（general_non_critical）可设 `"lock_recommended": false`。
- 最终是否替换仍由下游确定性安全闸门与整单去重换料费算账器决定，你无需手算总价。

`role` 枚举值：
led_current_limit, pull_up_pull_down, reset_boot_strap, power_feedback, usb_cc_protocol, current_sense, charge_prog, oscillator_timing, usb_diff_series, rf_matching, voltage_reference, analog_precision, rc_timing, general_non_critical, unknown

输出 JSON 模板：
{
  "constraints": {
    "profile_id": "jlc_cn_economy",
    "board_qty": 5,
    "locked_designators": ["R5"],
    "locked_lcscs": [],
    "allow_preferred": true
  },
  "roles": {
    "R1": {
      "role": "usb_cc_protocol",
      "lock_recommended": true,
      "evidence_nets": ["CC1"],
      "reason": "简明中文理由，引用实际网络或对端引脚"
    }
  },
  "user_notes": "一句话复述用户约束并指出需人工留意之处"
}
"""


def _available_profile_ids() -> list[str]:
    profiles = list_pricing_profiles()
    ids = [str(p.get("profile_id")) for p in profiles if p.get("profile_id")]
    return ids or ["jlc_cn_economy", "jlc_cn_standard", "jlcpcb_economy"]


def _compact_scan_context(scan_report: dict[str, Any], *, max_peers_per_part: int = 16) -> dict[str, Any]:
    extended_resistors: list[dict[str, Any]] = []
    for comp in scan_report.get("components") or []:
        if not comp.get("is_resistor"):
            continue
        if comp.get("part_class") not in ("extended", "unknown"):
            continue
        sig_peers = [
            {
                "net": p.get("net"),
                "designator": p.get("designator"),
                "pin": p.get("pin_name") or p.get("pin_number"),
                "mfr": p.get("mfr"),
            }
            for p in (comp.get("connected_peers") or [])
            if not p.get("is_power_rail")
        ][:max_peers_per_part]
        spec = comp.get("spec") or {}
        extended_resistors.append(
            {
                "designator": comp.get("designator"),
                "lcsc": comp.get("lcsc"),
                "mfr": comp.get("mfr"),
                "value": comp.get("value"),
                "package": spec.get("package") or comp.get("supplier_footprint"),
                "tolerance_fraction": spec.get("tolerance_fraction"),
                "power_mw": spec.get("power_mw"),
                "voltage_v": spec.get("voltage_v"),
                "resistor_type": spec.get("resistor_type"),
                "net_names": comp.get("net_names") or [],
                "signal_peers": sig_peers,
            }
        )
    proj = scan_report.get("project") or {}
    return {
        "project_name": proj.get("friendlyName") or proj.get("name") or "未命名工程",
        "available_profiles": _available_profile_ids(),
        "default_pricing_profile": (scan_report.get("pricing") or {}).get("profile_id") or "jlc_cn_economy",
        "bom_component_count": (scan_report.get("summary") or {}).get("bom_component_count"),
        "extended_resistors": extended_resistors,
    }


def build_adviser_messages(
    scan_report: dict[str, Any],
    user_request: str,
    *,
    default_profile: str = "jlc_cn_economy",
    default_boards: int = 5,
) -> list[dict[str, str]]:
    """Construct compact, deterministic system + user messages for any chat-completions model."""
    context = _compact_scan_context(scan_report)
    user_payload = {
        "defaults": {
            "profile_id": default_profile,
            "board_qty": default_boards,
            "allow_preferred": True,
        },
        "user_request": user_request.strip() or "按默认经济型 SMT 评估普通贴片电阻替换方案，保留关键电路电阻不动。",
        "board_context": context,
    }
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, indent=2)},
    ]


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract the first valid JSON object from an LLM response (tolerates <think> and code fences)."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("Empty LLM response text.")
    cleaned = _THINK_BLOCK_RE.sub("", raw_text)
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned).strip()
    if not cleaned:
        raise ValueError("Empty LLM response text after removing <think> block.")

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    for fence in _FENCE_JSON_RE.finditer(cleaned):
        try:
            parsed = json.loads(fence.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed

    start = cleaned.find("{")
    while start != -1:
        depth = 0
        in_str = False
        escaped = False
        for idx in range(start, len(cleaned)):
            ch = cleaned[idx]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        snippet = cleaned[start : idx + 1]
                        try:
                            parsed = json.loads(snippet)
                            if isinstance(parsed, dict):
                                return parsed
                        except json.JSONDecodeError:
                            break
        start = cleaned.find("{", start + 1)

    raise ValueError("No valid JSON object found in LLM response.")


def _coerce_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("true", "yes", "1"):
            return True
        if low in ("false", "no", "0"):
            return False
    return default


def sanitize_adviser_output(
    raw_obj: dict[str, Any],
    scan_report: dict[str, Any],
    *,
    default_profile: str = "jlc_cn_economy",
    default_boards: int = 5,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], str, list[str]]:
    """Validate and normalize untrusted LLM JSON before feeding it into `create_plan`."""
    warnings: list[str] = []
    valid_profiles = set(_available_profile_ids())
    board_designators = {
        str(c.get("designator") or "").strip().upper()
        for c in (scan_report.get("components") or [])
        if c.get("designator")
    }

    raw_constraints = raw_obj.get("constraints")
    if not isinstance(raw_constraints, dict):
        warnings.append("LLM 输出缺少 `constraints` 对象，已回退默认值。")
        raw_constraints = {}

    profile_raw = str(raw_constraints.get("profile_id") or "").strip()
    if profile_raw in valid_profiles:
        profile_id = profile_raw
    else:
        if profile_raw:
            warnings.append(f"LLM 返回未知计费口径 `{profile_raw}`，已回退 `{default_profile}`。")
        profile_id = default_profile

    qty_raw = raw_constraints.get("board_qty")
    if isinstance(qty_raw, bool) or qty_raw is None:
        board_qty = default_boards
    else:
        try:
            qty_int = int(qty_raw)
            if 1 <= qty_int <= 100_000:
                board_qty = qty_int
            else:
                warnings.append(f"LLM 返回异常板数 `{qty_raw}`，已回退 `{default_boards}`。")
                board_qty = default_boards
        except (TypeError, ValueError):
            warnings.append(f"LLM 返回无法解析的板数 `{qty_raw}`，已回退 `{default_boards}`。")
            board_qty = default_boards

    raw_locked_des = raw_constraints.get("locked_designators")
    locked_designators: list[str] = []
    if isinstance(raw_locked_des, list):
        seen_d: set[str] = set()
        for item in raw_locked_des:
            token = str(item or "").strip().upper()
            if not token or token in seen_d:
                continue
            seen_d.add(token)
            locked_designators.append(token)
            if board_designators and token not in board_designators:
                warnings.append(f"LLM 锁定位号 `{token}` 未出现在当前 BOM 中（已保守保留锁定项）。")

    raw_locked_lcsc = raw_constraints.get("locked_lcscs")
    locked_lcscs: list[str] = []
    if isinstance(raw_locked_lcsc, list):
        seen_c: set[str] = set()
        for item in raw_locked_lcsc:
            cid = normalize_lcsc_id(item)
            if cid and cid not in seen_c:
                seen_c.add(cid)
                locked_lcscs.append(cid)
            elif item:
                warnings.append(f"LLM 锁定料号 `{item}` 不是合法立创 C 编号，已忽略。")

    allow_preferred = _coerce_bool(raw_constraints.get("allow_preferred"), default=True)

    constraints = {
        "profile_id": profile_id,
        "board_qty": board_qty,
        "locked_designators": locked_designators,
        "locked_lcscs": locked_lcscs,
        "allow_preferred": allow_preferred,
    }

    raw_roles = raw_obj.get("roles")
    roles: dict[str, dict[str, Any]] = {}
    if isinstance(raw_roles, dict):
        for raw_des, entry in raw_roles.items():
            des = str(raw_des or "").strip().upper()
            if not des or not isinstance(entry, dict):
                continue
            role = str(entry.get("role") or "unknown").strip().lower()
            if role not in STANDARD_ROLES:
                warnings.append(f"{des}: 未知电路角色 `{role}`，已归类为 `unknown`。")
                role = "unknown"
            raw_lock = entry.get("lock_recommended")
            if isinstance(raw_lock, bool):
                lock_recommended = raw_lock
            else:
                lock_recommended = role in CRITICAL_ROLES
            ev_nets = entry.get("evidence_nets")
            nets_clean = [str(n).strip() for n in ev_nets if str(n).strip()] if isinstance(ev_nets, list) else []
            reason = str(entry.get("reason") or "").strip()
            roles[des] = {
                "role": role,
                "lock_recommended": lock_recommended,
                "evidence_nets": nets_clean,
                "reason": reason,
            }

    user_notes = str(raw_obj.get("user_notes") or "").strip()
    return constraints, roles, user_notes, warnings


def _sanitize_url_host(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return parsed.netloc or parsed.path


def call_llm_provider(
    *,
    base_url: str,
    model: str,
    messages: list[dict[str, str]],
    api_key: str,
    provider_type: str = "openai_compatible",
    temperature: float | None = 0.0,
    timeout_s: float = 90.0,
    max_tokens: int = 4096,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Call an OpenAI-compatible or native Anthropic Messages endpoint using Python stdlib only."""
    t0 = time.perf_counter()
    ptype = provider_type.strip().lower()
    headers = {"Content-Type": "application/json", "User-Agent": f"one-less-reel/{__version__}"}
    if extra_headers:
        headers.update({str(k): str(v) for k, v in extra_headers.items()})

    if ptype == "anthropic":
        url = base_url.rstrip("/")
        if not url.endswith("/messages"):
            url = f"{url}/messages"
        headers["x-api-key"] = api_key
        headers.setdefault("anthropic-version", "2023-06-01")
        system_text = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        user_msgs = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": int(max_tokens),
            "system": system_text,
            "messages": user_msgs,
        }
        if temperature is not None:
            payload["temperature"] = float(temperature)
        try:
            data = _post_json(url, payload, headers, timeout_s=timeout_s)
        except RuntimeError as exc:
            if "HTTP 400" in str(exc) and "temperature" in payload:
                payload = {k: v for k, v in payload.items() if k != "temperature"}
                data = _post_json(url, payload, headers, timeout_s=timeout_s)
            else:
                raise
        content_blocks = data.get("content") or []
        text = "\n".join(str(b.get("text") or "") for b in content_blocks if isinstance(b, dict) and b.get("type") == "text")
        return {
            "text": text,
            "model_reported": data.get("model") or model,
            "usage": data.get("usage") or {},
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "endpoint_host": _sanitize_url_host(url),
        }

    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = f"{url}/chat/completions"
    headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "response_format": {"type": "json_object"},
    }
    if temperature is not None:
        payload["temperature"] = float(temperature)

    # Gracefully drop optional `response_format` and/or `temperature` when a model rejects
    # non-default values (observed live on Claude 5 Haiku and several reasoning endpoints).
    data: dict[str, Any] | None = None
    for _ in range(3):
        try:
            data = _post_json(url, payload, headers, timeout_s=timeout_s)
            break
        except RuntimeError as exc:
            err_lower = str(exc).lower()
            if "http 400" not in err_lower:
                raise
            changed = False
            if "temperature" in payload and "temperature" in err_lower:
                payload = {k: v for k, v in payload.items() if k != "temperature"}
                changed = True
            if "response_format" in payload and (not changed or "response_format" in err_lower or "json" in err_lower):
                payload = {k: v for k, v in payload.items() if k != "response_format"}
                changed = True
            if not changed and "temperature" in payload:
                payload = {k: v for k, v in payload.items() if k != "temperature"}
                changed = True
            if not changed:
                raise
    assert data is not None

    choices = data.get("choices") or []
    choice0 = choices[0] if choices and isinstance(choices[0], dict) else {}
    msg = choice0.get("message") if isinstance(choice0.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, list):
        text = "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    else:
        text = str(content or "")
    # Do not scrape raw `reasoning_content` when final `content` is empty (e.g. token cutoff);
    # returning empty text lets `run_adviser` fail closed instead of adopting a mid-thought draft JSON.
    return {
        "text": text,
        "model_reported": data.get("model") or model,
        "usage": data.get("usage") or {},
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "endpoint_host": _sanitize_url_host(url),
    }


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    timeout_s: float,
    retries: int = 1,
) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    host = _sanitize_url_host(url)
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
            if exc.code in (429, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"LLM API HTTP {exc.code} from {host}: {err_body}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            reason = getattr(exc, "reason", exc)
            raise RuntimeError(f"LLM API connection error to {host}: {reason}") from None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"LLM API returned invalid JSON from {host}: {exc}") from None
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Unexpected non-object JSON payload from {host}")
    return parsed


def run_adviser(
    scan_report: dict[str, Any],
    user_request: str,
    *,
    llm_response_text: str | None = None,
    provider: dict[str, Any] | None = None,
    default_profile: str | None = None,
    default_boards: int = 5,
    policy_path: str | Path | None = None,
    catalog_path: str | Path | None = None,
    verify_targets: bool = False,
    cli_path: str | Path | None = None,
    session_id: str | None = None,
    project_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run LLM constraint + circuit-role interpretation followed by the deterministic safety planner."""
    fallback_profile = (
        default_profile
        or (scan_report.get("pricing") or {}).get("profile_id")
        or "jlc_cn_economy"
    )
    # Validate default profile exists up front.
    load_pricing_profile(fallback_profile)

    messages = build_adviser_messages(
        scan_report,
        user_request,
        default_profile=fallback_profile,
        default_boards=default_boards,
    )
    llm_meta: dict[str, Any] = {
        "mode": "response_injected" if llm_response_text is not None else "api",
        "vendor": (provider or {}).get("vendor"),
        "model_requested": (provider or {}).get("model"),
        "model_reported": None,
        "endpoint_host": None,
        "latency_ms": None,
        "usage": {},
        "json_valid": False,
        "parse_error": None,
    }

    raw_text = llm_response_text
    if raw_text is None:
        if not provider:
            raise ValueError("Provide either `provider` config or `llm_response_text`.")
        api_key_env = str(provider.get("api_key_env") or "").strip()
        api_key = os.environ.get(api_key_env, "").strip() if api_key_env else ""
        if not api_key:
            raise RuntimeError(f"Environment variable `{api_key_env or '<unset>'}` is missing or empty.")
        call_res = call_llm_provider(
            base_url=str(provider["base_url"]),
            model=str(provider["model"]),
            messages=messages,
            api_key=api_key,
            provider_type=str(provider.get("provider_type") or "openai_compatible"),
            temperature=None if "temperature" in provider and provider.get("temperature") is None else float(provider.get("temperature", 0.0)),
            timeout_s=float(provider.get("timeout_s", 120.0)),
            max_tokens=int(provider.get("max_tokens", 4096)),
            extra_headers=provider.get("extra_headers"),
        )
        raw_text = call_res["text"]
        llm_meta["model_reported"] = call_res["model_reported"]
        llm_meta["endpoint_host"] = call_res["endpoint_host"]
        llm_meta["latency_ms"] = call_res["latency_ms"]
        llm_meta["usage"] = call_res["usage"]

    sanitize_warnings: list[str] = []
    user_notes = ""
    try:
        parsed_obj = extract_json_object(raw_text)
        llm_meta["json_valid"] = True
        constraints, roles, user_notes, sanitize_warnings = sanitize_adviser_output(
            parsed_obj,
            scan_report,
            default_profile=fallback_profile,
            default_boards=default_boards,
        )
    except ValueError as exc:
        llm_meta["parse_error"] = str(exc)
        # Fail closed on unparseable/truncated LLM replies (e.g. upstream output-token cutoff) so explicit
        # user locks or profile switches in `user_request` can never be silently dropped.
        all_ext_res = [
            str(c.get("designator") or "").strip().upper()
            for c in (scan_report.get("components") or [])
            if c.get("is_resistor") and c.get("part_class") == "extended" and c.get("designator")
        ]
        sanitize_warnings.append(
            f"LLM 输出 JSON 解析失败（{exc}）；为防止漏掉用户自然语言中的锁定或工艺档位要求，"
            "已触发 fail-closed 保护，锁定全部扩展库电阻并建议维持原样。"
        )
        constraints = {
            "profile_id": fallback_profile,
            "board_qty": default_boards,
            "locked_designators": [],
            "locked_lcscs": [],
            "allow_preferred": True,
        }
        roles = {
            des: {
                "role": "unknown",
                "lock_recommended": True,
                "evidence_nets": [],
                "reason": "LLM 返回非完整 JSON（可能被上游截断），fail-closed 保护禁止自动替换。",
            }
            for des in all_ext_res
        }

    plan = create_plan(
        scan_report,
        profile_ref=constraints["profile_id"],
        policy_path=policy_path,
        catalog_path=catalog_path,
        board_qty=constraints["board_qty"],
        locked_designators=constraints["locked_designators"],
        locked_lcscs=constraints["locked_lcscs"],
        allow_preferred=constraints["allow_preferred"],
        role_annotations=roles,
    )
    if verify_targets and cli_path is not None:
        verify_plan_targets_in_eda(
            cli_path,
            plan,
            policy_path=policy_path,
            session_id=session_id,
            project_path=project_path,
        )

    hard_lock_overrides: list[dict[str, Any]] = []
    for dec in plan.get("decisions") or []:
        des = str(dec.get("designator") or "").upper()
        role_entry = roles.get(des)
        if role_entry and role_entry.get("lock_recommended") is False and dec.get("status") in (
            "REJECTED_SAFETY",
            "PENDING_REVIEW",
        ):
            hard_lock_overrides.append(
                {
                    "designator": dec.get("designator"),
                    "lcsc": dec.get("lcsc"),
                    "llm_role": role_entry.get("role"),
                    "enforced_status": dec.get("status"),
                    "reasons": list(dec.get("reasons") or []),
                }
            )

    return {
        "schema_version": "0.1",
        "tool_version": __version__,
        "advised_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "user_request": user_request,
        "llm": llm_meta,
        "parsed_constraints": constraints,
        "role_annotations": roles,
        "user_notes": user_notes,
        "sanitize_warnings": sanitize_warnings,
        "hard_lock_overrides": hard_lock_overrides,
        "plan": plan,
    }


def render_adviser_markdown(advice: dict[str, Any]) -> str:
    """Format the combined LLM interpretation + deterministic plan memo as Chinese Markdown."""
    llm = advice.get("llm") or {}
    c = advice.get("parsed_constraints") or {}
    lines = [
        "# AI 辅助换料决策摘要（one-less-reel advise）",
        "",
        f"- **原始需求**：{advice.get('user_request') or '（默认）'}",
        f"- **模型信息**：mode=`{llm.get('mode')}` / vendor=`{llm.get('vendor') or '-'}` / model=`{llm.get('model_reported') or llm.get('model_requested') or '-'}` / json_valid=`{llm.get('json_valid')}`",
        f"- **解析约束**：口径 `{c.get('profile_id')}`，板数 `{c.get('board_qty')}`，锁定位号 `{', '.join(c.get('locked_designators') or []) or '无'}`，锁定料号 `{', '.join(c.get('locked_lcscs') or []) or '无'}`，允许优选库 `{c.get('allow_preferred')}`",
    ]
    if advice.get("user_notes"):
        lines.append(f"- **AI 复述备注**：{advice['user_notes']}")
    overrides = advice.get("hard_lock_overrides") or []
    if overrides:
        lines.append(
            f"- **安全硬锁纠偏**：已拦截 **{len(overrides)}** 处模型的放行建议（"
            + ", ".join(f"`{o['designator']}`→`{o['enforced_status']}`" for o in overrides)
            + "）"
        )
    for warn in advice.get("sanitize_warnings") or ():
        lines.append(f"- **解析提示**：{warn}")

    roles = advice.get("role_annotations") or {}
    if roles:
        lines.extend(
            [
                "",
                "## 电路角色判读",
                "",
                "| 位号 | 判读角色 | AI 建议锁定 | 引用网络 | 理由 |",
                "|---|---|:---:|---|---|",
            ]
        )
        for des, info in sorted(roles.items()):
            nets = ", ".join(info.get("evidence_nets") or []) or "-"
            lines.append(
                f"| `{des}` | `{info.get('role')}` | {'是' if info.get('lock_recommended') else '否'} | {nets} | {info.get('reason') or '-'} |"
            )

    lines.extend(["", "---", "", render_plan_markdown(advice["plan"]).rstrip()])
    return "\n".join(lines) + "\n"
