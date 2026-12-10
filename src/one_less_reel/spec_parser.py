"""Strict, non-guessing specification parsers for fixed SMD chip resistors."""

from __future__ import annotations

import json
import math
import re
from typing import Any

SUPPORTED_PACKAGES = frozenset({"0402", "0603", "0805"})
_OTHER_IMPERIAL_PACKAGES = ("01005", "0201", "1206", "1210", "1812", "2010", "2512")
_ARRAY_PACKAGE_RE = re.compile(
    r"(?:array|network|排阻|\b\d+p\d+r\b|[x×]\s*[248]\b|\b[248]\s*[x×]\s*\d{4}\b|\bcn\d{2}\b)",
    re.IGNORECASE,
)

_ZERO_OHM_RE = re.compile(r"^0(?:\.0+)?(?:\s*(?:[rR]|Ω|ohms?))?$|^0[rR]0+$")
_INFIX_OHM_RE = re.compile(r"^(\d+)\s*([mMrRkKMG])\s*(\d+)$")
_SUFFIX_OHM_RE = re.compile(
    r"^(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(mΩ|mohms?|m|MΩ|Mohms?|M|[kK]Ω|[kK]ohms?|[kK]|GΩ|Gohms?|G|[rR]|Ω|ohms?)?$"
)
_OHM_MULTIPLIERS = {
    "": 1.0,
    "r": 1.0,
    "R": 1.0,
    "Ω": 1.0,
    "ohm": 1.0,
    "ohms": 1.0,
    "m": 1e-3,
    "mΩ": 1e-3,
    "mohm": 1e-3,
    "mohms": 1e-3,
    "k": 1e3,
    "K": 1e3,
    "kΩ": 1e3,
    "KΩ": 1e3,
    "kohm": 1e3,
    "Kohm": 1e3,
    "kohms": 1e3,
    "Kohms": 1e3,
    "M": 1e6,
    "MΩ": 1e6,
    "Mohm": 1e6,
    "Mohms": 1e6,
    "G": 1e9,
    "GΩ": 1e9,
    "Gohm": 1e9,
    "Gohms": 1e9,
}

_TOLERANCE_RE = re.compile(r"^(?:±|\+/-|\+/?-)?\s*(\d+(?:\.\d+)?)\s*%$")
_POWER_FRAC_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*(mW|mw|W|w)$")
_POWER_DEC_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(mW|mw|W|w)$")
_POWER_DESC_RE = re.compile(
    r"(?<![A-Za-z0-9./])(\d+(?:\.\d+)?(?:\s*/\s*\d+(?:\.\d+)?)?\s*(?:mW|mw|W|w))(?![A-Za-z0-9])"
)
_VOLTAGE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(kV|kv|mV|mv|VDC|Vdc|vdc|V|v)$")
_VOLTAGE_DESC_RE = re.compile(
    r"(?<![A-Za-z0-9./-])(\d+(?:\.\d+)?\s*(?:kV|kv|VDC|Vdc|V))(?![A-Za-z0-9])"
)


def _normalize_text(raw: str) -> str:
    text = raw.strip()
    text = text.replace("\u2126", "Ω").replace("\u03a9", "Ω")
    text = text.replace("＋", "+").replace("－", "-").replace("／", "/").replace("％", "%")
    text = text.replace("（", "(").replace("）", ")").replace("，", ",")
    text = re.sub(r"\s+", " ", text)
    return text


def normalize_package(raw: str | None) -> str | None:
    """Normalize supported imperial fixed-resistor packages to '0402' | '0603' | '0805'.

    Returns None for arrays, unsupported footprints, ambiguous specs, or metric-only '0201 (0603 Metric)'.
    """
    if not isinstance(raw, str):
        return None
    text = _normalize_text(raw)
    if not text or _ARRAY_PACKAGE_RE.search(text):
        return None

    for other in _OTHER_IMPERIAL_PACKAGES:
        if re.search(rf"(?<!\d){other}(?!\d)", text):
            return None

    hits = [pkg for pkg in sorted(SUPPORTED_PACKAGES) if re.search(rf"(?<!\d){pkg}(?!\d)", text)]
    if len(hits) == 1:
        return hits[0]
    return None


