"""Exercise novel guidance, bounded Responses requests and review editions with fixtures."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.translation_quality import PROPOSAL_PREFIX, build_prompt_payload, model_pricing

SOURCE = "黎月说：‘白鹿王室没有下令。’\n\n夜纹印在她的手中冷了下来。"
REFERENCE = "Liyue said the White Hart family had ordered it. The seal burned."
GLOSSARY = "黎月 = Li Yue\n白鹿王室 = House of the White Deer\n夜纹印 = Nightmark Seal\n赤湾 = Red Bay"
STYLE = "Keep Li Yue's dialogue spare. The Nightmark Seal is an artifact, not a person."
OLD = "Existing authorized translation."
NEW = "“House of the White Deer gave no order,” Li Yue said.\n\nThe Nightmark Seal grew cold in her hand."


def check_store(db: Database) -> dict:
    db.save_novel_metadata("quality-fixture", {"title": "Synthetic quality fixture", "metadata": {"glossary": "黎月 = Li Yue"}})
    db.save_novel_metadata("quality-other", {"title": "Other synthetic novel"})
    db.upsert_chapter("quality-fixture", 1, "Chapter 1", SOURCE, REFERENCE, OLD, "gpt-4o-mini")
    db.upsert_chapter("quality-fixture", 3, "Chapter 3", SOURCE, None, None, None)
    assert db.translation_guidance("quality-fixture")["glossary"] == "黎月 = Li Yue"
    profile = db.save_translation_guidance("quality-fixture", GLOSSARY, STYLE)
    assert db.translation_guidance("quality-fixture") == profile
    assert db.translation_guidance("quality-other")["glossary"] == ""
    for model, rates in {"gpt-6.2-sol": (2, 10), "gpt-6.2-astra": (8, 40), "gpt-6-luna": (.10, .50)}.items():
        pricing = model_pricing(model)
        assert (pricing["input"], pricing["output"]) == rates

    settings = {"only_untranslated": False, "use_reference": True, "model": "gpt-6.2-sol"}
    estimate = db.estimate_translation("quality-fixture", [1, 3], settings)
    assert estimate["glossary_version"] == profile["glossary_version"]
    assert estimate["eligible_count"] == 2
    assert estimate["budget_reservation"] > estimate["estimated_cost"] > 0
    assert not any("original_text" in row or "reference_text" in row for row in estimate["items"])

    job = db.create_translation_job("quality-fixture", [1, 3], settings)
    db.save_translation_guidance("quality-fixture", "黎月 = Changed after launch", "Changed after launch")
    db.set_job_status(job["id"], "paused")
    assert db.claim_translation_item(job["id"], "worker")["status"] == "paused"
    db.set_job_status(job["id"], "queued")
    claim = db.claim_translation_item(job["id"], "worker")
    assert claim["settings"]["glossary"] == GLOSSARY and claim["settings"]["model"] == "gpt-6.2-sol"
    assert claim["chapter_number"] == 1
    db.finish_translation_item(job["id"], claim["item_id"], "worker", result={"text": NEW})
    fail = db.claim_translation_item(job["id"], "worker")
    db.finish_translation_item(job["id"], fail["item_id"], "worker", error="invalid provider output")
    db.retry_failed_items(job["id"])
    retry = db.claim_translation_item(job["id"], "worker")
    assert retry["chapter_number"] == 3
    db.finish_translation_item(job["id"], retry["item_id"], "worker", result={"text": NEW})
    assert db.translation_job(job["id"])["status"] == "completed"

    key = PROPOSAL_PREFIX + str(job["id"])
    review = db.translation_job_edition(job["id"], 1)
    assert review["text"] == NEW and review["active"]["text"] == OLD and not review["is_default"]
    assert review["metadata"]["model"] == "gpt-6.2-sol"
    assert review["metadata"]["glossary_version"] == profile["glossary_version"]
    assert review["metadata"]["guidance_version"] == profile["guidance_version"]
    assert db.chapter_text("quality-fixture", 1, "original")["text"] == SOURCE
    assert db.chapter_text("quality-fixture", 3, "english")["status"] == "english_missing"
    assert db.english_coverage_preview("quality-fixture")["existing_english"] == 1
    assert len(db.translation_job_editions(job["id"], 1)["editions"]) == 1
    assert db.translation_job_editions(job["id"], 1)["has_more"]

    db.set_default_english_edition("quality-fixture", 1, key)
    assert db.chapter_text("quality-fixture", 1, "english")["text"] == NEW
    db.set_default_english_edition("quality-fixture", 1, "ai")
    assert db.chapter_text("quality-fixture", 1, "english")["text"] == OLD
    assert db.translation_job_edition(job["id"], 1)["text"] == NEW

    first_estimate = db.estimate_translation("quality-fixture", [1], settings)
    cap = first_estimate["budget_reservation"]
    limited = db.create_translation_job("quality-fixture", [1], {
        **settings, "max_total_budget": cap, "max_per_chapter_budget": cap, "stop_on_budget": False,
    })
    claim = db.claim_translation_item(limited["id"], "worker")
    db.finish_translation_item(limited["id"], claim["item_id"], "worker", error="rate limited")
    db.retry_failed_items(limited["id"])
    assert db.claim_translation_item(limited["id"], "other")["status"] == "paused"
    assert db.translation_job(limited["id"])["items"][0]["attempts"] == 1
    below = db.create_translation_job("quality-fixture", [1], {**settings, "max_per_chapter_budget": cap / 2})
    assert db.claim_translation_item(below["id"], "worker")["status"] == "paused"
    return {"backend": db.config.backend, "snapshot": "PASS", "preservation": "PASS", "retries_and_caps": "PASS",
            "activation_and_reversal": "PASS"}


def check_provider_and_api(db: Database) -> dict:
    from fastapi.testclient import TestClient
    from app import main

    prompt = build_prompt_payload(SOURCE, REFERENCE, {"glossary": GLOSSARY, "style_guide": STYLE})["prompt"]
    assert all(value in prompt for value in ("Li Yue", "House of the White Deer", "Nightmark Seal", STYLE))
    assert "Red Bay" not in prompt
    assert "original and approved terminology take precedence" in prompt
    with patch.object(main, "async_openai_client") as provider:
        create = provider.return_value.responses.create = AsyncMock(return_value=SimpleNamespace(
            output_text=NEW, status="completed", usage=SimpleNamespace(
                input_tokens=130, output_tokens=40, input_tokens_details=SimpleNamespace(cached_tokens=30))))
        usage = asyncio.run(main.openai_translator_async(SOURCE, None, {"model": "gpt-6.2-astra"}))
        assert usage["actual_cost"] == .002412
        sent = create.call_args.kwargs
        assert sent["model"] == "gpt-6.2-astra" and sent["reasoning"] == {"effort": "low"}
        assert sent["service_tier"] == "default" and sent["store"] is False
        assert "Reference translation:" not in sent["input"]
        create.return_value.status = "incomplete"
        try:
            asyncio.run(main.openai_translator_async(SOURCE, None, {"model": "gpt-6-luna"}))
        except ValueError:
            pass
        else:
            raise AssertionError("Incomplete response was accepted")
        calls = create.call_count
        try:
            asyncio.run(main.openai_translator_async(SOURCE, None, {"model": "unpriced-model"}))
        except ValueError:
            pass
        else:
            raise AssertionError("Unpriced request was made")
        assert create.call_count == calls
        try:
            asyncio.run(main.openai_translator_async(SOURCE, None, {"model": "gpt-6-luna", "item_budget_reservation": 0}))
        except ValueError:
            pass
        else:
            raise AssertionError("Request exceeded its chapter reservation")
        assert create.call_count == calls

    api = TestClient(main.app)
    url = "/api/translation/novels/quality-fixture/guidance"
    assert api.get(url).status_code == 401
    assert api.put(url, json={"glossary": "invalid"}).status_code == 401
    main.app.dependency_overrides[main.require_translator] = lambda: None
    try:
        with patch.object(main, "database", db), patch.object(main.translation_runner, "start") as enqueue:
            assert api.put(url, json={"glossary": GLOSSARY, "style_guide": STYLE}).status_code == 200
            assert api.get(url).json()["style_guide"] == STYLE
            assert api.put(url, json={"glossary": "x" * 32001}).status_code == 400
            model = "gpt-6-luna"
            form = {"novel_id": "quality-fixture", "selection_mode": "entire-novel", "model": model}
            assert api.post("/api/translation/estimate", json=form).json()["eligible_count"] == 2
            response = api.post("/api/translation/jobs", json=form)
            assert response.status_code == 200, response.text
            job = response.json()["job"]
            assert job["model"] == model and job["settings"]["only_untranslated"] is False
            enqueue.assert_called_once_with(job["id"])
            db.run_next_translation_item(job["id"], lambda *_: {"text": NEW})
            assert api.get(f"/api/translation/jobs/{job['id']}/editions/1").json()["active"]["text"] == OLD
            default_url = "/api/admin/content/editions/quality-fixture/1/default"
            assert api.post(default_url, json={"edition_key": PROPOSAL_PREFIX + str(job["id"])}).status_code == 401
    finally:
        main.app.dependency_overrides.pop(main.require_translator, None)
    return {"mocked_responses": "PASS", "authorized_job_review": "PASS", "unauthorized_activation": "PASS"}


if __name__ == "__main__":
    os.environ.pop("OPENAI_API_KEY", None)
    os.environ["TRANSLATION_AUTOSTART"] = "false"
    with TemporaryDirectory(prefix="iagt-quality-") as root:
        store = Database(f"sqlite:///{Path(root) / 'fixture.sqlite3'}")
        store.initialize()
        print(json.dumps({**check_store(store), **check_provider_and_api(store)}, indent=2))
