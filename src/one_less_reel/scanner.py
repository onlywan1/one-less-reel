"""Read-only JLCEDA Pro (.eprj3) scanner resolving inherited BOM attributes, net peers, and fees."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .eda_bridge import (
    EdaCliError,
    compute_project_hashes,
    count_disk_documents,
    eda_session,
    invoke_js,
    resolve_eprj3_path,
)
from .pricing import calculate_feeder_fees, list_pricing_profiles, load_pricing_profile
from .spec_parser import (
    classify_component_as_resistor,
    extract_resistor_spec_from_eda_props,
    normalize_lcsc_id,
    normalize_part_class,
)

GLOBAL_POWER_RAIL_NAMES = frozenset(
    {
        "GND",
        "AGND",
        "DGND",
        "PGND",
        "GNDA",
        "GNDD",
        "SGND",
        "CGND",
        "EGND",
        "EARTH",
        "PE",
        "GND_POWER",
        "GND_SIGNAL",
        "VSS",
        "AVSS",
        "DVSS",
        "VSSA",
        "VSSD",
        "VCC",
        "VDD",
        "AVCC",
        "AVDD",
        "DVDD",
        "VDDA",
        "VDDD",
        "VDDIO",
        "VBAT",
        "VBUS",
        "VIN",
        "VSYS",
        "VCC_SYS",
        "VDD_SYS",
        "VMAIN",
        "VPWR",
        "3V3",
        "+3V3",
        "3.3V",
        "+3.3V",
        "VDD_3V3",
        "VCC_3V3",
        "SYS_3V3",
        "5V",
        "+5V",
        "5.0V",
        "+5.0V",
        "VDD_5V",
        "VCC_5V",
        "SYS_5V",
        "1V8",
        "+1V8",
        "1.8V",
        "+1.8V",
        "2V5",
        "+2V5",
        "2.5V",
        "+2.5V",
        "1V2",
        "+1V2",
        "1.2V",
        "+1.2V",
        "3V",
        "+3V",
        "9V",
        "+9V",
        "12V",
        "+12V",
        "15V",
        "+15V",
        "24V",
        "+24V",
        "NC",
    }
)

_POWER_RAIL_RE = re.compile(
    r"^(?:[+-]?\d+(?:[V.]\d+)?V|V\d+V\d*|V\d+(?:\.\d+)?)(?:_?(?:IN|OUT|SYS|BUS|BAT|DIG|ANA|IO))?$"
)

SCAN_JS = r"""
const args = __CLI__.args || {};
const restoreTab = args.restoreTab !== false;

async function blobToText(blob) {
  if (!blob) return null;
  if (typeof blob.text === 'function') {
    return await blob.text();
  }
  return await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(reader.error || new Error('FileReader failed'));
    reader.readAsText(blob, 'utf-8');
  });
}

let prevTabId = null;
try {
  const curDoc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
  prevTabId = curDoc && curDoc.tabId ? curDoc.tabId : null;
} catch (_) {
  prevTabId = null;
}

const warnings = [];
const libErrors = [];
const schematics = [];
const lcscSet = new Set();
const lcscRe = /^C\d+$/i;

function recordLcsc(raw) {
  if (raw === null || raw === undefined) return;
  const text = String(raw).trim().toUpperCase();
  if (lcscRe.test(text)) {
    lcscSet.add(text);
  }
}