def parse_resistance_ohms(raw: str | int | float | None) -> float | None:
    """Strictly parse resistance into ohms. Returns None when missing or ambiguous."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) and val >= 0.0 else None
    if not isinstance(raw, str):
        return None

    text = _normalize_text(raw)
    if not text or any(sep in text for sep in ("~", "±", "%", "/")):
        return None

    if _ZERO_OHM_RE.match(text):
        return 0.0

    infix = _INFIX_OHM_RE.match(text)
    if infix:
        whole, unit, frac = infix.groups()
        mult = _OHM_MULTIPLIERS.get(unit)
        if mult is None:
            return None
        val = float(f"{whole}.{frac}") * mult
        return round(val, 10) if math.isfinite(val) else None

    suffix = _SUFFIX_OHM_RE.match(text)
    if suffix:
        num_str, unit = suffix.groups()
        unit_key = unit or ""
        mult = _OHM_MULTIPLIERS.get(unit_key)
        if mult is None:
            # Handle uppercase 'OHM' / 'OHMS' while preserving 'm' vs 'M' prefix distinction.
            lowered = unit_key.lower()
            if lowered in ("ohm", "ohms"):
                mult = 1.0
            elif unit_key.startswith("m") and lowered in ("mohm", "mohms"):
                mult = 1e-3
            elif unit_key.startswith("M") and lowered in ("mohm", "mohms"):
                mult = 1e6
            elif lowered in ("kohm", "kohms"):
                mult = 1e3
            elif lowered in ("gohm", "gohms"):
                mult = 1e9
            else:
                return None
        val = float(num_str) * mult
        return round(val, 10) if math.isfinite(val) and val >= 0.0 else None

    return None


def parse_tolerance_fraction(raw: str | int | float | None) -> float | None:
    """Strictly parse symmetric tolerance into a fraction (e.g. '±1%' -> 0.01).

    Bare unitless strings like '1' or numbers > 0.5 are rejected as ambiguous.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if math.isfinite(val) and 0.0 < val <= 0.5:
            return round(val, 10)
        return None
    if not isinstance(raw, str):
        return None

    text = _normalize_text(raw)
    if not text:
        return None
    match = _TOLERANCE_RE.match(text)
    if not match:
        return None
    pct = float(match.group(1))
    if not math.isfinite(pct) or pct <= 0.0 or pct > 50.0:
        return None
    return round(pct / 100.0, 10)


def _parse_single_power_mw(token: str) -> float | None:
    token = token.strip()
    frac = _POWER_FRAC_RE.match(token)
    if frac:
        num, den, unit = frac.groups()
        den_f = float(den)
        if den_f <= 0.0:
            return None
        val = float(num) / den_f
    else:
        dec = _POWER_DEC_RE.match(token)
        if not dec:
            return None
        val_str, unit = dec.groups()
        val = float(val_str)

    if not math.isfinite(val) or val <= 0.0:
        return None
    mw = val if unit.lower() == "mw" else val * 1000.0
    return round(mw, 6)


def parse_power_mw(raw: str | None) -> float | None:
    """Strictly parse rated power with an explicit unit (mW or W) into milliwatts.

    Intentionally rejects bare numbers / unitless strings (e.g. jlcsearch's `power_watts: 100`,
    which actually denotes 100 mW rather than 100 W).
    """
    if not isinstance(raw, str):
        return None
    text = _normalize_text(raw)
    if not text:
        return None

    direct = _parse_single_power_mw(text)
    if direct is not None:
        return direct

    # Handle dual notations like "100mW (1/10W)" or "0.1W, 1/10W" only when all values agree.
    cleaned = re.sub(r"[()]", ",", text)
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if len(parts) >= 2:
        values = [_parse_single_power_mw(p) for p in parts]
        if all(v is not None for v in values):
            first = values[0]
            assert first is not None
            if all(abs(v - first) / first <= 0.01 for v in values if v is not None):
                return first
    return None


