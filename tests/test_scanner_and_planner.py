"""Unit tests for EasyEDA scan normalization, safety non-downgrade gate, and whole-order netting."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from one_less_reel.eda_bridge import count_disk_documents
from one_less_reel.planner import (
    _apply_verified_lib_devices,
    check_replacement_non_downgrade,
    create_plan,
    load_safety_policy,
    render_plan_markdown,
)
from one_less_reel.scanner import build_scan_report, is_global_power_rail, render_scan_markdown
from one_less_reel.spec_parser import (
    classify_component_as_resistor,
    extract_resistor_spec_from_eda_props,
    normalize_part_class,
)


def _make_resistor_node(
    uid: str,
    designator: str,
    lcsc: str,
    mfr: str,
    value: str,
    net1: str,
    net2: str,
    *,
    pkg: str = "0603",
    part_class: str = "Extended Part",
    tolerance: str | None = "±1%",
    power: str | None = "100mW",
    voltage: str | None = "50V",
    res_type: str = "厚膜电阻",
    desc: str | None = None,
    add_into_bom: str = "yes",
) -> dict[str, Any]:
    props: dict[str, Any] = {
        "Designator": designator,
        "Supplier Part": lcsc,
        "Manufacturer Part": mfr,
        "Supplier Footprint": pkg,
        "FootprintName": f"R{pkg}",
        "JLCPCB Part Class": part_class,
        "Add into BOM": add_into_bom,
        "Convert to PCB": "yes",
        "PCB Layer": "TopLayer",
        "Value": value,
        "Name": "={Value}",
        "Type": res_type,
        "Unique ID": uid,
    }
    if tolerance is not None:
        props["Tolerance"] = tolerance
    if power is not None:
        props["Power(Watts)"] = power
    if voltage is not None:
        props["Voltage-Supply(Max)"] = voltage
    if desc is not None:
        props["Description"] = desc
    return {
        "props": props,
        "pinInfoMap": {
            "1": {"number": "1", "name": "", "net": net1},
            "2": {"number": "2", "name": "", "net": net2},
        },
    }


def _make_raw_scan(components: dict[str, dict[str, Any]], lib_devices: dict[str, Any] | None = None) -> dict[str, Any]:
    page_instances = [
        {
            "schematicName": "Schematic1",
            "schematicUuid": "sch-1",
            "pageName": "P1",
            "pageUuid": "page-1",
            "primitiveId": f"pid-{uid}",
            "uniqueId": uid,
            "designator": entry["props"]["Designator"],
            "name": entry["props"].get("Name", "={Value}"),
        }
        for uid, entry in components.items()
    ]
    return {
        "project": {"uuid": "proj-1", "friendlyName": "单元测试板"},
        "pcbs": [{"uuid": "pcb-1", "name": "PCB1"}],
        "schematics": [
            {
                "uuid": "sch-1",
                "name": "Schematic1",
                "pages": [{"uuid": "page-1", "name": "P1"}],
                "pageInstances": page_instances,
                "netlist": {"version": "2.0.0", "components": components},
            }
        ],
        "libDevices": lib_devices or {},
        "warnings": [],
        "libErrors": [],
    }


class ScannerAndSpecHelpersTests(unittest.TestCase):
    def test_is_global_power_rail(self) -> None:
        for rail in ("GND", "AGND", "3V3", "+3.3V", "V3V3", "V5V0", "V5V", "VBUS", "12V_IN"):
            self.assertTrue(is_global_power_rail(rail), rail)
        for sig in ("VREF", "CC1", "FB", "LED1_A", "USB_DP", "12", ""):
            self.assertFalse(is_global_power_rail(sig), sig)

    def test_classify_component_ignores_prose_resistance_mentions(self) -> None:
        non_resistors = [
            ("U1", {"LCSC Part Name": "555精密定时器", "Description": "由单个外部电阻和电容网络控制"}),
            ("C1", {"LCSC Part Name": "22uF ±10% 10V", "Description": "容值:22uF;等效串联电阻(ESR):3Ω@100kHz;"}),
            ("Q1", {"Type": "P沟道", "Description": "导通电阻(RDS(on)):52mΩ@4.5V;"}),
            ("L1", {"Type": "绕线片式电感", "Description": "电感值:2.2nH;直流电阻(DCR):90mΩ;"}),
            ("FB1", {"LCSC Part Name": "单路 0402磁珠 阻抗600Ω@100MHz", "Description": "直流电阻(DCR):520mΩ;"}),
            (None, {"LCSC Part Name": "22uF ±10% 10V", "Description": "容值:22uF;等效串联电阻(ESR):3Ω@100kHz;"}),
        ]
        for des, props in non_resistors:
            self.assertFalse(classify_component_as_resistor(des, props), f"false positive for {des}: {props}")

        real_resistors = [
            ("R1", {"Type": "厚膜电阻", "LCSC Part Name": "厚膜电阻 10kΩ ±1% 62.5mW"}),
            ("R2", {"Type": "薄膜电阻", "LCSC Part Name": "薄膜电阻 5.1kΩ ±0.1% 100mW"}),
            (None, {"Type": "-", "LCSC Part Name": "30Ω (300) ±5%", "Description": "电阻类型:-;阻值:-;"}),
        ]
        for des, props in real_resistors:
            self.assertTrue(classify_component_as_resistor(des, props), f"missed resistor {des}: {props}")

    def test_count_disk_documents_prefers_eprj3_manifest_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sch" / "S1").mkdir(parents=True)
            for name in ("P1.esch2", "P2.esch2", "sim1.esch2", "sim2.esch2"):
                (root / "sch" / "S1" / name).write_text("", encoding="utf-8")
            (root / "pcb").mkdir()
            (root / "pcb" / "PCB1.epcb2").write_text("", encoding="utf-8")
            manifest = root / "demo.eprj3"
            manifest.write_text(
                json.dumps(
                    {
                        "profile": {
                            "schematics": {"sch1": {"uuid": "sch1"}},
                            "sheets": {
                                "p1": {"uuid": "p1", "schematic_uuid": "sch1"},
                                "p2": {"uuid": "p2", "schematic_uuid": "sch1"},
                                "sim": {"uuid": "sim", "schematic_uuid": "sim_sch"},
                            },
                            "pcbs": {"pcb1": {"uuid": "pcb1"}},
                        }
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(count_disk_documents(root, manifest), (2, 1))

    def test_count_disk_documents_ignores_stale_top_level_pcb_count_zero(self) -> None:
        # Mirror official_example (3/1), refit_caseE (1/1), and kicad_conv_example (3/2) where top-level pcb_count is 0.
        shapes = [
            ("official_example", 1, 3, 2, 1, (3, 1)),
            ("refit_caseE", 1, 1, 0, 1, (1, 1)),
            ("kicad_conv_example", 2, 3, 0, 2, (3, 2)),
        ]
        for label, n_sch, n_sheet, n_extra_sim, n_pcb, expected in shapes:
            with tempfile.TemporaryDirectory() as tmp, self.subTest(sample=label):
                root = Path(tmp)
                (root / "sch" / "S1").mkdir(parents=True)
                for i in range(n_sheet + n_extra_sim):
                    (root / "sch" / "S1" / f"P{i+1}.esch2").write_text("", encoding="utf-8")
                (root / "pcb").mkdir()
                for i in range(n_pcb):
                    (root / "pcb" / f"PCB{i+1}.epcb2").write_text("", encoding="utf-8")
                schematics = {f"sch{i}": {"uuid": f"sch{i}"} for i in range(n_sch)}
                sheets = {
                    f"sh{i}": {"uuid": f"sh{i}", "schematic_uuid": f"sch{i % n_sch}"}
                    for i in range(n_sheet)
                }
                pcbs = {f"pcb{i}": {"uuid": f"pcb{i}"} for i in range(n_pcb)}
                manifest = root / f"{label}.eprj3"
                manifest.write_text(
                    json.dumps({"pcb_count": 0, "boards": [], "profile": {"schematics": schematics, "sheets": sheets, "pcbs": pcbs}}),
                    encoding="utf-8",
                )
                self.assertEqual(count_disk_documents(root, manifest), expected)

    def test_normalize_part_class_prefers_preferred_before_extended(self) -> None:
        self.assertEqual(normalize_part_class("Basic Part"), "basic")
        self.assertEqual(normalize_part_class("基础库"), "basic")
        self.assertEqual(normalize_part_class("Preferred Extended Part"), "preferred")
        self.assertEqual(normalize_part_class("优选合作器件"), "preferred")
        self.assertEqual(normalize_part_class("Extended Part"), "extended")
        self.assertEqual(normalize_part_class("扩展库"), "extended")
        self.assertEqual(normalize_part_class(""), "unknown")
        self.assertEqual(normalize_part_class(None), "unknown")

    def test_extract_resistor_spec_from_chinese_description(self) -> None:
        props = {
            "Supplier Part": "C269716",
            "Manufacturer Part": "RMC06035.1K1%N",
            "Supplier Footprint": "0603",
            "Value": "5.1kΩ",
            "JLCPCB Part Class": "Extended Part",
            "Description": "电阻类型:厚膜电阻;阻值:5.1kΩ;精度:±1%;功率:100mW;工作电压:50V;",
        }
        spec = extract_resistor_spec_from_eda_props(props)
        self.assertEqual(spec["lcsc"], "C269716")
        self.assertEqual(spec["package"], "0603")
        self.assertEqual(spec["resistance_ohms"], 5100.0)
        self.assertEqual(spec["tolerance_fraction"], 0.01)
        self.assertEqual(spec["power_mw"], 100.0)
        self.assertEqual(spec["voltage_v"], 50.0)
        self.assertEqual(spec["part_class"], "extended")

    def test_scan_uses_lib_device_class_over_stale_netlist_class(self) -> None:
        raw = _make_raw_scan(
            {
                "gge1": _make_resistor_node("gge1", "R1", "C269716", "RMC06035.1K1%N", "5.1kΩ", "LED_A", "GND", part_class="Basic Part"),
                "gge2": _make_resistor_node("gge2", "R2", "C23186", "0603WAF5101T5E", "5.1kΩ", "SIG", "GND", part_class="Basic Part", voltage="75V", add_into_bom="no"),
            },
            lib_devices={
                "C269716": {"uuid": "u1", "libraryUuid": "lib1", "name": "RMC06035.1K1%N", "otherProperty": {"JLCPCB Part Class": "Extended Part"}},
            },
        )
        scan = build_scan_report(raw)
        self.assertEqual(scan["summary"]["bom_component_count"], 1)
        self.assertEqual(scan["summary"]["excluded_from_bom_count"], 1)
        self.assertEqual(scan["components"][0]["part_class"], "extended")
        self.assertEqual(scan["summary"]["lib_class_mismatches"], ["R1"])
        self.assertEqual(scan["pricing"]["estimated_feeder_fee_total"], 20.0)
        self.assertIn("R1", render_scan_markdown(scan))


class NonDowngradeGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = load_safety_policy()
        self.base = {
            "lcsc": "C23186",
            "package": "0603",
            "resistance_ohms": 5100.0,
            "tolerance_fraction": 0.01,
            "power_mw": 100.0,
            "voltage_v": 75.0,
            "description": "Thick Film Resistor",
        }

    def test_voltage_downgrade_rejected_upgrade_allowed(self) -> None:
        lower_v = {**self.base, "lcsc": "C269716", "voltage_v": 50.0}
        ok_down, reasons_down = check_replacement_non_downgrade(self.base, lower_v, self.policy)
        self.assertFalse(ok_down)
        self.assertTrue(any(r.startswith("voltage_downgrade:") for r in reasons_down))

        ok_up, reasons_up = check_replacement_non_downgrade(lower_v, self.base, self.policy)
        self.assertTrue(ok_up, reasons_up)

    def test_resistance_tolerance_power_and_missing_spec_rejections(self) -> None:
        ok_r, r_reasons = check_replacement_non_downgrade(self.base, {**self.base, "lcsc": "C25804", "resistance_ohms": 10000.0}, self.policy)
        self.assertFalse(ok_r)
        self.assertTrue(any(r.startswith("resistance_mismatch:") for r in r_reasons))

        ok_t, t_reasons = check_replacement_non_downgrade({**self.base, "tolerance_fraction": 0.005}, self.base, self.policy)
        self.assertFalse(ok_t)
        self.assertTrue(any(r.startswith("tolerance_downgrade:") for r in t_reasons))

        ok_p, p_reasons = check_replacement_non_downgrade({**self.base, "power_mw": 125.0}, self.base, self.policy)
        self.assertFalse(ok_p)
        self.assertTrue(any(r.startswith("power_downgrade:") for r in p_reasons))

        ok_m, m_reasons = check_replacement_non_downgrade(self.base, {**self.base, "voltage_v": None}, self.policy)
        self.assertFalse(ok_m)
        self.assertTrue(any("candidate_missing_required_spec:voltage_v" == r for r in m_reasons))


class PlannerScenariosTests(unittest.TestCase):
    def test_case_a_savable_extended_resistor(self) -> None:
        raw = _make_raw_scan(
            {
                "gge1": _make_resistor_node("gge1", "R1", "C269716", "RMC06035.1K1%N", "5.1kΩ", "LED_K", "GND", voltage="50V"),
                "gge2": _make_resistor_node("gge2", "R2", "C269716", "RMC06035.1K1%N", "5.1kΩ", "BTN_PU", "3V3", voltage="50V"),
            }
        )
        scan = build_scan_report(raw, profile_ref="jlc_cn_economy")
        plan = create_plan(scan, profile_ref="jlc_cn_economy")
        self.assertEqual(plan["summary"]["recommendation"], "APPLY_VARIANT")
        self.assertEqual(plan["summary"]["planned_replacement_count"], 2)
        self.assertEqual(plan["summary"]["eliminated_extended_unique_count"], 1)
        self.assertEqual(plan["summary"]["estimated_feeder_fee_saved"], 20.0)
        self.assertEqual({r["target"]["lcsc"] for r in plan["planned_replacements"]}, {"C23186"})
        self.assertIn("C23186", render_plan_markdown(plan))

    def test_case_b_partial_lock_yields_zero_savings_and_keep_original(self) -> None:
        raw = _make_raw_scan(
            {
                "gge1": _make_resistor_node("gge1", "R1", "C269716", "RMC06035.1K1%N", "5.1kΩ", "LED1", "GND"),
                "gge2": _make_resistor_node("gge2", "R2", "C269716", "RMC06035.1K1%N", "5.1kΩ", "LED2", "GND"),
                "gge3": _make_resistor_node("gge3", "R3", "C269716", "RMC06035.1K1%N", "5.1kΩ", "LED3", "GND"),
            }
        )
        scan = build_scan_report(raw)
        plan = create_plan(scan, locked_designators={"R3"})
        self.assertEqual(plan["summary"]["recommendation"], "KEEP_ORIGINAL")
        self.assertEqual(plan["summary"]["planned_replacement_count"], 0)
        self.assertEqual(plan["summary"]["estimated_feeder_fee_saved"], 0.0)
        self.assertEqual(plan["summary"]["skipped_partial_lock_group_count"], 1)
        by_des = {d["designator"]: d["status"] for d in plan["decisions"]}
        self.assertEqual(by_des, {"R1": "SKIPPED_PARTIAL_LOCK", "R2": "SKIPPED_PARTIAL_LOCK", "R3": "LOCKED_BY_USER"})

    def test_standard_profile_skips_new_reel_but_allows_existing_reel_consolidation(self) -> None:
        raw_new = _make_raw_scan(
            {"gge1": _make_resistor_node("gge1", "R1", "C269716", "RMC06035.1K1%N", "5.1kΩ", "LED1", "GND")}
        )
        plan_std_new = create_plan(build_scan_report(raw_new), profile_ref="jlc_cn_standard")
        self.assertEqual(plan_std_new["summary"]["recommendation"], "KEEP_ORIGINAL")
        self.assertEqual(plan_std_new["summary"]["estimated_feeder_fee_saved"], 0.0)

        raw_reuse = _make_raw_scan(
            {
                "gge1": _make_resistor_node("gge1", "R1", "C269716", "RMC06035.1K1%N", "5.1kΩ", "LED1", "GND"),
                "gge2": _make_resistor_node("gge2", "R2", "C23186", "0603WAF5101T5E", "5.1kΩ", "LED2", "GND", part_class="Basic Part", voltage="75V"),
            }
        )
        plan_std_reuse = create_plan(build_scan_report(raw_reuse), profile_ref="jlc_cn_standard")
        self.assertEqual(plan_std_reuse["summary"]["recommendation"], "APPLY_VARIANT")
        self.assertEqual(plan_std_reuse["summary"]["estimated_feeder_fee_saved"], 8.0)

    def test_case_c_hard_locks_power_rail_isolation_keywords_missing_spec_and_llm_override_block(self) -> None:
        ic_node = {
            "props": {
                "Designator": "U1",
                "Supplier Part": "C99999",
                "Manufacturer Part": "DEMO_BUCK",
                "JLCPCB Part Class": "Basic Part",
                "Add into BOM": "yes",
                "Convert to PCB": "yes",
                "Unique ID": "u1",
            },
            "pinInfoMap": {
                "1": {"number": "1", "name": "FB", "net": "NET_BUCK_NODE"},
                "2": {"number": "2", "name": "SYNC", "net": "GND"},
            },
        }
        raw = _make_raw_scan(
            {
                "u1": ic_node,
                "r_cc": _make_resistor_node("r_cc", "R1", "C100001", "EXT_CC", "5.1kΩ", "CC1", "GND"),
                "r_fb": _make_resistor_node("r_fb", "R2", "C100002", "EXT_FB", "5.1kΩ", "NET_BUCK_NODE", "GND"),
                "r_ok": _make_resistor_node("r_ok", "R3", "C100003", "EXT_LED", "5.1kΩ", "LED_DRV", "GND"),
                "r_kw": _make_resistor_node("r_kw", "R4", "C100004", "EXT_CS", "5.1kΩ", "NODE_A", "NODE_B", desc="合金采样电阻 AEC-Q200"),
                "r_hv": _make_resistor_node("r_hv", "R5", "C100005", "EXT_HV", "5.1kΩ", "NODE_C", "NODE_D", voltage="200V"),
                "r_ms": _make_resistor_node("r_ms", "R6", "C100006", "EXT_MISS", "5.1kΩ", "NODE_E", "NODE_F", voltage=None),
            }
        )
        scan = build_scan_report(raw)
        # Even if an LLM erroneously claims R2 (connected to U1.FB) is safe to swap, hard-lock MUST prevail.
        plan = create_plan(
            scan,
            role_annotations={"R2": {"role": "pull_down", "lock_recommended": False}},
        )
        by_des = {d["designator"]: d for d in plan["decisions"]}
        self.assertEqual(by_des["R1"]["status"], "REJECTED_SAFETY")
        self.assertEqual(by_des["R2"]["status"], "REJECTED_SAFETY")
        self.assertTrue(any("U1.FB" in r for r in by_des["R2"]["reasons"]))
        # R3 shares GND with U1.SYNC strapped to GND, so it MUST NOT suffer a false-positive hard lock.
        self.assertEqual(by_des["R3"]["status"], "PLANNED_REPLACE")
        self.assertEqual(by_des["R4"]["status"], "REJECTED_SAFETY")
        self.assertEqual(by_des["R5"]["status"], "NO_SAFE_CANDIDATE")
        self.assertEqual(by_des["R6"]["status"], "PENDING_REVIEW")

    def test_live_verification_rejects_reclassified_extended_target(self) -> None:
        raw = _make_raw_scan(
            {"gge1": _make_resistor_node("gge1", "R1", "C269716", "RMC06035.1K1%N", "5.1kΩ", "LED_K", "GND", voltage="50V")}
        )
        plan = create_plan(build_scan_report(raw))
        warnings = _apply_verified_lib_devices(
            plan,
            {"C23186": {"uuid": "d1", "libraryUuid": "l1", "name": "0603WAF5101T5E", "otherProperty": {"JLCPCB Part Class": "Extended Part"}}},
            load_safety_policy(),
            allow_preferred=True,
        )
        self.assertEqual(len(warnings), 1)
        self.assertEqual(plan["planned_replacements"], [])

    def test_skipped_no_savings_note_references_own_lcsc_not_last_loop_item(self) -> None:
        raw = _make_raw_scan(
            {
                "r1": _make_resistor_node("r1", "R1", "C22548", "RC0603FR-071KL", "1kΩ", "LED_A", "GND", voltage="75V"),
                "u1": {
                    "props": {
                        "Designator": "U1",
                        "Supplier Part": "C999999",
                        "Manufacturer Part": "SOME_MCU",
                        "JLCPCB Part Class": "Extended Part",
                        "Add into BOM": "yes",
                        "Convert to PCB": "yes",
                        "Unique ID": "u1",
                    },
                    "pinInfoMap": {"1": {"number": "1", "name": "VDD", "net": "3V3"}},
                },
            }
        )
        plan = create_plan(build_scan_report(raw), profile_ref="jlc_cn_standard")
        grp = next(g for g in plan["lcsc_groups"] if g["source_lcsc"] == "C22548")
        self.assertEqual(grp["status"], "SKIPPED_NO_SAVINGS")
        self.assertIn("C22548", grp["note"])
        self.assertNotIn("C999999", grp["note"])

    def test_lib_device_resistance_mismatch_flags_edited_value_without_changing_part(self) -> None:
        props = {
            "Supplier Part": "C22548",
            "Manufacturer Part": "RC0603FR-071KL",
            "Supplier Footprint": "0603",
            "Value": "4.7kΩ",  # Schematic label edited without replacing the 1kΩ LCSC part!
            "Tolerance": "±1%",
            "Power(Watts)": "100mW",
            "Voltage-Supply(Max)": "75V",
            "JLCPCB Part Class": "Extended Part",
        }
        lib_dev = {
            "name": "RC0603FR-071KL",
            "description": "电阻类型:厚膜电阻;阻值:1kΩ;精度:±1%;功率:100mW;工作电压:75V;",
            "otherProperty": {"Value": "1kΩ"},
        }
        spec = extract_resistor_spec_from_eda_props(props, lib_dev)
        self.assertIsNone(spec["resistance_ohms"])
        self.assertTrue(spec.get("parse_warnings"))

    def test_inconsistent_instance_targets_within_same_lcsc_marked_pending_review(self) -> None:
        raw = _make_raw_scan(
            {
                "r1": _make_resistor_node("r1", "R1", "C555555", "EXT_R", "1kΩ", "N1", "GND", voltage="50V"),
                "r2": _make_resistor_node("r2", "R2", "C555555", "EXT_R", "10kΩ", "N2", "GND", voltage="50V"),
            }
        )
        plan = create_plan(build_scan_report(raw), profile_ref="jlc_cn_economy")
        grp = next(g for g in plan["lcsc_groups"] if g["source_lcsc"] == "C555555")
        self.assertEqual(grp["status"], "PENDING_REVIEW")
        self.assertEqual(plan["planned_replacements"], [])

    def test_live_verify_recomputes_standard_bundle_savings_and_isolates_source_lcsc(self) -> None:
        # Two extended 5.1kΩ resistors share target C23186 under jlc_cn_standard (16 -> 8 saves 8).
        # Source C100001 requires 75V while C100002 only requires 50V. If live lib_Device reports 50V for C23186,
        # C100001 fails voltage non-downgrade, leaving C100002 alone with 8 -> 8 = 0 savings (must demote!).
        raw = _make_raw_scan(
            {
                "r1": _make_resistor_node("r1", "R1", "C100001", "EXT_75V", "5.1kΩ", "N1", "GND", voltage="75V"),
                "r2": _make_resistor_node("r2", "R2", "C100002", "EXT_50V", "5.1kΩ", "N2", "GND", voltage="50V"),
            }
        )
        plan = create_plan(build_scan_report(raw), profile_ref="jlc_cn_standard")
        self.assertEqual(plan["summary"]["estimated_feeder_fee_saved"], 8.0)
        self.assertEqual(plan["summary"]["after_unique_part_count"], 1)

        _apply_verified_lib_devices(
            plan,
            {
                "C23186": {
                    "uuid": "d1",
                    "libraryUuid": "l1",
                    "name": "0603WAF5101T5E",
                    "otherProperty": {
                        "Supplier Part": "C23186",
                        "Supplier Footprint": "0603",
                        "Value": "5.1kΩ",
                        "Tolerance": "±1%",
                        "Power(Watts)": "100mW",
                        "Voltage-Supply(Max)": "50V",
                        "JLCPCB Part Class": "Basic Part",
                    },
                }
            },
            load_safety_policy(),
            allow_preferred=True,
        )
        by_grp = {g["source_lcsc"]: g["status"] for g in plan["lcsc_groups"]}
        self.assertEqual(by_grp["C100001"], "REJECTED_LIVE_VERIFY")
        self.assertEqual(by_grp["C100002"], "SKIPPED_NO_SAVINGS")
        self.assertEqual(plan["planned_replacements"], [])
        self.assertEqual(plan["summary"]["estimated_feeder_fee_saved"], 0.0)
        self.assertEqual(plan["summary"]["after_unique_part_count"], 2)
        self.assertEqual(plan["summary"]["recommendation"], "KEEP_ORIGINAL")

    def test_numeric_precision_threshold_and_missing_spec_advisory_and_standard_hint(self) -> None:
        raw = _make_raw_scan(
            {
                "r_01": _make_resistor_node("r_01", "R1", "C60001", "THICK_01", "5.1kΩ", "N1", "GND", tolerance="±0.1%", voltage="50V"),
                "r_025": _make_resistor_node("r_025", "R2", "C60002", "THICK_025", "5.1kΩ", "N2", "GND", tolerance="±0.25%", voltage="50V"),
                "r_miss": _make_resistor_node("r_miss", "R3", "C60003", "EXT_NOVOLT", "1kΩ", "N3", "GND", voltage=None),
            }
        )
        plan = create_plan(build_scan_report(raw), profile_ref="jlc_cn_economy")
        by_des = {d["designator"]: d for d in plan["decisions"]}
        self.assertEqual(by_des["R1"]["status"], "REJECTED_SAFETY")
        self.assertTrue(any(r.startswith("precision_tolerance_numeric:") for r in by_des["R1"]["reasons"]))
        self.assertEqual(by_des["R2"]["status"], "NO_SAFE_CANDIDATE")
        self.assertEqual(by_des["R3"]["status"], "PENDING_REVIEW")
        self.assertEqual(by_des["R3"]["advisory_candidate_if_verified"]["lcsc"], "C21190")
        self.assertIn("仅计换料费", plan["summary"]["savings_formula"])
        # 3 extended parts: economy = 60 CNY vs standard = 24 CNY -> alternative hint MUST surface.
        hint = plan["summary"]["alternative_profile_hint"]
        self.assertIsNotNone(hint)
        self.assertEqual(hint["profile_id"], "jlc_cn_standard")
        self.assertEqual(hint["estimated_feeder_fee_total"], 24.0)

    def test_feedback_net_hard_locked_and_staleness_warning_emitted(self) -> None:
        raw = _make_raw_scan(
            {
                "r_fb": _make_resistor_node("r_fb", "R1", "C60010", "EXT_10K", "10kΩ", "BUCK_FEEDBACK_NET", "GND"),
            }
        )
        plan = create_plan(
            build_scan_report(raw),
            profile_ref="jlc_cn_economy",
            planned_at="2027-06-01T12:00:00+08:00",
        )
        self.assertEqual(plan["decisions"][0]["status"], "REJECTED_SAFETY")
        self.assertTrue(any("超过 90 天" in w for w in plan["warnings"]))

    def test_apply_verified_lib_devices_refreshes_formula_and_profile_hint(self) -> None:
        from one_less_reel.planner import _apply_verified_lib_devices, load_safety_policy

        raw = _make_raw_scan(
            {
                "r1": _make_resistor_node("r1", "R1", "C60011", "EXT_1K", "1kΩ", "LED1_A", "GND", voltage="50V"),
                "r2": _make_resistor_node("r2", "R2", "C60012", "EXT_10K", "10kΩ", "LED2_A", "GND", voltage="50V"),
            }
        )
        plan = create_plan(build_scan_report(raw), profile_ref="jlc_cn_economy")
        self.assertEqual(plan["summary"]["estimated_feeder_fee_saved"], 40.0)
        self.assertIsNone(plan["summary"]["alternative_profile_hint"])
        # Reject every planned target during live verification -> 40 CNY economy > 16 CNY standard.
        _apply_verified_lib_devices(plan, {}, load_safety_policy(), allow_preferred=True)
        self.assertEqual(plan["summary"]["estimated_feeder_fee_saved"], 0.0)
        self.assertIn("消除 0 种扩展库唯一料号", plan["summary"]["savings_formula"])
        hint = plan["summary"]["alternative_profile_hint"]
        self.assertIsNotNone(hint)
        self.assertEqual(hint["estimated_feeder_fee_total"], 16.0)

    def test_verify_plan_targets_in_eda_opens_isolated_temp_copy(self) -> None:
        import contextlib
        import tempfile
        from unittest import mock
        from one_less_reel import planner as planner_mod

        raw = _make_raw_scan(
            {"r1": _make_resistor_node("r1", "R1", "C60011", "EXT_1K", "1kΩ", "LED1_A", "GND", voltage="50V")}
        )
        plan = create_plan(build_scan_report(raw), profile_ref="jlc_cn_economy")
        with tempfile.TemporaryDirectory() as tmp:
            orig_dir = Path(tmp) / "orig"
            orig_dir.mkdir()
            orig_manifest = orig_dir / "board.eprj3"
            orig_manifest.write_text("{}", encoding="utf-8")
            seen_paths: list[Path | None] = []

            @contextlib.contextmanager
            def fake_session(_cli: Any, *, project_path: Any = None, **_kwargs: Any) -> Any:
                seen_paths.append(Path(project_path) if project_path is not None else None)
                yield "sid-test", True

            with mock.patch.object(planner_mod, "eda_session", side_effect=fake_session):
                with mock.patch.object(planner_mod, "fetch_lib_devices", return_value={}):
                    planner_mod.verify_plan_targets_in_eda("fake-cli", plan, project_path=orig_manifest)

            self.assertEqual(len(seen_paths), 1)
            self.assertIsNotNone(seen_paths[0])
            self.assertNotEqual(seen_paths[0].resolve(), orig_manifest.resolve())

    def test_refp_pin_refn_net_and_thermistor_keyword_blocked(self) -> None:
        r3 = _make_resistor_node("r3", "R3", "C60022", "THERM_10K", "10kΩ", "TEMP_SENSE", "GND", voltage="50V")
        r3["props"]["Description"] = "贴片热敏电阻 10kΩ 50V 62.5mW ±1%"
        raw = _make_raw_scan(
            {
                "u1": {
                    "props": {"Designator": "U1", "Manufacturer Part": "ADS1256", "Add into BOM": "yes"},
                    "pinInfoMap": {"1": {"number": "1", "name": "REFP", "net": "$1N10"}},
                },
                "r1": _make_resistor_node("r1", "R1", "C60020", "EXT_1K", "1kΩ", "$1N10", "GND", voltage="50V"),
                "r2": _make_resistor_node("r2", "R2", "C60021", "EXT_2K", "2kΩ", "ADC_REFN", "GND", voltage="50V"),
                "r3": r3,
            }
        )
        plan = create_plan(build_scan_report(raw), profile_ref="jlc_cn_economy")
        by_des = {d["designator"]: d for d in plan["decisions"]}
        self.assertEqual(by_des["R1"]["status"], "REJECTED_SAFETY")
        self.assertEqual(by_des["R2"]["status"], "REJECTED_SAFETY")
        self.assertEqual(by_des["R3"]["status"], "REJECTED_SAFETY")

    def test_cross_schematic_duplicate_extended_resistor_marked_pending_review(self) -> None:
        raw = _make_raw_scan(
            {"r1a": _make_resistor_node("r1a", "R1", "C60030", "EXT_1K", "1kΩ", "LED1", "GND", voltage="50V")}
        )
        scan = build_scan_report(raw)
        clone = dict(scan["components"][0])
        clone["schematic_name"] = "Schematic2"
        clone["unique_id"] = "r1b"
        scan["components"].append(clone)
        scan["unique_parts"][0]["qty_per_board"] = 2
        scan["unique_parts"][0]["designators"] = ["R1", "R1"]
        plan = create_plan(scan, profile_ref="jlc_cn_economy")
        self.assertEqual(plan["summary"]["recommendation"], "KEEP_ORIGINAL")
        self.assertEqual([d["status"] for d in plan["decisions"]], ["PENDING_REVIEW", "PENDING_REVIEW"])
        self.assertTrue(any("跨原理图重名扩展电阻" in w for w in plan["warnings"]))


if __name__ == "__main__":
    unittest.main()