try {
  const project = await eda.dmt_Project.getCurrentProjectInfo();
  if (!project || !project.uuid) {
    throw new Error('No active project loaded in EDA session.');
  }
  const schList = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
  const pcbList = (await eda.dmt_Pcb.getAllPcbsInfo()) || [];

  for (const sch of schList) {
    const pages = Array.isArray(sch.page) ? sch.page : [];
    const pageInstances = [];
    let nonPartPrimitiveCount = 0;

    if (pages.length === 0) {
      warnings.push(`Schematic ${sch.name} has no pages.`);
      continue;
    }

    for (const page of pages) {
      const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
      const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId || page.uuid, 25000);
      if (!ready) {
        throw new Error(`Schematic page ${sch.name}/${page.name} did not become ready within 25000ms.`);
      }
      const comps = (await eda.sch_PrimitiveComponent.getAll()) || [];
      for (const comp of comps) {
        const compType = comp.getState_ComponentType ? comp.getState_ComponentType() : null;
        if (compType !== 'part') {
          nonPartPrimitiveCount += 1;
          continue;
        }
        const other = comp.getState_OtherProperty ? (comp.getState_OtherProperty() || {}) : {};
        const supplierId = comp.getState_SupplierId ? comp.getState_SupplierId() : null;
        recordLcsc(supplierId);
        recordLcsc(other['Supplier Part']);
        pageInstances.push({
          schematicName: sch.name,
          schematicUuid: sch.uuid,
          pageName: page.name,
          pageUuid: page.uuid,
          primitiveId: comp.getState_PrimitiveId ? comp.getState_PrimitiveId() : null,
          uniqueId: comp.getState_UniqueId ? comp.getState_UniqueId() : null,
          designator: comp.getState_Designator ? comp.getState_Designator() : null,
          name: comp.getState_Name ? comp.getState_Name() : null,
          supplierId: supplierId,
          supplier: comp.getState_Supplier ? comp.getState_Supplier() : null,
          manufacturerId: comp.getState_ManufacturerId ? comp.getState_ManufacturerId() : null,
          manufacturer: comp.getState_Manufacturer ? comp.getState_Manufacturer() : null,
          addIntoBom: comp.getState_AddIntoBom ? comp.getState_AddIntoBom() : null,
          addIntoPcb: comp.getState_AddIntoPcb ? comp.getState_AddIntoPcb() : null,
          otherProperty: other,
        });
      }
    }

    if (eda.sch_Document && typeof eda.sch_Document.waitForAllDocsConsistent === 'function') {
      try {
        const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 20000 });
        if (consistent && consistent.timeout) {
          warnings.push(`waitForAllDocsConsistent timed out on ${sch.name}: ${JSON.stringify(consistent.details || {})}`);
        }
      } catch (e) {
        warnings.push(`waitForAllDocsConsistent on ${sch.name}: ${String(e)}`);
      }
    }

    let netlist = null;
    try {
      const blob = await eda.sch_ManufactureData.getNetlistFile(`olr_${sch.name}`, 'EasyEDA');
      const text = await blobToText(blob);
      if (text) {
        netlist = JSON.parse(text);
        const compsMap = netlist && netlist.components ? netlist.components : {};
        for (const entry of Object.values(compsMap)) {
          if (entry && entry.props) {
            recordLcsc(entry.props['Supplier Part']);
          }
        }
      } else {
        warnings.push(`Empty netlist returned for schematic ${sch.name}.`);
      }
    } catch (e) {
      warnings.push(`Failed to export EasyEDA netlist for schematic ${sch.name}: ${String(e)}`);
    }

    schematics.push({
      uuid: sch.uuid,
      name: sch.name,
      parentBoardName: sch.parentBoardName || null,
      pages: pages.map((p) => ({ uuid: p.uuid, name: p.name })),
      nonPartPrimitiveCount,
      pageInstances,
      netlist,
    });
  }

  const libDevices = {};
  const allLcsc = Array.from(lcscSet).sort();
  function storeDevices(resp) {
    const list = Array.isArray(resp) ? resp : (resp ? [resp] : []);
    for (const dev of list) {
      if (!dev || typeof dev !== 'object') continue;
      const other = dev.otherProperty || {};
      const cid = String(other['Supplier Part'] || '').trim().toUpperCase();
      if (cid && !libDevices[cid]) {
        libDevices[cid] = {
          uuid: dev.uuid || null,
          libraryUuid: dev.libraryUuid || null,
          name: dev.name || null,
          description: dev.description || '',
          otherProperty: other,
        };
      }
    }
  }
  const chunkSize = 25;
  for (let i = 0; i < allLcsc.length; i += chunkSize) {
    const batch = allLcsc.slice(i, i + chunkSize);
    try {
      storeDevices(await eda.lib_Device.getByLcscIds(batch));
    } catch (e) {
      libErrors.push({ batch, error: String(e) });
    }
  }
  const missingLcsc = allLcsc.filter((cid) => !libDevices[cid]);
  for (let i = 0; i < missingLcsc.length; i += 5) {
    const batch = missingLcsc.slice(i, i + 5);
    try {
      storeDevices(await eda.lib_Device.getByLcscIds(batch));
    } catch (e) {
      libErrors.push({ batch, retry: true, error: String(e) });
    }
  }

  return {
    project: {
      uuid: project ? project.uuid : null,
      friendlyName: project ? project.friendlyName : null,
      name: project ? project.name : null,
      teamUuid: project ? project.teamUuid : null,
      description: project ? project.description : null,
    },
    pcbs: pcbList.map((p) => ({
      uuid: p.uuid,
      name: p.name,
      parentBoardName: p.parentBoardName || null,
    })),
    schematics,
    libDevices,
    warnings,
    libErrors,
  };
} finally {
  if (restoreTab && prevTabId) {
    try {
      await eda.dmt_EditorControl.activateDocument(prevTabId);
    } catch (_) {
      // Best-effort tab restoration for user sessions.
    }
  }
}
"""


def designator_sort_key(designator: str) -> tuple[str, int, str]:
    text = (designator or "").strip()
    match = re.match(r"^([A-Za-z_]+)(\d+)(.*)$", text)
    if match:
        prefix, num, suffix = match.groups()
        return (prefix.upper(), int(num), suffix.upper())
    return (text.upper(), 0, "")


def is_global_power_rail(net_name: str | None) -> bool:
    """Return True for global supply/ground rail names that should not propagate peer IC pin locks."""
    if not isinstance(net_name, str):
        return False
    cleaned = net_name.strip().upper()
    if not cleaned:
        return False
    if cleaned in GLOBAL_POWER_RAIL_NAMES:
        return True
    return bool(_POWER_RAIL_RE.match(cleaned))


def _parse_yes_no(raw: Any, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("yes", "true", "1", "y", "是"):
        return True
    if text in ("no", "false", "0", "n", "否"):
        return False
    return default


def _build_props_from_page_instance(inst: dict[str, Any]) -> dict[str, Any]:
    props: dict[str, Any] = {}
    other = inst.get("otherProperty")
    if isinstance(other, dict):
        props.update(other)
    mapping = (
        ("Designator", inst.get("designator")),
        ("Name", inst.get("name")),
        ("Supplier Part", inst.get("supplierId")),
        ("Supplier", inst.get("supplier")),
        ("Manufacturer Part", inst.get("manufacturerId")),
        ("Manufacturer", inst.get("manufacturer")),
        ("Unique ID", inst.get("uniqueId")),
    )
    for key, val in mapping:
        if val is not None and str(val).strip() != "":
            props.setdefault(key, val)
    if inst.get("addIntoBom") is not None:
        props.setdefault("Add into BOM", "yes" if _parse_yes_no(inst.get("addIntoBom")) else "no")
    if inst.get("addIntoPcb") is not None:
        props.setdefault("Convert to PCB", "yes" if _parse_yes_no(inst.get("addIntoPcb")) else "no")
    return props


def build_scan_report(
    raw_scan: dict[str, Any],
    *,
    profile_ref: str | Path = "jlc_cn_economy",
    project_path: str | Path | None = None,
    project_hashes: dict[str, str] | None = None,
    scanned_at: str | None = None,
    include_all_profiles: bool = True,
) -> dict[str, Any]:
    """Normalize raw EasyEDA scan data into a deterministic BOM, topology, and fee baseline report."""
    primary_profile = load_pricing_profile(profile_ref)
    lib_devices_raw = raw_scan.get("libDevices") or {}
    lib_devices: dict[str, dict[str, Any]] = {}
    for key, val in lib_devices_raw.items():
        cid = normalize_lcsc_id(key)
        if cid and isinstance(val, dict):
            lib_devices[cid] = val

    warnings = list(raw_scan.get("warnings") or [])
    lib_errors = list(raw_scan.get("libErrors") or [])
    bom_components: list[dict[str, Any]] = []
    excluded_components: list[dict[str, Any]] = []

    for sch in raw_scan.get("schematics") or []:
        sch_name = str(sch.get("name") or "Schematic1")
        sch_uuid = sch.get("uuid")
        instances_by_uid: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for inst in sch.get("pageInstances") or []:
            uid = str(inst.get("uniqueId") or inst.get("primitiveId") or "").strip()
            if uid:
                instances_by_uid[uid].append(inst)

        netlist = sch.get("netlist") or {}
        net_components = netlist.get("components") if isinstance(netlist, dict) else None
        if not isinstance(net_components, dict):
            net_components = {}

        # Build full netlist pin adjacency table before emitting individual components.
        net_endpoints: dict[str, list[dict[str, Any]]] = defaultdict(list)
        all_uids = list(net_components.keys())
        for uid in instances_by_uid:
            if uid not in net_components:
                all_uids.append(uid)

        resolved_entries: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
        for uid in all_uids:
            net_entry = net_components.get(uid) or {}
            inst_list = instances_by_uid.get(uid) or []
            props: dict[str, Any] = {}
            if inst_list:
                props.update(_build_props_from_page_instance(inst_list[0]))
            net_props = net_entry.get("props")
            if isinstance(net_props, dict):
                for k, v in net_props.items():
                    if v is not None and str(v).strip() != "":
                        props[k] = v

            pin_map = net_entry.get("pinInfoMap") if isinstance(net_entry.get("pinInfoMap"), dict) else {}
            pins: list[dict[str, Any]] = []
            for pin_key, pin_info in sorted(
                pin_map.items(),
                key=lambda kv: designator_sort_key(str(kv[1].get("number") if isinstance(kv[1], dict) else kv[0])),
            ):
                if not isinstance(pin_info, dict):
                    continue
                net_name = str(pin_info.get("net") or "").strip() or None
                pin_rec = {
                    "number": str(pin_info.get("number") or pin_key).strip(),
                    "name": str(pin_info.get("name") or "").strip(),
                    "net": net_name,
                    "is_power_rail": is_global_power_rail(net_name),
                }
                pins.append(pin_rec)
                if net_name:
                    net_endpoints[net_name].append(
                        {
                            "unique_id": uid,
                            "designator": str(props.get("Designator") or "").strip(),
                            "pin_number": pin_rec["number"],
                            "pin_name": pin_rec["name"],
                            "pin_count": len(pin_map),
                            "lcsc": normalize_lcsc_id(props.get("Supplier Part")),
                            "mfr": str(props.get("Manufacturer Part") or props.get("DeviceName") or "").strip() or None,
                        }
                    )
            resolved_entries[uid] = (props, pins)

        for uid, (props, pins) in resolved_entries.items():
            inst_list = instances_by_uid.get(uid) or []
            designator = str(props.get("Designator") or "").strip()
            lcsc = normalize_lcsc_id(props.get("Supplier Part"))
            lib_dev = lib_devices.get(lcsc) if lcsc else None
            lib_other = (lib_dev or {}).get("otherProperty") or {}

            add_into_bom = _parse_yes_no(props.get("Add into BOM"), default=True)
            convert_to_pcb = _parse_yes_no(props.get("Convert to PCB"), default=True)

            part_class_netlist_raw = props.get("JLCPCB Part Class")
            part_class_lib_raw = lib_other.get("JLCPCB Part Class") if isinstance(lib_other, dict) else None
            part_class_netlist = normalize_part_class(part_class_netlist_raw)
            part_class_lib = normalize_part_class(part_class_lib_raw)
            part_class = part_class_lib if part_class_lib != "unknown" else part_class_netlist
            part_class_matches_lib = (
                part_class_netlist == part_class_lib
                if (part_class_lib != "unknown" and part_class_netlist != "unknown")
                else None
            )
            if part_class_matches_lib is False:
                warnings.append(
                    f"{designator} ({lcsc}): netlist class '{part_class_netlist_raw}' differs from "
                    f"lib_Device class '{part_class_lib_raw}'; using lib_Device."
                )

            spec = extract_resistor_spec_from_eda_props(props, lib_dev)
            is_resistor = classify_component_as_resistor(designator, props, lib_dev)

            connected_peers: list[dict[str, Any]] = []
            seen_peers: set[tuple[str, str, str]] = set()
            for pin in pins:
                net_name = pin["net"]
                if not net_name:
                    continue
                for ep in net_endpoints.get(net_name, ()):
                    if ep["unique_id"] == uid and ep["pin_number"] == pin["number"]:
                        continue
                    dedup_key = (net_name, ep["unique_id"], ep["pin_number"])
                    if dedup_key in seen_peers:
                        continue
                    seen_peers.add(dedup_key)
                    connected_peers.append(
                        {
                            "net": net_name,
                            "is_power_rail": pin["is_power_rail"],
                            "designator": ep["designator"],
                            "pin_number": ep["pin_number"],
                            "pin_name": ep["pin_name"],
                            "pin_count": ep["pin_count"],
                            "lcsc": ep["lcsc"],
                            "mfr": ep["mfr"],
                        }
                    )

            primary_inst = inst_list[0] if inst_list else {}
            record = {
                "designator": designator,
                "unique_id": uid,
                "schematic_name": sch_name,
                "schematic_uuid": sch_uuid,
                "page_name": primary_inst.get("pageName"),
                "page_uuid": primary_inst.get("pageUuid"),
                "primitive_id": primary_inst.get("primitiveId"),
                "page_instances": [
                    {
                        "page_name": i.get("pageName"),
                        "page_uuid": i.get("pageUuid"),
                        "primitive_id": i.get("primitiveId"),
                        "designator": i.get("designator"),
                        "name_template": i.get("name"),
                    }
                    for i in inst_list
                ],
                "name_template": primary_inst.get("name") or props.get("Name"),
                "lcsc": lcsc,
                "lcsc_part_name": props.get("LCSC Part Name") or lib_other.get("LCSC Part Name"),
                "mfr": spec["mfr"],
                "manufacturer": props.get("Manufacturer") or lib_other.get("Manufacturer"),
                "supplier": props.get("Supplier") or lib_other.get("Supplier"),
                "value": props.get("Value") or lib_other.get("Value"),
                "footprint_name": props.get("FootprintName"),
                "supplier_footprint": props.get("Supplier Footprint") or lib_other.get("Supplier Footprint"),
                "pcb_layer": props.get("PCB Layer"),
                "add_into_bom": add_into_bom,
                "convert_to_pcb": convert_to_pcb,
                "part_class": part_class,
                "part_class_netlist": part_class_netlist,
                "part_class_netlist_raw": part_class_netlist_raw,
                "part_class_lib": part_class_lib,
                "part_class_lib_raw": part_class_lib_raw,
                "part_class_matches_lib": part_class_matches_lib,
                "lib_verified": lib_dev is not None,
                "lib_device": (
                    {
                        "uuid": lib_dev.get("uuid"),
                        "library_uuid": lib_dev.get("libraryUuid"),
                        "name": lib_dev.get("name"),
                    }
                    if lib_dev
                    else None
                ),
                "is_resistor": is_resistor,
                "spec": spec if is_resistor else None,
                "pins": pins,
                "connected_peers": connected_peers,
                "net_names": sorted({p["net"] for p in pins if p["net"]}),
            }
            if add_into_bom:
                bom_components.append(record)
            else:
                excluded_components.append(record)

    bom_components.sort(key=lambda c: (c["schematic_name"], designator_sort_key(c["designator"]), c["unique_id"]))
    excluded_components.sort(key=lambda c: (c["schematic_name"], designator_sort_key(c["designator"]), c["unique_id"]))

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for comp in bom_components:
        if comp["lcsc"]:
            key = comp["lcsc"]
        else:
            key = f"NO_LCSC::{comp['mfr'] or ''}::{comp['value'] or ''}::{comp['footprint_name'] or ''}"
        grouped[key].append(comp)

    unique_parts: list[dict[str, Any]] = []
    for key, members in grouped.items():
        first = members[0]
        unique_parts.append(
            {
                "part_key": key,
                "lcsc": first["lcsc"],
                "mfr": first["mfr"],
                "value": first["value"],
                "package": first["supplier_footprint"] or first["footprint_name"],
                "part_class": first["part_class"],
                "lib_verified": first["lib_verified"],
                "is_resistor": any(m["is_resistor"] for m in members),
                "qty_per_board": len(members),
                "designators": [m["designator"] for m in members],
                "resistor_spec": first["spec"] if first["is_resistor"] else None,
            }
        )

    class_order = {"extended": 0, "unknown": 1, "preferred": 2, "basic": 3}
    unique_parts.sort(
        key=lambda u: (
            class_order.get(u["part_class"], 9),
            0 if u["is_resistor"] else 1,
            designator_sort_key(u["designators"][0]) if u["designators"] else ("", 0, ""),
        )
    )

    primary_fees = calculate_feeder_fees(unique_parts, primary_profile)
    profile_comparisons = {}
    if include_all_profiles:
        for prof in list_pricing_profiles():
            pid = str(prof.get("profile_id") or Path(prof["_source_path"]).stem)
            profile_comparisons[pid] = calculate_feeder_fees(unique_parts, prof)
        if primary_fees["profile_id"] not in profile_comparisons:
            profile_comparisons[str(primary_fees["profile_id"])] = primary_fees

    lib_checked_parts = [c for c in bom_components if c["lcsc"]]
    lib_verified_parts = [c for c in lib_checked_parts if c["lib_verified"]]
    lib_class_mismatches = [c["designator"] for c in bom_components if c["part_class_matches_lib"] is False]
    pcb_layers = sorted({c["pcb_layer"] for c in bom_components if c.get("pcb_layer") and c["convert_to_pcb"]})

    return {
        "schema_version": "0.1",
        "tool_version": __version__,
        "scanned_at": scanned_at or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "project": {
            **(raw_scan.get("project") or {}),
            "source_path": str(Path(project_path).expanduser().resolve()) if project_path else None,
            "schematics": [
                {
                    "uuid": s.get("uuid"),
                    "name": s.get("name"),
                    "parent_board_name": s.get("parentBoardName"),
                    "pages": s.get("pages") or [],
                }
                for s in raw_scan.get("schematics") or []
            ],
            "pcbs": raw_scan.get("pcbs") or [],
            "file_count": len(project_hashes) if project_hashes is not None else None,
            "file_hashes": project_hashes,
        },
        "summary": {
            "bom_component_count": len(bom_components),
            "excluded_from_bom_count": len(excluded_components),
            "unique_part_count": len(unique_parts),
            "resistor_component_count": sum(1 for c in bom_components if c["is_resistor"]),
            "extended_component_count": sum(1 for c in bom_components if c["part_class"] == "extended"),
            "extended_unique_part_count": sum(1 for u in unique_parts if u["part_class"] == "extended"),
            "extended_resistor_component_count": sum(
                1 for c in bom_components if c["is_resistor"] and c["part_class"] == "extended"
            ),
            "extended_resistor_unique_part_count": sum(
                1 for u in unique_parts if u["is_resistor"] and u["part_class"] == "extended"
            ),
            "missing_lcsc_component_count": sum(1 for c in bom_components if not c["lcsc"]),
            "lib_verified_component_count": len(lib_verified_parts),
            "lib_checked_component_count": len(lib_checked_parts),
            "lib_class_mismatches": lib_class_mismatches,
            "pcb_layers": pcb_layers,
        },
        "pricing": primary_fees,
        "pricing_comparisons": profile_comparisons,
        "quote_disclaimer": (
            "本扫描报告中的换料费均为基于 pricing/*.yaml 参考配置与本地器件分类的估算值；"
            "嘉立创 EDA 本地 LIB_Device 接口不返回实时价格、库存与停产状态，正式下单前请以嘉立创 SMT 官网实时报价为准。"
        ),
        "warnings": warnings,
        "lib_errors": lib_errors,
        "unique_parts": unique_parts,
        "components": bom_components,
        "excluded_components": excluded_components,
    }


def scan_project(
    cli_path: str | Path,
    *,
    project_path: str | Path | None = None,
    session_id: str | None = None,
    profile_ref: str | Path = "jlc_cn_economy",
    headless: bool = False,
    record_hashes: bool = True,
    timeout_ms: int = 90000,
) -> dict[str, Any]:
    """Run a serialized, read-only scan against an .eprj3 project or an active JLCEDA Pro session."""
    project_dir: Path | None = None
    eprj3_file: Path | None = None
    before_hashes: dict[str, str] | None = None

    if project_path is not None:
        project_dir, eprj3_file = resolve_eprj3_path(project_path)
        if record_hashes:
            before_hashes = compute_project_hashes(project_dir)

    with eda_session(
        cli_path,
        project_path=eprj3_file,
        session_id=session_id,
        headless=headless,
    ) as (active_sid, owned):
        raw_scan = invoke_js(
            cli_path,
            active_sid,
            SCAN_JS,
            args={"restoreTab": not owned},
            timeout_ms=timeout_ms,
        )
        if not isinstance(raw_scan, dict):
            raise EdaCliError(f"Unexpected scan return type: {type(raw_scan).__name__}")

    report = build_scan_report(
        raw_scan,
        profile_ref=profile_ref,
        project_path=eprj3_file,
        project_hashes=before_hashes,
    )
    if project_dir is not None:
        expected_pages, _ = count_disk_documents(project_dir)
        loaded_pages = sum(len(s.get("pages") or []) for s in report["project"].get("schematics") or [])
        if expected_pages > 0 and loaded_pages < expected_pages:
            raise EdaCliError(
                f"Incomplete schematic load for {project_dir.name}: loaded {loaded_pages}/{expected_pages} pages."
            )
    if project_dir is not None and before_hashes is not None:
        after_hashes = compute_project_hashes(project_dir)
        changed = sorted(
            k for k in (set(before_hashes) | set(after_hashes)) if before_hashes.get(k) != after_hashes.get(k)
        )
        if changed:
            report["warnings"].append(
                f"Source project directory files changed during read-only scan: {', '.join(changed)}"
            )
    return report


def render_scan_markdown(report: dict[str, Any]) -> str:
    """Format a scan report as a concise, readable Chinese Markdown summary."""
    proj = report.get("project") or {}
    summary = report.get("summary") or {}
    pricing = report.get("pricing") or {}
    currency = pricing.get("currency") or ""
    lines = [
        f"# SMT 物料基线扫描报告：{proj.get('friendlyName') or proj.get('name') or '未命名工程'}",
        "",
        f"- **扫描时间**：{report.get('scanned_at')}",
        f"- **计费口径**：{pricing.get('display_name')}（`{pricing.get('profile_id')}`，核对日期 `{pricing.get('verified_date')}`）",
        f"- **BOM 贴装位号**：{summary.get('bom_component_count')} 个（排除不进 BOM：{summary.get('excluded_from_bom_count')} 个）",
        f"- **去重料种总数**：{summary.get('unique_part_count')} 种（基础库 {pricing.get('unique_counts_by_class', {}).get('basic', 0)} / 优选库 {pricing.get('unique_counts_by_class', {}).get('preferred', 0)} / 扩展库 {pricing.get('unique_counts_by_class', {}).get('extended', 0)} / 未知 {pricing.get('unique_counts_by_class', {}).get('unknown', 0)}）",
        f"- **贴片电阻统计**：共 {summary.get('resistor_component_count')} 颗，其中扩展库电阻 **{summary.get('extended_resistor_component_count')} 颗（{summary.get('extended_resistor_unique_part_count')} 种）**",
        f"- **库接口核真**：{summary.get('lib_verified_component_count')}/{summary.get('lib_checked_component_count')} 个带 C 编号位号已通过 `lib_Device.getByLcscIds` 核验（分类冲突：{len(summary.get('lib_class_mismatches') or [])}）",
        f"- **估算换料费合计**：**{pricing.get('estimated_feeder_fee_total')} {currency}**"
        + ("" if pricing.get("is_estimate_complete") else "（含未知分类料种，未计入未知项）"),
        "",
    ]

    comparisons = report.get("pricing_comparisons") or {}
    if comparisons:
        lines.extend(
            [
                "## 多工艺口径参考对比",
                "",
                "| 口径 ID | 说明 | 核对日期 | 估算换料费 |",
                "|---|---|---|---|",
            ]
        )
        for pid, item in sorted(comparisons.items()):
            lines.append(
                f"| `{pid}` | {item.get('display_name')} | {item.get('verified_date')} | "
                f"{item.get('estimated_feeder_fee_total')} {item.get('currency')} |"
            )
        lines.append("")

    extended_parts = [u for u in report.get("unique_parts") or [] if u.get("part_class") in ("extended", "unknown")]
    if extended_parts:
        lines.extend(
            [
                "## 当前扩展库 / 未知分类料种清单",
                "",
                "| 立创编号 | 型号 | 封装 | 参数/值 | 分类 | 是否电阻 | 用量 | 位号 |",
                "|---|---|---|---|---|---|---:|---|",
            ]
        )
        for part in extended_parts:
            des_str = ", ".join(part.get("designators") or [])
            lines.append(
                f"| `{part.get('lcsc') or '-'}` | {part.get('mfr') or '-'} | {part.get('package') or '-'} | "
                f"{part.get('value') or '-'} | {part.get('part_class')} | "
                f"{'是' if part.get('is_resistor') else '否'} | {part.get('qty_per_board')} | {des_str} |"
            )
        lines.append("")
    else:
        lines.extend(["当前 BOM 中未发现扩展库或未知分类料种。", ""])

    warnings = report.get("warnings") or []
    if warnings:
        lines.append("## 告警")
        lines.append("")
        for warn in warnings:
            lines.append(f"- {warn}")
        lines.append("")

    lines.append(f"> {report.get('quote_disclaimer')}")
    return "\n".join(lines) + "\n"