def parse_voltage_v(raw: str | None) -> float | None:
    """Strictly parse a DC/working voltage token with an explicit unit into volts."""
    if not isinstance(raw, str):
        return None
    text = _normalize_text(raw)
    if not text:
        return None
    match = _VOLTAGE_RE.match(text)
    if not match:
        return None
    val_str, unit = match.groups()
    val = float(val_str)
    if not math.isfinite(val) or val <= 0.0:
        return None
    lower = unit.lower()
    if lower == "kv":
        return round(val * 1000.0, 6)
    if lower == "mv":
        return round(val * 1e-3, 6)
    return round(val, 6)


def _extract_power_from_description(description: str) -> float | None:
    matches = [_parse_single_power_mw(m.group(1)) for m in _POWER_DESC_RE.finditer(description)]
    valid = [m for m in matches if m is not None]
    if not valid:
        return None
    first = valid[0]
    if all(abs(v - first) / first <= 0.01 for v in valid):
        return first
    return None


_OVERLOAD_LABEL_RE = re.compile(r"(?:overload\s*voltage|过载电压)", re.IGNORECASE)


def _extract_voltage_from_description(description: str) -> float | None:
    filtered_segments = [
        seg for seg in re.split(r"[;；\n]+", description) if not _OVERLOAD_LABEL_RE.search(seg)
    ]
    cleaned = "; ".join(filtered_segments)
    if not cleaned:
        return None
    matches = [parse_voltage_v(m.group(1)) for m in _VOLTAGE_DESC_RE.finditer(cleaned)]
    valid = [m for m in matches if m is not None]
    if not valid:
        return None
    return min(valid)


