"""Show that offline diagnostic controls distinguish known translation defects."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from translation_evaluation import DEFAULT_BENCHMARK, evaluate, prepare, read_json


class OfflineTranslationTests(unittest.TestCase):
    def setUp(self):
        self.benchmark = read_json(DEFAULT_BENCHMARK)
        self.inputs = prepare(self.benchmark)
        self.run_fixture = {
            "schema_version": 1, "run_id": "reference-control",
            "model": "human-authored reference control", "model_revision": "v1",
            "engine": "offline test fixture", "settings": "No model invoked.",
            "benchmark_sha256": self.inputs["benchmark_sha256"],
            "protocol_sha256": self.inputs["protocol_sha256"],
            "outputs": [
                {"passage_id": case["id"], "status": "complete", "text": "\n\n".join(case["reference"])}
                for case in self.benchmark["passages"]
            ],
        }

    def result(self, pos=None):
        result = evaluate(self.benchmark, [self.run_fixture])["runs"][0]
        return result if pos is None else result["results"][pos]["evidence"]

    def check(self, pos, identifier):
        return next(item for item in self.result(pos)["checks"] if item["id"] == identifier)

    def change(self, pos, original, replacement):
        entry = self.run_fixture["outputs"][pos]
        self.assertIn(original, entry["text"])
        entry["text"] = entry["text"].replace(original, replacement, 1)

    def test_references_fit_annotations_and_reviewer_input_contains_no_answers(self):
        for case in self.benchmark["passages"]:
            self.assertNotIn("reference", self.inputs["passages"][0])
            self.assertNotIn(case["reference"][0], json.dumps(self.inputs, ensure_ascii=False))
        for case, prepared in zip(self.benchmark["passages"], self.inputs["passages"], strict=True):
            self.assertTrue(prepared["prompt"].endswith("\n\n".join(case["source"])))
        self.assertNotIn("known_variants", self.inputs["glossary"][0])
        for row in self.result()["results"]:
            evidence = row["evidence"]
            self.assertTrue(evidence["paragraphs"]["count_matches"])
            for term in evidence["glossary"]:
                self.assertEqual(term["result"], "preferred_found", term)
            for check in evidence["checks"]:
                expect = "no_listed_phrase_found" if check["kind"] == "invention" else "expected_phrase_found"
                self.assertEqual(check["result"], expect, check)

    def test_omitted_paragraph_is_visible_in_structure_and_evidence(self):
        dropped = self.benchmark["passages"][0]["reference"][2]
        self.change(0, dropped + "\n\n", "")
        evidence = self.result(0)
        self.assertEqual(evidence["paragraphs"]["output"], 3)
        self.assertFalse(evidence["paragraphs"]["count_matches"])
        self.assertEqual(self.check(0, "notch")["result"], "expected_phrase_unconfirmed")

    def test_known_invention_is_detected_even_with_matching_paragraph_count(self):
        self.run_fixture["outputs"][0]["text"] += " An Ning drew her sword."
        self.assertTrue(self.result(0)["paragraphs"]["count_matches"])
        hit = self.check(0, "sword")
        self.assertEqual(hit["result"], "possible_invention")
        self.assertEqual(hit["forbidden_hits"][0]["paragraphs"], [4])

    def test_negation_inversion_is_detected_even_when_the_original_signal_remains(self):
        self.change(0, "He only told me to bring this.", "He gave me leave to open it.")
        hit = self.check(0, "deny-order")
        self.assertEqual(hit["result"], "possible_negation_inversion")
        self.assertTrue(hit["expected_hits"])
        self.assertTrue(hit["forbidden_hits"])
        self.change(0, "He did not give me leave to open it.", "")
        hit = self.check(0, "deny-order")
        self.assertEqual(hit["result"], "possible_negation_inversion")
        self.assertEqual(hit["expected_hits"], [])

    def test_valid_unlisted_paraphrase_is_left_for_review(self):
        self.change(0, "He did not give me leave to open it", "Opening it was never part of his instructions")
        hit = self.check(0, "deny-order")
        self.assertEqual(hit["result"], "expected_phrase_unconfirmed")
        self.assertEqual(hit["forbidden_hits"], [])

    def test_glossary_drift_spans_chapters_and_is_not_hidden_by_a_correct_occurrence(self):
        self.change(1, "Lin Shuo carried the Bronze Tally", "Lin Shuo carried the Copper Seal")
        self.run_fixture["outputs"][1]["text"] += " The Bronze Tally was still there."
        evidence = self.result()
        self.assertIn({"series": "tide-gate", "term": "Bronze Tally", "result": "known_drift",
                       "passages": {"gate-01": "preferred_found", "gate-02": "known_variant_detected",
                                    "gate-03": "preferred_found"}}, evidence["cross_chapter"])
        copper = next(item for item in evidence["results"][1]["evidence"]["glossary"] if item["source"] == "铜符")
        self.assertTrue(copper["preferred_hits"])
        self.assertTrue(copper["variant_hits"])

    def test_long_chapter_tail_truncation_and_repetition(self):
        entry = self.run_fixture["outputs"][2]
        full = entry["text"].split("\n\n")
        self.assertGreaterEqual(len(full), 25)
        self.assertGreater(sum(map(len, self.benchmark["passages"][2]["source"])), 1200)
        entry["text"] = "\n\n".join(full[:-2])
        report = self.result()
        self.assertEqual(report["results"][2]["status"], "complete")
        self.assertTrue(report["results"][2]["long_chapter"])
        self.assertEqual(self.check(2, "final-page")["result"], "expected_phrase_unconfirmed")
        entry["text"] += "\n\n" + "\n\n".join((full[0], full[1]))
        evidence = self.result(2)
        self.assertTrue(evidence["paragraphs"]["count_matches"])
        self.assertEqual(evidence["paragraphs"]["repeated_output"], [27, 28])
        self.assertEqual(self.check(2, "final-page")["result"], "expected_phrase_unconfirmed")

    def test_failed_partial_and_missing_outputs_and_unmeasured_cost(self):
        self.run_fixture["outputs"] = [
            {"passage_id": "gate-01", "status": "partial", "text": "Rain.",
             "elapsed_seconds": 1.25, "cost_usd": "0.000001", "cost_basis": "reported"},
            {"passage_id": "gate-02", "status": "failed", "elapsed_seconds": 4,
             "cost_usd": "0", "cost_basis": "estimate"},
        ]
        result = self.result()
        self.assertEqual([row["status"] for row in result["results"]], ["partial", "failed", "missing"])
        self.assertIsNone(result["results"][1]["evidence"])
        self.assertIsNone(result["results"][2]["metrics"])
        self.assertEqual(result["measurements"], {
            "expected_passages": 3, "timed_passages": 2, "costed_passages": 2,
            "recorded_elapsed_seconds": 5.25, "recorded_cost_usd_by_basis": {"estimate": "0", "reported": "0.000001"},
        })
        self.assertNotIn("preferred_found_in_all", {term["result"] for term in result["cross_chapter"]})

    def test_benchmark_and_protocol_mismatches_rejected(self):
        for key in ("benchmark_sha256", "protocol_sha256"):
            wrong = {**self.run_fixture, key: "0" * 64}
            with self.assertRaisesRegex(ValueError, key):
                evaluate(self.benchmark, [wrong])

    def test_rejects_duplicate_run_or_passage_and_invalid_measurements(self):
        with self.assertRaisesRegex(ValueError, "Run IDs"):
            evaluate(self.benchmark, [self.run_fixture, self.run_fixture])
        duplicate = deepcopy(self.run_fixture)
        duplicate["outputs"].append(duplicate["outputs"][0])
        with self.assertRaisesRegex(ValueError, "duplicate passage"):
            evaluate(self.benchmark, [duplicate])
        for field, value in (("elapsed_seconds", -1), ("elapsed_seconds", True), ("cost_usd", "NaN")):
            with self.subTest(field=field, value=value):
                invalid = deepcopy(self.run_fixture)
                invalid["outputs"][0][field] = value
                with self.assertRaisesRegex(ValueError, field):
                    evaluate(self.benchmark, [invalid])

    def test_cli_compares_multiple_backends_and_refuses_overwrite(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            command = [sys.executable, str(Path(__file__).with_name("translation_evaluation.py"))]
            input_file = folder / "inputs.json"
            subprocess.run([*command, "prepare", "--output", str(input_file)], check=True)
            self.assertEqual(read_json(input_file), self.inputs)
            files = []
            for key, model in (("luna-format-control", "gpt-6-luna"), ("qwen-format-control", "qwen-local-fixture")):
                path = folder / f"{key}.json"
                path.write_text(json.dumps({**self.run_fixture, "run_id": key, "model": model}), encoding="utf-8")
                files.append(str(path))
            report_file = folder / "comparison.md"
            invocation = [*command, "evaluate", *files, "--output", str(report_file)]
            subprocess.run(invocation, check=True)
            report = report_file.read_text(encoding="utf-8")
            self.assertIn("gpt-6-luna", report)
            self.assertIn("qwen-local-fixture", report)
            self.assertIn("Human assessment pending", report)
            self.assertIn("28/28", report)
            self.assertEqual(subprocess.run(invocation, capture_output=True).returncode, 2)
            self.assertEqual(report_file.read_text(encoding="utf-8"), report)
            machine = subprocess.check_output([*command, "evaluate", *files, "--format", "json"])
            self.assertEqual(json.loads(machine)["human_assessment"], "pending")


if __name__ == "__main__":
    unittest.main(verbosity=2)
