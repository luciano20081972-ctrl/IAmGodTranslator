"""Isolated changes to translation acceptance and spend accounting."""
import asyncio
import json
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace as Record
import unittest
from unittest.mock import AsyncMock, patch

from app import main
from app.db import Database
from app.translation_quality import STANDARD_PRICES, build_prompt_payload, output_problem

SOURCE = "神降之城。太阳之杯。"
TEXT = "In God-Descended City the Sun Cup Flower bloomed."
SETTINGS = dict(model="gpt-6-luna", only_untranslated=False, rolling_budget=True,
                speed_preset="custom", concurrency=1, retry_count=3)


class Reliability(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.url = f"sqlite:///{root}/jobs.sqlite"
        self.db = Database(self.url)
        self.db.initialize()
        self.db.save_novel_metadata("fixture", {"title": "Fixture"})
        for number in range(1, 4):
            self.db.upsert_chapter("fixture", number, "Chapter", SOURCE, None, "Prior English.", "old")
        self.hold = self.db.estimate_translation("fixture", [1], SETTINGS)["budget_reservation"]

    def launch(self, numbers, cap):
        return self.db.create_translation_job("fixture", numbers, {
            **SETTINGS, "max_total_budget": cap, "max_per_chapter_budget": self.hold,
        }, validate_launch=True)["id"]

    def test_charged_refusal(self):
        job = self.launch([1], self.hold)
        response = Record(output_text=TEXT, status="completed",
                          output=[Record(content=[Record(type="refusal")])],
                          usage=Record(input_tokens=100, output_tokens=10))
        with patch.object(main, "async_openai_client") as provider:
            create = provider.return_value.responses.create = AsyncMock(return_value=response)
            asyncio.run(main.TranslationRunner(self.db)._run_job(job, False))
            self.assertEqual(create.call_count, 1)
        result = self.db.translation_job(job)
        self.assertEqual(result["items"][0]["failure_category"], "provider_refusal")
        self.assertEqual(result["actual_cost"], .000015)
        self.assertEqual(result["completed_items"], 0)
        self.assertFalse(self.db.translation_job_editions(job)["editions"])
        self.assertEqual(self.db.chapter_text("fixture", 1, "english")["text"], "Prior English.")

    def test_invalid_results(self):
        for text in ("", "Sorry, I can’t help with that.", "I cannot translate this text.",
                     SOURCE, TEXT + " " + TEXT, "Only one line. [truncated]"):
            with self.subTest(text=text):
                self.assertTrue(output_problem(text, SOURCE))
        self.assertTrue(output_problem("One sentence.", SOURCE * 100))
        self.assertIsNone(output_problem(TEXT, SOURCE))

    def test_rolling_claim_and_restart(self):
        job = self.launch([1, 2, 3], self.hold + .000015)
        claim = self.db.claim_translation_item(job, "first")
        self.assertEqual(self.db.claim_translation_item(job, "second")["status"], "waiting_for_settlement")
        self.db.finish_translation_item(job, claim["item_id"], "first", result=dict(text=TEXT, actual_cost=.000015))
        db = Database(self.url)
        claim = db.claim_translation_item(job, "resumed")
        self.assertEqual(claim["chapter_number"], 2)
        db.mark_translation_provider_started(job, claim["item_id"], "resumed")
        db.finish_translation_item(job, claim["item_id"], "resumed", error="timeout")
        self.assertEqual(db.claim_translation_item(job, "next")["status"], "paused")
        state = db.translation_job(job)
        self.assertEqual(state["reserved_cost"], self.hold)
        self.assertEqual(state["remaining_budget"], 0)
        self.assertEqual([item["attempts"] for item in state["items"]], [1, 1, 0])

    def test_exclude_large_chapter(self):
        self.db.upsert_chapter("fixture", 2, "Long", SOURCE * 400, None, None, None)
        estimate = self.db.estimate_translation("fixture", [1, 2], dict(
            SETTINGS, max_total_budget=5, max_per_chapter_budget=self.hold))
        self.assertEqual(estimate["items"][1]["skip_reason"], "chapter_over_cap")
        self.assertEqual(estimate["eligible_count"], 1)
        self.assertEqual(self.db.translation_job(self.launch([1, 2], 5))["total_items"], 1)

    def test_models_and_glossary(self):
        terms = [{"source":"神降之城","preferred":"God-Descended City","category":"location","status":"approved"}]
        settings = dict(glossary="神 = God\n太阳之杯 = Sun Cup Flower\nKeep dialogue spare.",
                        glossary_json=json.dumps(terms), style_guide="Keep the rhythm.")
        preview = build_prompt_payload(SOURCE, None, settings)
        for model in STANDARD_PRICES:
            args, _, _ = main.translation_request(SOURCE, None, dict(settings, model=model))
            self.assertEqual(args["input"], preview["prompt"])
            self.assertEqual(args.get("reasoning"), None if model.startswith("gpt-4o") else {"effort": "low"})
            for phrase in ("Keep the rhythm.", "God-Descended City", "Sun Cup Flower", "Keep dialogue spare."):
                self.assertIn(phrase, args["input"])
            self.assertNotIn("神 = God", args["input"])
        settings["glossary"] += "\n神降之城 = Other"
        with self.assertRaisesRegex(ValueError, "conflict"):
            main.translation_request(SOURCE, None, settings)

    def test_locator_migration(self):
        with self.db.connect() as conn:
            conn.execute("ALTER TABLE reading_progress DROP COLUMN locator_json")
            self.assertTrue(self.db.prepare_reading_progress(conn)["reading_progress"])
            self.db.prepare_reading_progress(conn, apply=True)
            self.assertFalse(self.db.prepare_reading_progress(conn, apply=True)["reading_progress"])

    def test_egress_identity(self):
        module = runpy.run_path(str(Path(__file__).resolve().parents[2] / "ops/iagt-local-deploy/owner-operator.py"))
        check = module["check_translation_network"]
        core = Record(DOCKER=["docker"], run=lambda *_: '[{"Id":"pin","Driver":"bridge","Internal":false}]')
        check(core, {"iagt-egress":{"NetworkID":"pin"}})
        for networks in ({}, {"iagt-egress":{"NetworkID":"wrong"}}):
            with self.assertRaises(module["Refused"]):
                check(core, networks)