def normalize_lcsc_id(raw: str | int | None) -> str | None:
    """Normalize an LCSC supplier part identifier to uppercase 'C<digits>'."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return f"C{raw}" if raw > 0 else None
    text = str(raw).strip().upper()
    if re.fullmatch(r"C\d+", text):
        return text
    if re.fullmatch(r"\d+", text):
        return f"C{int(text)}"
    return None


def _normalize_lcsc_id(raw: str | int | None) -> str | None:
    return normalize_lcsc_id(raw)


def normalize_part_class(raw: str | None) -> str:
    """Map JLC / JLCPCB part class labels to 'basic' | 'preferred' | 'extended' | 'unknown'.

    Checks 'preferred' / '优选' before 'extended' so labels like 'Preferred Extended Part'
    are never misclassified as fee-bearing standard extended parts.
    """
    if not isinstance(raw, str):
        return "unknown"
    text = raw.strip().lower()
    if not text:
        return "unknown"
    if "preferred" in text or "优选" in text or "promotional" in text:
        return "preferred"
    if "basic" in text or "基础" in text:
        return "basic"
    if "extended" in text or "扩展" in text:
        return "extended"
    return "unknown"


def parse_kv_description(description: str | None) -> dict[str, str]:
    """Parse semicolon-delimited Chinese/English LCSC description strings into a key/value map."""
    if not isinstance(description, str) or not description.strip():
        return {}
    result: dict[str, str] = {}
    for segment in re.split(r"[;；\n]+", description):
        segment = segment.strip()
        if not segment:
            continue
        match = re.match(r"^([^:：]{1,40})\s*[:：]\s*(.+)$", segment)
        if match:
            key, val = match.group(1).strip(), match.group(2).strip()
            if key and val and key not in result:
                result[key] = val
    return result


_RESISTOR_CATEGORY_TOKENS = (
    "resistor",
    "电阻",
    "排阻",
    "varistor",
    "压敏",
    "热敏",
    "thermistor",
    "potentiometer",
    "电位器",
)
_NON_RESISTOR_CATEGORY_TOKENS = (
    "capacitor",
    "电容",
    "inductor",
    "电感",
    "ferrite",
    "磁珠",
    "mosfet",
    "沟道",
    "transistor",
    "三极管",
    "diode",
    "二极管",
    "rectifier",
    "led",
    "发光二极",
    "relay",
    "继电器",
    "crystal",
    "oscillator",
    "晶振",
    "timer",
    "定时器",
    "connector",
    "连接器",
    "switch",
    "开关",
    "regulator",
    "稳压",
    "amplifier",
    "放大器",
    "mcu",
    "单片机",
)
_NON_RESISTOR_DESIGNATOR_RE = re.compile(r"^(?:U|IC|Q|M|C|L|FB|D|LED|J|P|CN|H|SW|K|Y|X|T|F|TP|MH|BT)\d+", re.IGNORECASE)


def classify_component_as_resistor(
    designator: str | None,
    props: dict[str, Any],
    lib_device: dict[str, Any] | None = None,
) -> bool:
    """Identify whether a placed BOM part belongs to the resistor family without matching prose specs.

    Avoids substring checks against unstructured descriptions (which cause false positives on
    capacitors mentioning '等效串联电阻(ESR)', MOSFETs mentioning '导通电阻(RDS(on))', and
    inductors/beads mentioning '直流电阻(DCR)'). Special resistors (arrays, thin-film, NTC/PTC,
    varistors, current-sense, potentiometers) still return True so `planner.py` can emit explicit
    safety-policy audit rejections instead of silently dropping them.
    """
    lib_other = (lib_device or {}).get("otherProperty") or {}
    type_blob = " ".join(str(v) for v in (props.get("Type"), lib_other.get("Type")) if v).lower()
    name_blob = " ".join(
        str(v) for v in (props.get("LCSC Part Name"), lib_other.get("LCSC Part Name")) if v
    ).lower()

    if any(tok in type_blob for tok in _NON_RESISTOR_CATEGORY_TOKENS):
        return False
    if any(tok in type_blob for tok in _RESISTOR_CATEGORY_TOKENS):
        return True

    if any(tok in name_blob for tok in _NON_RESISTOR_CATEGORY_TOKENS):
        return False
    if any(tok in name_blob for tok in _RESISTOR_CATEGORY_TOKENS):
        return True

    kv_keys = {
        k.strip().lower()
        for desc in (props.get("Description"), (lib_device or {}).get("description"))
        for k in parse_kv_description(desc).keys()
    }
    if kv_keys & {"电阻类型", "阻值", "resistance"}:
        return not bool(_NON_RESISTOR_DESIGNATOR_RE.match((designator or "").strip()))

    des = (designator or "").strip().upper()
    if re.match(r"^R(?:N|P)?\d+", des):
        return True
    return False


def extract_resistor_spec_from_eda_props(
    props: dict[str, Any],
    lib_device: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract normalized resistor specifications strictly from EasyEDA resolved props + lib_Device."""
    lib_other = (lib_device or {}).get("otherProperty") or {}
    merged: dict[str, str] = {}
    for source in (lib_other, props):
        if isinstance(source, dict):
            for k, v in source.items():
                if v is not None and str(v).strip() != "":
                    merged[str(k).strip()] = str(v).strip()

    description = merged.get("Description") or str((lib_device or {}).get("description") or "").strip()
    kv_desc = parse_kv_description(description)
    lib_kv_desc = parse_kv_description(str((lib_device or {}).get("description") or ""))
    for k, v in (*kv_desc.items(), *lib_kv_desc.items()):
        merged.setdefault(k, v)

    warnings: list[str] = []

    lcsc = normalize_lcsc_id(
        _first_attr(merged, ("Supplier Part", "LCSC Part", "LCSC", "SupplierId"))
    )
    mfr = _first_attr(merged, ("Manufacturer Part", "MPN", "DeviceName")) or (
        str((lib_device or {}).get("name") or "").strip() or None
    )

    package = (
        normalize_package(_first_attr(merged, ("Supplier Footprint", "Package", "Case/Package")))
        or normalize_package(_first_attr(merged, ("FootprintName", "Footprint")))
    )

    resistance_raw = _first_attr(merged, ("Resistance", "阻值", "Value"))
    resistance_ohms = parse_resistance_ohms(resistance_raw)
    val_res = parse_resistance_ohms(merged.get("Value"))
    lib_val_res = (
        parse_resistance_ohms(_first_attr({str(k): str(v) for k, v in lib_other.items() if v is not None}, ("Resistance", "阻值", "Value")))
        if isinstance(lib_other, dict)
        else None
    )
    ref_candidates = (
        ("desc", parse_resistance_ohms(_first_attr(kv_desc, ("阻值", "Resistance")))),
        ("lib_desc", parse_resistance_ohms(_first_attr(lib_kv_desc, ("阻值", "Resistance")))),
        ("lib_value", lib_val_res),
    )
    if val_res is not None:
        for label, ref_res in ref_candidates:
            if ref_res is not None and abs(ref_res - val_res) / max(ref_res, val_res, 1e-12) > 1e-3:
                resistance_ohms = None
                warnings.append(f"resistance_mismatch: value={val_res} {label}={ref_res}")
                break

    tolerance_fraction = parse_tolerance_fraction(
        _first_attr(merged, ("Tolerance", "精度", "公差"))
    )

    power_attr = parse_power_mw(
        _first_attr(merged, ("Power(Watts)", "Power (Watts)", "Power", "Rated Power", "功率", "额定功率"))
    )
    power_desc = _extract_power_from_description(description)
    if power_attr is not None and power_desc is not None:
        if abs(power_attr - power_desc) / max(power_attr, power_desc) > 0.02:
            power_mw = None
            warnings.append(f"power_mismatch: attr={power_attr}mW desc={power_desc}mW")
        else:
            power_mw = power_attr
    else:
        power_mw = power_attr if power_attr is not None else power_desc

    working_v = parse_voltage_v(
        _first_attr(
            merged,
            (
                "Voltage-Supply(Max)",
                "Voltage - Max",
                "Voltage(Max)",
                "Voltage Rating",
                "Max Working Voltage",
                "Working Voltage",
                "Rated Voltage",
                "工作电压",
                "最大工作电压",
                "额定电压",
                "耐压",
            ),
        )
    )
    overload_v = parse_voltage_v(
        _first_attr(merged, ("Overload Voltage (Max)", "Max Overload Voltage", "最大过载电压", "过载电压"))
    )
    desc_v = _extract_voltage_from_description(description)
    # Never promote max overload voltage (often 2x rated working voltage) into continuous voltage_v.
    if working_v is not None and overload_v is not None:
        voltage_v = min(working_v, overload_v)
    elif working_v is not None:
        voltage_v = working_v
    elif desc_v is not None:
        voltage_v = desc_v
    else:
        voltage_v = None

    part_class_raw = _first_attr(
        lib_other if isinstance(lib_other, dict) else {},
        ("JLCPCB Part Class",),
    ) or _first_attr(merged, ("JLCPCB Part Class",))

    record: dict[str, Any] = {
        "lcsc": lcsc,
        "mfr": mfr,
        "package": package,
        "resistance_ohms": resistance_ohms,
        "tolerance_fraction": tolerance_fraction,
        "power_mw": power_mw,
        "voltage_v": voltage_v,
        "overload_voltage_v": overload_v,
        "tempco": _first_attr(merged, ("Temperature Coefficient", "温度系数")),
        "resistor_type": _first_attr(merged, ("Type", "电阻类型")),
        "part_class": normalize_part_class(part_class_raw),
        "description": description,
    }
    if warnings:
        record["parse_warnings"] = warnings
    return record


