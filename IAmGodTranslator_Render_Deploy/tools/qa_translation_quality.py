"""Exercise novel guidance, bounded Responses requests and review editions with fixtures."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import uuid4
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
    for paused_job in (limited, below):
        db.set_job_status(paused_job["id"], "cancelled")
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

    prose = "Keep the divine titles consistent, even in dialogue."
    guidance_text = f"{prose}\nRequired: Preserve the negation.\nGlobal: Never anglicize house names.\n{GLOSSARY}"
    built = build_prompt_payload(SOURCE, None, {"glossary": guidance_text, "style_guide": STYLE})
    assert built["guidance"]["mandatory"] == [prose, "Preserve the negation."]
    assert built["guidance"]["global_terms"] == ["Never anglicize house names."]
    assert "Red Bay" not in built["instructions"] and STYLE in built["instructions"]
    legacy = build_prompt_payload(SOURCE, None, {"glossary": guidance_text, "prompt_policy": 1})
    assert prose not in legacy["prompt"]
    large = "\n".join(f"Required: Rule {i}." for i in range(100))
    assert "Rule 99." in build_prompt_payload(SOURCE, None, {"glossary": large})["instructions"]

    api = TestClient(main.app)
    preview_url = "/api/translation/novels/quality-fixture/guidance-preview/1"
    assert api.post(preview_url).status_code == 401
    url = "/api/translation/novels/quality-fixture/guidance"
    assert api.get(url).status_code == 401
    assert api.put(url, json={"glossary": "invalid"}).status_code == 401
    main.app.dependency_overrides[main.require_translator] = lambda: None
    try:
        with patch.object(main, "database", db), patch.object(main.translation_runner, "start") as enqueue:
            assert api.put(url, json={"glossary": GLOSSARY, "style_guide": STYLE}).status_code == 200
            assert api.get(url).json()["style_guide"] == STYLE
            assert api.put(url, json={"glossary": "x" * 32001}).status_code == 400
            preview = api.post(preview_url, json={"glossary": guidance_text, "style_guide": STYLE,
                                                  "use_reference": False})
            assert preview.status_code == 200 and preview.headers["cache-control"] == "no-store"
            assert preview.json()["instructions"] == built["instructions"]
            assert not preview.json()["uses_reference"] and SOURCE not in preview.text
            assert api.post(preview_url.replace("/1", "/2")).status_code == 404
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


def check_structured_glossary(db: Database) -> dict:
    novel = "structured-glossary-fixture"
    db.save_novel_metadata(novel, {"title": "Structured glossary"})
    for chapter in (1, 2):
        db.upsert_chapter(novel, chapter, f"Chapter {chapter}", SOURCE, None, None, None)
    entries = json.dumps([
        {"source": "黎月", "preferred": "Approved character", "category": "name", "status": "approved", "last": 1},
        {"source": "白鹿王室", "preferred": "Draft title", "category": "royal house", "status": "draft"},
    ], ensure_ascii=False)
    defaults = {"model": "gpt-4o-mini", "speed_preset": "careful",
                "use_reference": False, "only_untranslated": True, "use_previous_original": True}
    saved = db.save_translation_guidance(novel, "", "", entries, defaults)
    assert db.translation_guidance(novel)["defaults"] == defaults
    try:
        db.save_translation_guidance(novel, "", "", '[{}]')
    except ValueError:
        assert db.translation_guidance(novel) == saved
    else:
        raise AssertionError("Malformed glossary saved")
    job_id = db.create_translation_job(novel, [1, 2], defaults, validate_launch=True)["id"]
    db.save_translation_guidance(novel, "", "", "")
    for chapter in (1, 2):
        claim = db.claim_translation_item(job_id, "glossary-worker")
        assert claim["chapter_number"] == chapter
        assert claim["settings"]["glossary_version"] == saved["glossary_version"]
        prompt = build_prompt_payload(SOURCE, None, claim["settings"])["prompt"]
        assert ("Approved character" in prompt) == (chapter == 1)
        assert "Draft title" not in prompt
        assert ("Previous chapter excerpt" in prompt) == (chapter == 2)
        assert "previous_original" not in db.translation_job(job_id)["settings"]
        db.finish_translation_item(job_id, claim["item_id"], "glossary-worker", result=NEW)
    return {"structured_glossary_snapshot": "PASS", "saved_novel_defaults": "PASS"}


def check_submission_recovery(db: Database) -> dict:
    from app import main

    novel = "submission-fixture"
    db.save_novel_metadata(novel, {"title": "Synthetic submission fixture"})
    for chapter in (1, 2, 3):
        db.upsert_chapter(novel, chapter, f"Chapter {chapter}", SOURCE, None, None, None)
    settings = {"model": "gpt-4o-mini", "speed_preset": "custom", "concurrency": 1}
    job_id = db.create_translation_job(novel, [1], settings, validate_launch=True)["id"]
    runner = main.TranslationRunner(db)

    async def ambiguous(**_):
        job = db.translation_job(job_id)
        assert job["activity"]["awaiting_provider"] == 1
        assert job["items"][0]["provider_started_at"]
        raise TimeoutError("mock timeout after submission")

    with patch.object(main, "async_openai_client") as provider, patch.object(runner, "_open_circuit"):
        call = provider.return_value.responses.create = AsyncMock(side_effect=ambiguous)
        asyncio.run(runner._run_job(job_id, False))
        assert call.call_count == 1
    job = db.translation_job(job_id)
    assert job["status"] == "failed"
    assert job["health"]["state"] == "provider_outcome_unknown"
    assert db.retry_failed_items(job_id, failed_only=True)["status"] == "failed"
    assert db.translation_job(job_id)["items"][0]["attempts"] == 1

    crashed_id = db.create_translation_job(novel, [2], settings, validate_launch=True)["id"]
    claim = db.claim_translation_item(crashed_id, "crashed")
    assert not db.mark_translation_provider_started(crashed_id, claim["item_id"], "wrong-worker")
    assert db.mark_translation_provider_started(crashed_id, claim["item_id"], "crashed")
    assert not db.mark_translation_provider_started(crashed_id, claim["item_id"], "crashed")
    with db.connect() as conn:
        conn.execute(f"UPDATE {db.table('translation_job_items')} SET lease_expires_at = ? WHERE id = ?",
                     ("2000-01-01T00:00:00+00:00", claim["item_id"]))
    assert db.claim_translation_item(crashed_id, "replacement")["status"] == "empty"
    assert db.translation_job(crashed_id)["items"][0]["failure_category"] == "provider_outcome_unknown"
    assert db.finish_translation_item(crashed_id, claim["item_id"], "crashed", result=NEW)["status"] == "stale_claim"

    new_id = db.create_translation_job(novel, [3], settings, validate_launch=True)["id"]
    db.run_next_translation_item(new_id, lambda *_: {"text": NEW})
    assert not db.chapter_text(novel, 3, "english")["ok"]
    assert db.translation_job_edition(new_id, 3)["text"] == NEW
    return {"ambiguous_submit_no_retry": "PASS", "crash_recovery_no_duplicate": "PASS",
            "first_translation_requires_review": "PASS"}


def check_launch_recovery(db: Database) -> dict:
    from fastapi.testclient import TestClient
    from app import main

    novel = "launch-fixture"
    db.save_novel_metadata(novel, {"title": "Synthetic retranslation launch"})
    guidance = db.save_translation_guidance(novel, GLOSSARY, STYLE)
    for number in range(1, 909):
        db.upsert_chapter(novel, number, f"Chapter {number}", SOURCE, None, OLD, "gpt-4o-mini")
    old_chapter = db.chapter_text(novel, 1, "english")
    path = "/api/translation/jobs"
    estimate_path = "/api/translation/estimate"
    payload = {"novel_id": novel, "selection_mode": "specific", "chapters": "1-500,8",
               "next_count": 25, "batch_size": 25, "translation_mode": "advanced", "speed_preset": "balanced",
               "only_untranslated": False, "model": "gpt-6-luna", "launch_id": str(uuid4())}

    def counts():
        with db.connect() as conn:
            jobs = conn.execute(f"SELECT COUNT(*) AS n FROM {db.table('translation_jobs')} WHERE novel_id = ?", (novel,)).fetchone()
            items = conn.execute(f"""SELECT COUNT(*) AS n, SUM(estimated_cost) AS reserved
                FROM {db.table('translation_job_items')} WHERE novel_id = ?""", (novel,)).fetchone()
        return int(jobs["n"]), int(items["n"]), round(float(items["reserved"] or 0), 8)

    api = TestClient(main.app, raise_server_exceptions=False)
    assert api.post(path, json=payload).status_code == 401
    main.app.dependency_overrides[main.require_translator] = lambda: None
    try:
        with patch.object(main, "database", db), patch.object(main.translation_runner, "start") as enqueue:
            with db.connect() as conn:
                conn.execute(f"ALTER TABLE {db.table('translation_jobs')} DROP COLUMN settings_json")
            assert db.prepare_translation_queue()["translation_jobs"] == ["settings_json"]
            response = api.post(estimate_path, json=payload)
            assert response.status_code == 200, response.text
            estimate = response.json()
            assert estimate["eligible_count"] == estimate["selected_count"] == estimate["existing_english_count"] == 500
            assert estimate["duplicates_removed"] == 1 and estimate["model"] == "gpt-6-luna"
            assert estimate["glossary_version"] == guidance["glossary_version"]
            entire = api.post(estimate_path, json={**payload, "selection_mode": "entire-novel"}).json()
            assert entire["eligible_count"] == 908
            next_batch = api.post(estimate_path, json={**payload, "selection_mode": "next-untranslated"}).json()
            assert next_batch["eligible_count"] == 25
            response = api.post(path, json=payload)
            assert response.headers["content-type"].startswith("application/json"), response.text
            if db.config.backend == "postgres":
                assert response.status_code == 503 and "schema is incompatible" in response.json()["detail"]
            else:
                assert response.status_code == 500 and "could not be saved" in response.json()["detail"]
            assert counts() == (0, 0, 0) and not enqueue.called
            assert db.prepare_translation_queue(apply=True)["translation_jobs"] == ["settings_json"]
            assert not any(db.prepare_translation_queue(apply=True).values())

            for cap in ({"max_total_budget": estimate["budget_reservation"] - 0.000001},
                        {"max_per_chapter_budget": estimate["max_item_reservation"] / 2}):
                response = api.post(path, json={**payload, **cap})
                assert response.status_code == 400 and "reservation exceeds" in response.json()["detail"]
            response = api.post(path, json={**payload, "only_untranslated": True})
            assert response.status_code == 400 and "No eligible chapters" in response.json()["detail"]
            assert counts() == (0, 0, 0) and not enqueue.called

            exact = {**payload, "max_total_budget": estimate["budget_reservation"],
                     "max_per_chapter_budget": estimate["max_item_reservation"]}
            enqueue.side_effect = RuntimeError("Synthetic scheduler start failure")
            response = api.post(path, json=exact)
            assert response.status_code == 200, response.text
            assert "scheduler_warning" in response.json()
            job = response.json()["job"]
            assert job["id"] == payload["launch_id"] and job["status"] == "queued" and job["total_items"] == 500
            assert [item["chapter_number"] for item in job["items"]] == list(range(1, 501))
            assert job["model"] == job["settings"]["model"] == "gpt-6-luna"
            assert counts() == (1, 500, estimate["budget_reservation"])
            enqueue.side_effect = None
            assert api.post(path, json=exact).json()["job"]["id"] == job["id"]
            assert api.post(path, json={**exact, "chapters": "501"}).status_code == 409
            assert api.post(path, json={**exact, "launch_id": str(uuid4()), "chapters": "499-501"}).status_code == 409
            assert counts() == (1, 500, estimate["budget_reservation"])

            one = {**payload, "chapters": "501", "launch_id": str(uuid4())}
            with ThreadPoolExecutor(max_workers=2) as pool:
                launches = list(pool.map(lambda _: api.post(path, json=one), range(2)))
            assert all(result.status_code == 200 and result.json()["job"]["id"] == one["launch_id"] for result in launches)
            assert counts()[:2] == (2, 501)
            before_failure = counts()
            with patch.object(db, "_translation_job", side_effect=RuntimeError("Synthetic readback failure")):
                failed = api.post(path, json={**payload, "chapters": "502-504", "launch_id": None})
            assert failed.status_code == 500 and failed.json()["detail"]
            assert counts() == before_failure

            runner = main.TranslationRunner(db)
            with patch.object(main, "async_openai_client") as provider:
                send = provider.return_value.responses.create = AsyncMock(return_value=SimpleNamespace(
                    output_text=NEW, status="completed", usage=SimpleNamespace(input_tokens=130, output_tokens=40)))
                asyncio.run(runner._run_job(one["launch_id"], mock=False))
                send.assert_awaited_once()
                assert send.call_args.kwargs["model"] == "gpt-6-luna"
            review = api.get(f"{path}/{one['launch_id']}/editions/501").json()
            assert review["text"] == NEW and review["active"]["text"] == OLD and not review["is_default"]
            assert review["metadata"]["model"] == "gpt-6-luna"
            assert review["metadata"]["glossary_version"] == guidance["glossary_version"]
            assert api.post(path, json=one).json()["job"]["status"] == "completed"
            assert db.chapter_text(novel, 1, "english") == old_chapter
            assert db.chapter_text(novel, 501, "original")["text"] == SOURCE
            assert counts() == before_failure
            with ThreadPoolExecutor(max_workers=2) as pool:
                launches = list(pool.map(lambda key: api.post(path, json={**payload, "chapters": "502", "launch_id": key}),
                                         [str(uuid4()), str(uuid4())]))
            assert sorted(result.status_code for result in launches) == [200, 409]
            assert counts()[:2] == (3, 502)
    finally:
        main.app.dependency_overrides.pop(main.require_translator, None)
    return {"backend": db.config.backend, "launch_500_of_908": "PASS", "legacy_schema_recovery": "PASS",
            "atomic_rollback_and_budget": "PASS", "duplicate_launch": "PASS", "luna_review_edition": "PASS"}


if __name__ == "__main__":
    os.environ.pop("OPENAI_API_KEY", None)
    os.environ["TRANSLATION_AUTOSTART"] = "false"
    with TemporaryDirectory(prefix="iagt-quality-") as root:
        store = Database(f"sqlite:///{Path(root) / 'fixture.sqlite3'}")
        store.initialize()
        launch_store = Database(f"sqlite:///{Path(root) / 'launch.sqlite3'}")
        launch_store.initialize()
        print(json.dumps({**check_store(store), **check_provider_and_api(store), **check_structured_glossary(store), **check_submission_recovery(store),
                          "launch_recovery": check_launch_recovery(launch_store)}, indent=2))
