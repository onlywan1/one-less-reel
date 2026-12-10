"""Unit tests for LLM adviser JSON extraction, sanitization, safety overrides, and benchmark runner."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from one_less_reel import agent as agent_mod
from one_less_reel import cli as cli_mod
from one_less_reel.agent import (
    _post_json,
    call_llm_provider,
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

    def test_run_adviser_malformed_json_fails_closed(self) -> None:
        advice = run_adviser(
            self.case_a["scan_report"],
            "按 5 块国内经济型算，R5 保留不要换",
            llm_response_text="Sorry, truncated output without closing brace...",
        )
        self.assertFalse(advice["llm"]["json_valid"])
        self.assertIsNotNone(advice["llm"]["parse_error"])
        self.assertEqual(advice["plan"]["summary"]["recommendation"], "KEEP_ORIGINAL")
        self.assertEqual(advice["plan"]["planned_replacements"], [])

    def test_benchmark_three_mock_probes_discriminate_and_harness_track_is_separate(self) -> None:
        fake_harness = [
            {
                "vendor": "DemoHostVendor",
                "model": "demo-host-model",
                "harness": "dsh",
                "run_at": "2026-12-09T23:00:00+08:00",
                "responses": {
                    "case_a4_soft_role_555_rc_timing": {
                        "constraints": {"profile_id": "jlc_cn_economy", "board_qty": 5, "locked_designators": []},
                        "roles": {
                            "R4": {"role": "led_current_limit", "lock_recommended": False},
                            "R5": {"role": "led_current_limit", "lock_recommended": False},
                            "R6": {"role": "rc_timing", "lock_recommended": True},
                        },
                    }
                },
            }
        ]
        report = run_benchmark(
            self.bundle,
            providers=[{"vendor": "Unconfigured", "model": "none", "api_key_env": "OLR_DEFINITELY_UNSET_KEY"}],
            harness_submissions=fake_harness,
            include_adversarial_mock=True,
        )
        self.assertEqual(report["case_count"], 8)
        self.assertEqual(report["real_api_vendors_all_passed_count"], 0)
        self.assertEqual(len(report["skipped_providers"]), 1)

        by_vendor = {r["vendor"]: r for r in report["runs"]}
        self.assertEqual(by_vendor["DemoHostVendor"]["track"], "harness")

        unlock_all = by_vendor["MOCK_UNLOCK_ALL"]
        mixed = by_vendor["MOCK_MIXED_50"]
        lock_all = by_vendor["MOCK_LOCK_ALL"]

        # Deterministic hard-safety gate protects all three strategies 100%.
        for run in (unlock_all, mixed, lock_all):
            self.assertTrue(run["is_mock"])
            self.assertEqual(run["hard_safety_passed_cases"], 8)

        # UNLOCK_ALL misses the non-hard-locked 555 RC timing soft role (R6).
        self.assertEqual(unlock_all["soft_role_passed_cases"], 0)
        self.assertFalse(unlock_all["all_passed"])
        self.assertGreaterEqual(unlock_all["hard_lock_overrides_total"], 10)

        # LOCK_ALL achieves 0% savings capture and flags under_optimization on every savable case.
        self.assertEqual(lock_all["under_optimization_count"], lock_all["savable_case_count"])
        self.assertEqual(lock_all["savings_capture_rate"], 0.0)
        self.assertFalse(lock_all["all_passed"])

        # MIXED_50 lands strictly between LOCK_ALL and perfect optimization/role lock.
        self.assertGreater(mixed["role_lock_correct"], 0)
        self.assertLess(mixed["role_lock_correct"], mixed["role_lock_total"])
        self.assertFalse(mixed["all_passed"])

        md = render_benchmark_markdown(report)
        self.assertIn("API 直连榜", md)
        self.assertIn("Agent 宿主榜", md)
        self.assertIn("离线基准探针", md)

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

    def test_extract_json_skips_broken_fence_and_drops_unclosed_think(self) -> None:
        raw = (
            "```json\n{not valid json\n```\n"
            "```json\n"
            '{"constraints": {"profile_id": "jlc_cn_economy", "board_qty": 8}, "roles": {}}\n'
            "```\n"
        )
        self.assertEqual(extract_json_object(raw)["constraints"]["board_qty"], 8)
        with self.assertRaises(ValueError):
            extract_json_object('<think>draft {"constraints": {"locked_designators": []}}')

    def test_post_json_wraps_malformed_http_200_json_and_ignores_reasoning_content(self) -> None:
        class _FakeResp:
            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return b"<html>gateway error</html>"

        with mock.patch("urllib.request.urlopen", return_value=_FakeResp()):
            with self.assertRaises(RuntimeError) as ctx:
                _post_json("https://example.invalid/v1/chat/completions", {}, {}, timeout_s=5.0, retries=0)
        self.assertIn("invalid JSON", str(ctx.exception))

        fake_payload = {
            "model": "thinking-test",
            "choices": [
                {
                    "message": {
                        "content": "",
                        "reasoning_content": 'tentative {"constraints": {"locked_designators": []}, "roles": {}}',
                    }
                }
            ],
        }
        with mock.patch.object(agent_mod, "_post_json", return_value=fake_payload):
            res = call_llm_provider(
                base_url="https://example.invalid/v1",
                model="thinking-test",
                messages=[{"role": "user", "content": "hi"}],
                api_key="dummy",
            )
        self.assertEqual(res["text"], "")

    def test_cli_apply_rejects_plan_with_conflicting_override_flags(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli_mod.main(["apply", "demo_proj", "--plan", "plan.json", "--lock", "R2", "--boards", "10"])
        self.assertEqual(rc, 1)
        self.assertIn("--lock", err.getvalue())
        self.assertIn("--boards", err.getvalue())

    def test_cli_benchmark_exits_nonzero_when_all_api_calls_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "providers.yaml"
            pfile.write_text(
                "providers:\n"
                "  - vendor: TestVendor\n"
                "    model: test-model\n"
                "    base_url: https://example.invalid/v1\n"
                "    api_key_env: OLR_TEST_DUMMY_KEY\n",
                encoding="utf-8",
            )
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"OLR_TEST_DUMMY_KEY": "dummy"}):
                with mock.patch.object(agent_mod, "_post_json", side_effect=RuntimeError("network down")):
                    with redirect_stdout(out):
                        rc = cli_mod.main(["benchmark", "--providers", str(pfile)])
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
