"""Unit tests for strict resistor spec parsing and the frozen catalog snapshot."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from one_less_reel.spec_parser import (
    extract_resistor_spec_from_eda_props,
    extract_resistor_spec_from_jlcsearch,
    normalize_package,
    parse_power_mw,
    parse_resistance_ohms,
    parse_tolerance_fraction,
    parse_voltage_v,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = REPO_ROOT / "catalog" / "resistors_basic_snapshot.json"


class SpecParserTests(unittest.TestCase):
    def test_normalize_package(self) -> None:
        self.assertEqual(normalize_package("0402"), "0402")
        self.assertEqual(normalize_package("R0603"), "0603")
        self.assertEqual(normalize_package("RES-SMD_0805"), "0805")
        self.assertIsNone(normalize_package("0201 (0603 Metric)"))
        self.assertIsNone(normalize_package("1206"))
        self.assertIsNone(normalize_package("0603x4"))
        self.assertIsNone(normalize_package("RES-ARRAY-SMD_4P2R_0402"))
        self.assertIsNone(normalize_package(None))

    def test_parse_resistance_ohms(self) -> None:
        self.assertEqual(parse_resistance_ohms("5.1kΩ"), 5100.0)
        self.assertEqual(parse_resistance_ohms("5K1"), 5100.0)
        self.assertEqual(parse_resistance_ohms("4R7"), 4.7)
        self.assertEqual(parse_resistance_ohms("10M"), 10_000_000.0)
        self.assertEqual(parse_resistance_ohms("50mΩ"), 0.05)
        self.assertEqual(parse_resistance_ohms("0R"), 0.0)
        self.assertEqual(parse_resistance_ohms("0R0"), 0.0)
        self.assertEqual(parse_resistance_ohms("100"), 100.0)
        self.assertIsNone(parse_resistance_ohms("1k~10k"))
        self.assertIsNone(parse_resistance_ohms(""))
        self.assertIsNone(parse_resistance_ohms(None))

    def test_parse_tolerance_fraction(self) -> None:
        self.assertEqual(parse_tolerance_fraction("±1%"), 0.01)
        self.assertEqual(parse_tolerance_fraction("±5%"), 0.05)
        self.assertEqual(parse_tolerance_fraction("±0.5%"), 0.005)
        self.assertEqual(parse_tolerance_fraction("+/-0.1%"), 0.001)
        self.assertEqual(parse_tolerance_fraction(0.01), 0.01)
        self.assertIsNone(parse_tolerance_fraction("1"))
        self.assertIsNone(parse_tolerance_fraction("±1"))
        self.assertIsNone(parse_tolerance_fraction(1))
        self.assertIsNone(parse_tolerance_fraction("+5%/-1%"))

    def test_parse_power_mw_requires_explicit_unit(self) -> None:
        self.assertEqual(parse_power_mw("100mW"), 100.0)
        self.assertEqual(parse_power_mw("1/10W"), 100.0)
        self.assertEqual(parse_power_mw("1/8W"), 125.0)
        self.assertEqual(parse_power_mw("1/16W"), 62.5)
        self.assertEqual(parse_power_mw("0.25W"), 250.0)
        self.assertEqual(parse_power_mw("1W"), 1000.0)
        self.assertEqual(parse_power_mw("100mW (1/10W)"), 100.0)
        # Reject disagreeing dual notations and unitless values.
        self.assertIsNone(parse_power_mw("100mW (1/4W)"))
        self.assertIsNone(parse_power_mw("100"))
        self.assertIsNone(parse_power_mw(100))  # type: ignore[arg-type]

    def test_parse_voltage_v(self) -> None:
        self.assertEqual(parse_voltage_v("75V"), 75.0)
        self.assertEqual(parse_voltage_v("50VDC"), 50.0)
        self.assertEqual(parse_voltage_v("1.5kV"), 1500.0)
        self.assertIsNone(parse_voltage_v("75"))
        self.assertIsNone(parse_voltage_v(None))

    def test_extract_jlcsearch_power_watts_bug_and_voltage_pair(self) -> None:
        c23186_row = {
            "lcsc": 23186,
            "mfr": "0603WAF5101T5E",
            "description": "-55℃~+155℃ 5.1kΩ 100mW 75V Thick Film Resistor ±1% 0603 ROHS",
            "stock": None,
            "price1": 0.0019,
            "in_stock": False,
            "resistance": 5100,
            "tolerance_fraction": 0.01,
            "power_watts": 100,  # Known upstream unit bug: actually 100 mW!
            "package": "0603",
            "max_overload_voltage": 75,
            "is_basic": True,
            "is_preferred": False,
            "attributes": json.dumps(
                {
                    "Power(Watts)": "100mW",
                    "Resistance": "5.1kΩ",
                    "Tolerance": "±1%",
                    "Voltage-Supply(Max)": "75V",
                    "Overload Voltage (Max)": "75V",
                },
                ensure_ascii=False,
            ),
        }
        c269716_row = {
            "lcsc": 269716,
            "mfr": "RC0603FR-075K1L",
            "description": "5.1kΩ 1/10W 50V Thick Film Resistor ±1% 0603 ROHS",
            "stock": None,
            "price1": 0.0021,
            "resistance": 5100,
            "tolerance_fraction": 0.01,
            "power_watts": 100,
            "package": "0603",
            "is_basic": False,
            "is_preferred": False,
            "attributes": json.dumps(
                {
                    "Power(Watts)": "1/10W",
                    "Resistance": "5.1kΩ",
                    "Tolerance": "±1%",
                    "Voltage-Supply(Max)": "50V",
                },
                ensure_ascii=False,
            ),
        }
        s1 = extract_resistor_spec_from_jlcsearch(c23186_row)
        s2 = extract_resistor_spec_from_jlcsearch(c269716_row)

        self.assertEqual(s1["lcsc"], "C23186")
        self.assertEqual(s1["package"], "0603")
        self.assertEqual(s1["resistance_ohms"], 5100.0)
        self.assertEqual(s1["tolerance_fraction"], 0.01)
        self.assertEqual(s1["power_mw"], 100.0)
        self.assertEqual(s1["voltage_v"], 75.0)
        self.assertEqual(s1["part_class"], "basic")
        self.assertIsNone(s1["stock"])

        self.assertEqual(s2["lcsc"], "C269716")
        self.assertEqual(s2["power_mw"], 100.0)
        self.assertEqual(s2["voltage_v"], 50.0)
        self.assertGreater(s1["voltage_v"], s2["voltage_v"])

    def test_extract_jlcsearch_drops_power_when_only_unitless_column_exists(self) -> None:
        ambiguous = {
            "lcsc": 999999,
            "package": "0603",
            "resistance": 1000,
            "tolerance_fraction": 0.01,
            "power_watts": 100,
            "description": "1kΩ ±1% 0603 resistor",
            "attributes": "{}",
        }
        spec = extract_resistor_spec_from_jlcsearch(ambiguous)
        self.assertIsNone(spec["power_mw"])
        self.assertIsNone(spec["voltage_v"])

    def test_overload_voltage_never_promoted_to_working_voltage(self) -> None:
        jlc_row = {
            "lcsc": 888888,
            "package": "0402",
            "resistance": 1000,
            "tolerance_fraction": 0.01,
            "description": "1kΩ ±1% 62.5mW; Overload Voltage (Max): 100V",
            "attributes": json.dumps({"Power(Watts)": "62.5mW", "Overload Voltage (Max)": "100V"}),
        }
        spec_jlc = extract_resistor_spec_from_jlcsearch(jlc_row)
        self.assertEqual(spec_jlc["overload_voltage_v"], 100.0)
        self.assertIsNone(spec_jlc["voltage_v"])

        spec_eda = extract_resistor_spec_from_eda_props(
            {
                "Supplier Part": "C888888",
                "Supplier Footprint": "0402",
                "Value": "1kΩ",
                "Tolerance": "±1%",
                "Power": "62.5mW",
                "最大过载电压": "100V",
                "Description": "阻值: 1kΩ; 最大过载电压: 100V",
            }
        )
        self.assertEqual(spec_eda["overload_voltage_v"], 100.0)
        self.assertIsNone(spec_eda["voltage_v"])


@unittest.skipUnless(SNAPSHOT_PATH.is_file(), "offline resistor snapshot not built yet")
class CatalogSnapshotTests(unittest.TestCase):
    def test_snapshot_sanity(self) -> None:
        data = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
        self.assertRegex(str(data.get("snapshot_date", "")), r"^\d{4}-\d{2}-\d{2}$")
        counts = data.get("counts_by_package", {})
        for pkg in ("0402", "0603", "0805"):
            self.assertGreater(counts.get(pkg, 0), 0, f"missing resistors for {pkg}")

        items = data.get("items", [])
        self.assertEqual(len(items), data.get("total_items"))
        by_lcsc = {item["lcsc"]: item for item in items}
        self.assertIn("C23186", by_lcsc)
        c23186 = by_lcsc["C23186"]
        self.assertEqual(c23186["package"], "0603")
        self.assertEqual(c23186["resistance_ohms"], 5100.0)
        self.assertEqual(c23186["tolerance_fraction"], 0.01)
        self.assertEqual(c23186["power_mw"], 100.0)
        self.assertEqual(c23186["voltage_v"], 75.0)
        self.assertEqual(c23186["part_class"], "basic")

        # Guard against unit-scale bugs (e.g. recording 100 mW as 100,000 mW).
        for item in items:
            power_mw = item.get("power_mw")
            if power_mw is not None:
                self.assertLessEqual(
                    power_mw,
                    5000.0,
                    f"suspicious power_mw={power_mw} on {item.get('lcsc')}",
                )


if __name__ == "__main__":
    unittest.main()