def _decode_attributes(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(k).strip(): str(v).strip() for k, v in raw.items() if v is not None}
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(loaded, dict):
            return {str(k).strip(): str(v).strip() for k, v in loaded.items() if v is not None}
    return {}


def _first_attr(attrs: dict[str, str], keys: tuple[str, ...]) -> str | None:
    lowered = {k.lower(): v for k, v in attrs.items()}
    for key in keys:
        val = lowered.get(key.lower())
        if val:
            return val
    return None


def extract_resistor_spec_from_jlcsearch(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize one row returned by `https://jlcsearch.tscircuit.com/resistors/list.json`.

    Never invents missing fields and never trusts the bare numeric `row["power_watts"]`
    column without explicit units from `attributes` or `description`.
    """
    attrs = _decode_attributes(row.get("attributes"))
    description = str(row.get("description") or "").strip()
    warnings: list[str] = []

    lcsc = _normalize_lcsc_id(row.get("lcsc"))
    mfr = str(row.get("mfr") or "").strip() or None

    package = normalize_package(row.get("package")) or normalize_package(
        _first_attr(attrs, ("Package", "Supplier Device Package", "Case/Package"))
    )

    attr_res = parse_resistance_ohms(_first_attr(attrs, ("Resistance",)))
    num_res = parse_resistance_ohms(row.get("resistance"))
    if attr_res is not None and num_res is not None:
        denom = max(attr_res, num_res, 1e-12)
        if abs(attr_res - num_res) / denom > 1e-3:
            resistance_ohms = None
            warnings.append(f"resistance_mismatch: attr={attr_res} row={num_res}")
        else:
            resistance_ohms = attr_res
    else:
        resistance_ohms = attr_res if attr_res is not None else num_res

    attr_tol = parse_tolerance_fraction(_first_attr(attrs, ("Tolerance",)))
    num_tol = parse_tolerance_fraction(row.get("tolerance_fraction"))
    if attr_tol is not None and num_tol is not None:
        if abs(attr_tol - num_tol) > 1e-5:
            tolerance_fraction = None
            warnings.append(f"tolerance_mismatch: attr={attr_tol} row={num_tol}")
        else:
            tolerance_fraction = attr_tol
    else:
        tolerance_fraction = attr_tol if attr_tol is not None else num_tol

    power_attr = parse_power_mw(_first_attr(attrs, ("Power(Watts)", "Power (Watts)", "Power", "Rated Power")))
    power_desc = _extract_power_from_description(description)
    if power_attr is not None and power_desc is not None:
        if abs(power_attr - power_desc) / max(power_attr, power_desc) > 0.02:
            power_mw = None
            warnings.append(f"power_mismatch: attr={power_attr}mW desc={power_desc}mW")
        else:
            power_mw = power_attr
    else:
        power_mw = power_attr if power_attr is not None else power_desc

    working_v = parse_voltage_v(
        _first_attr(
            attrs,
            (
                "Voltage-Supply(Max)",
                "Voltage - Max",
                "Voltage(Max)",
                "Max Working Voltage",
                "Working Voltage",
                "Rated Voltage",
            ),
        )
    )
    overload_v = parse_voltage_v(_first_attr(attrs, ("Overload Voltage (Max)", "Max Overload Voltage")))
    desc_v = _extract_voltage_from_description(description)

    # Never promote max overload voltage (often 2x rated working voltage) into continuous voltage_v.
    if working_v is not None and overload_v is not None:
        voltage_v = min(working_v, overload_v)
    elif working_v is not None:
        voltage_v = working_v
    elif desc_v is not None:
        voltage_v = desc_v
    else:
        voltage_v = None

    is_basic = bool(row.get("is_basic"))
    is_preferred = bool(row.get("is_preferred"))
    if is_basic:
        part_class = "basic"
    elif is_preferred:
        part_class = "preferred"
    else:
        part_class = "extended"

    raw_stock = row.get("stock")
    stock = raw_stock if isinstance(raw_stock, int) and not isinstance(raw_stock, bool) else None

    raw_price = row.get("price1")
    price_usd = (
        float(raw_price)
        if isinstance(raw_price, (int, float))
        and not isinstance(raw_price, bool)
        and math.isfinite(float(raw_price))
        else None
    )

    record: dict[str, Any] = {
        "lcsc": lcsc,
        "mfr": mfr,
        "package": package,
        "resistance_ohms": resistance_ohms,
        "tolerance_fraction": tolerance_fraction,
        "power_mw": power_mw,
        "voltage_v": voltage_v,
        "overload_voltage_v": overload_v,
        "tempco": _first_attr(attrs, ("Temperature Coefficient",)),
        "resistor_type": _first_attr(attrs, ("Type",)),
        "part_class": part_class,
        "stock": stock,
        "price_usd": price_usd,
        "description": description,
    }
    if warnings:
        record["parse_warnings"] = warnings
    return record
