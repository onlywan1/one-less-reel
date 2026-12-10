"""Unit tests for cross-domain snapshot verification, path overlap guards, and rollback."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from unittest import mock

from one_less_reel import applier as applier_mod
from one_less_reel.applier import (
    PromotionError,
    _is_overlapping_path,
    _promote_variant_atomically,
    compare_board_snapshots,
    manifest_path_for_variant,
    render_verify_markdown,
    rollback_variant,
)
from one_less_reel.eda_bridge import EdaCliError, compute_project_hashes


def _snapshot(
    *,
    r1_lcsc: str = "C269716",
    r1_class: str = "Extended Part",
    r1_pins: dict[str, str] | None = None,
    r1_name_tpl: str = "={Value}",
    r1_x: float = 100.0,
    line_count: int = 50,
    via_count: int = 10,
    erc: list[dict[str, Any]] | None = None,
    drc: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    pins = r1_pins or {"1": "LED_K", "2": "GND"}
    return {
        "project": {"uuid": "p1", "friendlyName": "Demo"},
        "schematics": [
            {
                "uuid": "s1",
                "name": "Schematic1",
                "nameTemplatesByUid": {"gge1": r1_name_tpl},
                "ercEntries": erc or [],
                "netlist": {
                    "version": "2.0.0",
                    "components": {
                        "gge1": {
                            "props": {
                                "Designator": "R1",
                                "Supplier Part": r1_lcsc,
                                "Manufacturer Part": "MFR_1",
                                "Value": "5.1kΩ",
                                "JLCPCB Part Class": r1_class,
                                "Add into BOM": "yes",
                            },
                            "pinInfoMap": {
                                k: {"number": k, "name": "", "net": v} for k, v in pins.items()
                            },
                        }
                    },
                },
            }
        ],
        "pcbs": [
            {
                "uuid": "b1",
                "name": "PCB1",
                "lineCount": line_count,
                "viaCount": via_count,
                "drcViolationCount": len(drc or []),
                "drcViolations": drc or [],
                "components": {
                    "R1": {
                        "designator": "R1",
                        "x": r1_x,
                        "y": 200.0,
                        "rotation": 90.0,
                        "layer": 1,
                        "footprint": "R0603",
                        "supplierId": r1_lcsc,
                        "partClass": r1_class,
                    }
                },
            }
        ],
    }


class ApplierUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.planned = [
            {
                "schematic_name": "Schematic1",
                "designator": "R1",
                "source_lcsc": "C269716",
                "target": {"lcsc": "C23186"},
            }
        ]

    def test_compare_passes_with_identical_baseline_erc_drc_and_target_swap(self) -> None:
        base_drc = [{"category": "Clearance Error", "subType": "Track", "ruleName": "r1", "layer": "Top Layer"}]
        base = _snapshot(drc=base_drc)
        var = _snapshot(r1_lcsc="C23186", r1_class="Basic Part", drc=base_drc)
        cmp_res = compare_board_snapshots(base, var, self.planned)
        self.assertTrue(cmp_res["passed"], cmp_res["failures"])
        self.assertEqual(cmp_res["bom_diff_count"], 1)
        self.assertIn("PASS", render_verify_markdown(cmp_res))

    def test_compare_allows_two_pin_resistor_pin_swap_while_reporting_pin_exact_false(self) -> None:
        base = _snapshot(r1_pins={"1": "LED_K", "2": "GND"})
        var = _snapshot(r1_lcsc="C23186", r1_class="Basic Part", r1_pins={"1": "GND", "2": "LED_K"})
        cmp_res = compare_board_snapshots(base, var, self.planned)
        self.assertTrue(cmp_res["passed"], cmp_res["failures"])
        self.assertFalse(cmp_res["schematics"][0]["netlist_pin_exact"])
        self.assertTrue(cmp_res["schematics"][0]["netlist_equivalent"])

    def test_compare_catches_placement_drift_new_erc_and_lost_name_template(self) -> None:
        base = _snapshot()
        var = _snapshot(
            r1_lcsc="C23186",
            r1_class="Basic Part",
            r1_name_tpl="5.1kΩ",
            r1_x=105.0,
            via_count=11,
            erc=[{"type": "warn", "code": "ATTRMATCHCODE", "name": "mismatch", "designator": "R1"}],
        )
        cmp_res = compare_board_snapshots(base, var, self.planned)
        self.assertFalse(cmp_res["passed"])
        joined = " | ".join(cmp_res["failures"])
        self.assertIn("new ERC", joined)
        self.assertIn("={Value}", joined)
        self.assertIn("viaCount", joined)
        self.assertIn("placement/footprint", joined)

    def test_compare_catches_unexpected_change_on_untouched_schematic_and_stale_pcb_supplier(self) -> None:
        base = _snapshot()
        base["schematics"].append(
            {
                "uuid": "s2",
                "name": "Schematic2",
                "nameTemplatesByUid": {"gge2": "={Value}"},
                "ercEntries": [],
                "netlist": {
                    "version": "2.0.0",
                    "components": {
                        "gge2": {
                            "props": {
                                "Designator": "R99",
                                "Supplier Part": "C11111",
                                "Value": "10kΩ",
                                "JLCPCB Part Class": "Basic Part",
                            },
                            "pinInfoMap": {"1": {"number": "1", "name": "", "net": "GND"}},
                        }
                    },
                },
            }
        )
        var = _snapshot(r1_lcsc="C23186", r1_class="Basic Part")
        var["pcbs"][0]["components"]["R1"]["supplierId"] = "C269716"  # Stale PCB supplierId!
        var["schematics"].append(
            {
                "uuid": "s2",
                "name": "Schematic2",
                "nameTemplatesByUid": {"gge2": "={Value}"},
                "ercEntries": [],
                "netlist": {
                    "version": "2.0.0",
                    "components": {
                        "gge2": {
                            "props": {
                                "Designator": "R99",
                                "Supplier Part": "C22222",  # Unexpected BOM change on untouched sheet!
                                "Value": "10kΩ",
                                "JLCPCB Part Class": "Basic Part",
                            },
                            "pinInfoMap": {"1": {"number": "1", "name": "", "net": "GND"}},
                        }
                    },
                },
            }
        )
        cmp_res = compare_board_snapshots(base, var, self.planned)
        self.assertFalse(cmp_res["passed"])
        joined = " | ".join(cmp_res["failures"])
        self.assertIn("Schematic2: unexpected BOM change", joined)
        self.assertIn("PCB SupplierId not updated", joined)

    def test_rollback_removes_variant_and_verifies_source_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "demo_board"
            var = root / "demo_board_lowcost"
            staging = root / ".olr_staging_demo_board_lowcost_deadbeef"
            src.mkdir()
            var.mkdir()
            staging.mkdir()
            (src / "demo.eprj3").write_text("orig", encoding="utf-8")
            (var / "demo.eprj3").write_text("mod", encoding="utf-8")
            hashes = compute_project_hashes(src)
            mpath = manifest_path_for_variant(var)
            mpath.write_text(
                json.dumps({"source_dir": str(src), "variant_dir": str(var), "original_file_hashes": hashes}),
                encoding="utf-8",
            )
            self.assertTrue(_is_overlapping_path(src, src / "sub"))
            res = rollback_variant(var)
            self.assertTrue(res["ok"])
            self.assertTrue(res["variant_removed"])
            self.assertFalse(var.exists())
            self.assertFalse(staging.exists())
            self.assertTrue(src.exists())

            with self.assertRaises(EdaCliError):
                rollback_variant(src)

    def test_pcb_component_set_change_marks_pcb_not_equivalent(self) -> None:
        base = _snapshot()
        var = _snapshot(r1_lcsc="C23186", r1_class="Basic Part")
        var["pcbs"][0]["components"]["SW2"] = dict(var["pcbs"][0]["components"]["R1"])
        base["pcbs"][0]["components"]["BOOT"] = dict(base["pcbs"][0]["components"]["R1"])
        ver = compare_board_snapshots(base, var, self.planned)
        self.assertFalse(ver["passed"])
        self.assertFalse(ver["pcbs"][0]["pcb_equivalent"])
        self.assertTrue(any("PCB component set changed" in f for f in ver["failures"]))

    def test_render_verify_markdown_lists_preserved_pcb_designators(self) -> None:
        base = _snapshot()
        var = _snapshot(r1_lcsc="C23186", r1_class="Basic Part")
        ver = compare_board_snapshots(base, var, self.planned)
        md = render_verify_markdown(
            {
                "verification": ver,
                "apply_result": {
                    "syncedPcbs": [
                        {
                            "pcbName": "PCB1",
                            "preservedUntouchedDesignators": [
                                {"uniqueId": "u9", "schematicDesignator": "SW3", "preservedPcbDesignator": "BOOT"}
                            ],
                        }
                    ]
                },
            }
        )
        self.assertIn("`BOOT` (原理图: `SW3`)", md)

    def test_promote_variant_atomically_rolls_back_on_manifest_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / ".olr_staging"
            target = root / "board_lowcost"
            manifest = manifest_path_for_variant(target)
            staging.mkdir()
            target.mkdir()
            (staging / "demo.eprj3").write_text("new", encoding="utf-8")
            (target / "demo.eprj3").write_text("old", encoding="utf-8")
            manifest.write_text('{"old": true}', encoding="utf-8")

            real_move = applier_mod._move_retry

            def flaky_move(src: Path, dst: Path, *args: Any, **kwargs: Any) -> None:
                if dst == manifest and src.suffix == ".tmp":
                    raise OSError("simulated disk error moving manifest")
                real_move(src, dst, *args, **kwargs)

            with mock.patch.object(applier_mod, "_move_retry", side_effect=flaky_move):
                with self.assertRaises(PromotionError) as ctx:
                    _promote_variant_atomically(staging, target, manifest, '{"new": true}')

            self.assertFalse(ctx.exception.output_dir_polluted)
            self.assertEqual((target / "demo.eprj3").read_text(encoding="utf-8"), "old")
            self.assertEqual(manifest.read_text(encoding="utf-8"), '{"old": true}')
            self.assertEqual((staging / "demo.eprj3").read_text(encoding="utf-8"), "new")
            self.assertEqual(list(root.glob("*.tmp")), [])

    def test_promote_variant_atomically_flags_polluted_when_rollback_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / ".olr_staging"
            target = root / "board_lowcost"
            manifest = manifest_path_for_variant(target)
            staging.mkdir()
            target.mkdir()
            (staging / "demo.eprj3").write_text("new", encoding="utf-8")
            (target / "demo.eprj3").write_text("old", encoding="utf-8")

            real_move = applier_mod._move_retry

            def failing_move(src: Path, dst: Path, *args: Any, **kwargs: Any) -> None:
                if (dst == manifest and src.suffix == ".tmp") or dst == staging:
                    raise OSError("simulated locked directory")
                real_move(src, dst, *args, **kwargs)

            with mock.patch.object(applier_mod, "_move_retry", side_effect=failing_move):
                with mock.patch.object(applier_mod, "_rmtree_retry", side_effect=OSError("still locked")):
                    with self.assertRaises(PromotionError) as ctx:
                        _promote_variant_atomically(staging, target, manifest, '{"new": true}')

            self.assertTrue(ctx.exception.output_dir_polluted)


if __name__ == "__main__":
    unittest.main()
