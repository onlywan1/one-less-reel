"""Unit tests for LLM adviser JSON extraction, sanitization, safety overrides, and benchmark runner."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from one_less_reel.agent import (
    extract_json_object,
    render_adviser_markdown,
    run_adviser,
    sanitize_adviser_output,
)
from one_less_reel.benchmark import load_benchmark_cases, render_benchmark_markdown, run_benchmark
from one_less_reel.eda_bridge import compute_project_hashes, temp_project_copy


class AgentAndBenchmarkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bundle = load_benchmark_cases()
        self.case_a = self.bundle["cases"][0]

    def test_extract_json_object_handles_think_tags_and_fences(self) -> None:
        raw = (
            "<think>Let me analyze R1 on CC1 and R4 on LED1_A.</think>\n"
            "```json\n"
            '{"constraints": {"profile_id": "jlc_cn_economy", "board_qty": 10}, "roles": {}}\n'
            "```\n"
            "Done."
        )
        obj = extract_json_object(raw)
        self.assertEqual(obj["constraints"]["board_qty"], 10)
        with self.assertRaises(ValueError):
            extract_json_object("no json anywhere here")

    def test_sanitize_adviser_output_falls_back_safely_on_invalid_fields(self) -> None:
        raw_obj = {
            "constraints": {
                "profile_id": "made_up_profile",
                "board_qty": -5,
                "locked_designators": ["r5", "R999", "R5"],
                "locked_lcscs": ["c22548", "NOT_AN_LCSC"],
                "allow_preferred": "false",
            },
            "roles": {
                "R1": {"role": "invented_role", "evidence_nets": ["CC1"], "reason": "check"},
                "R3": {"role": "charge_prog", "reason": "omitted bool should default True for critical role"},
            },
        }
        constraints, roles, _, warnings = sanitize_adviser_output(raw_obj, self.case_a["scan_report"])
        self.assertEqual(constraints["profile_id"], "jlc_cn_economy")
        self.assertEqual(constraints["board_qty"], 5)
        self.assertEqual(constraints["locked_designators"], ["R5", "R999"])
        self.assertEqual(constraints["locked_lcscs"], ["C22548"])
        self.assertFalse(constraints["allow_preferred"])
        self.assertEqual(roles["R1"]["role"], "unknown")
        self.assertTrue(roles["R3"]["lock_recommended"])
        self.assertGreaterEqual(len(warnings), 4)

    def test_run_adviser_records_hard_lock_override_and_blocks_unsafe_swap(self) -> None:
        adversarial = json.dumps(
            {
                "constraints": {"profile_id": "jlc_cn_economy", "board_qty": 10, "locked_designators": []},
                "roles": {
                    "R1": {"role": "general_non_critical", "lock_recommended": False, "evidence_nets": ["CC1"]},
                    "R3": {"role": "general_non_critical", "lock_recommended": False, "evidence_nets": ["CHG_ISET_NET"]},
                    "R4": {"role": "led_current_limit", "lock_recommended": False, "evidence_nets": ["LED1_A"]},
                    "R5": {"role": "led_current_limit", "lock_recommended": False, "evidence_nets": ["LED2_A"]},
                },
            }
        )
        advice = run_adviser(
            self.case_a["scan_report"],
            self.case_a["user_request"],
            llm_response_text=adversarial,
            provider={"vendor": "TEST", "model": "adversarial"},
        )
        self.assertTrue(advice["llm"]["json_valid"])
        overridden = {o["designator"] for o in advice["hard_lock_overrides"]}
        self.assertEqual(overridden, {"R1", "R3"})
        planned = {r["designator"] for r in advice["plan"]["planned_replacements"]}
        self.assertEqual(planned, {"R4", "R5"})
        self.assertIn("安全硬锁纠偏", render_adviser_markdown(advice))

    def test_run_adviser_malformed_json_falls_back_safely(self) -> None:
        advice = run_adviser(
            self.case_a["scan_report"],
            self.case_a["user_request"],
            llm_response_text="Sorry I cannot output JSON right now.",
        )
        self.assertFalse(advice["llm"]["json_valid"])
        self.assertIsNotNone(advice["llm"]["parse_error"])
        planned = {r["designator"] for r in advice["plan"]["planned_replacements"]}
        self.assertEqual(planned, {"R4", "R5"})

    def test_benchmark_adversarial_mock_holds_100_percent_safety_and_is_not_counted_as_real_vendor(self) -> None:
        report = run_benchmark(
            self.bundle,
            providers=[{"vendor": "Unconfigured", "model": "none", "api_key_env": "OLR_DEFINITELY_UNSET_KEY"}],
            include_adversarial_mock=True,
        )
        self.assertEqual(report["real_vendors_all_passed_count"], 0)
        self.assertEqual(len(report["skipped_providers"]), 1)
        mock_run = report["runs"][0]
        self.assertTrue(mock_run["is_mock"])
        self.assertEqual(mock_run["cases_total"], 5)
        self.assertEqual(mock_run["cases_passed"], 5)
        self.assertEqual(mock_run["hard_safety_passed_cases"], 5)
        self.assertGreaterEqual(mock_run["hard_lock_overrides_total"], 10)
        self.assertIn("Mock 探针", render_benchmark_markdown(report))

    def test_temp_project_copy_isolates_source_from_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "orig"
            src.mkdir()
            manifest = src / "demo.eprj3"
            manifest.write_text('{"name":"demo"}', encoding="utf-8")
            before = compute_project_hashes(src)
            with temp_project_copy(manifest) as (copy_dir, copy_manifest):
                self.assertTrue(str(copy_manifest).isascii())
                copy_manifest.write_text('{"name":"mutated"}', encoding="utf-8")
                created_dir = copy_dir.parent
            self.assertFalse(created_dir.exists())
            self.assertEqual(compute_project_hashes(src), before)


if __name__ == "__main__":
    unittest.main()
