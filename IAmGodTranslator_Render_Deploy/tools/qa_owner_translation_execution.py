"""Qualify owner-approved translation against PostgreSQL 18 with a mocked API."""

import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import main, owner_auth
from app.db import Database
from tools.prepare_translation_queue import check_sequences


NOVEL = "owner-translation-fixture"
SOURCE = "合成章節。旅人穿過城門。"
ENGLISH = "The traveler crossed the city gate."
PROPOSAL = "The traveler passed through the gate into the city."
KEY = "synthetic-owner-credential"
HOST = "fixture.tailnet.ts.net:8444"
ORIGIN = f"https://{HOST}"
HEADERS = {"Host": "localhost", "X-Forwarded-Host": HOST, "X-Forwarded-Proto": "https",
           "X-Forwarded-For": "100.64.0.12", "Tailscale-User-Login": "owner@example.invalid",
           "Origin": ORIGIN, owner_auth.CSRF_HEADER: "1"}
CREATE = "/api/translation/jobs"


@contextmanager
def fixture_store(url):
    schema = f"owner_translation_{uuid4().hex}"
    with patch.dict(os.environ, {"DB_SCHEMA": schema, "IAGT_AUTH_MODE": "owner",
                                 "TRANSLATION_AUTOSTART": "false", "OPENAI_API_KEY": "ignored-fixture-key"}):
        db = Database(url)
        try:
            db.initialize()
            owner = owner_auth.Owner(ORIGIN, HOST, HEADERS["Tailscale-User-Login"], str(uuid4()))
            db.ensure_user_profile(owner.user_id, "owner@example.invalid", "admin", "Fixture owner")
            owner_auth.initialize(db, owner)
            db.save_novel_metadata(NOVEL, {"title": "Owner translation fixture"})
            for chapter in (1, 2, 3):
                db.upsert_chapter(NOVEL, chapter, f"Chapter {chapter}", SOURCE, None, ENGLISH, "gpt-4o-mini")
            yield db, owner
        finally:
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


async def fixture_ingress(scope, receive, send):
    scope[owner_auth.PEER_EXTENSION] = True
    await main.app(scope, receive, send)


def wait_idle(runner, job_id):
    deadline = monotonic() + 10
    while runner.active(job_id) and monotonic() < deadline:
        sleep(0.03)
    assert not runner.active(job_id), "Translation worker did not stop"


def form(chapters, **fields):
    return {"novel_id": NOVEL, "selection_mode": "specific", "chapters": ",".join(map(str, chapters)), "only_untranslated": False,
            "model": "gpt-6-luna", "speed_preset": "careful", "max_workers": 1, "max_concurrency": 1,
            "retry_count": 0, "max_total_budget": 0.05, "max_per_chapter_budget": 0.01, **fields}


def queued(client, chapters, **fields):
    response = client.post(CREATE, json=form(chapters, **fields))
    assert response.status_code == 200, response.text
    job = response.json()["job"]
    assert job["status"] == "queued" and job["total_items"] == len(chapters)
    return str(job["id"])


def action(client, db, job_id, *, caps=None, expected=200):
    job = db.translation_job(job_id)
    approval = {"approve_spend": True, "max_total_budget": job["max_total_budget"],
                "max_per_chapter_budget": job["max_per_chapter_budget"], **(caps or {})}
    response = client.post(f"{CREATE}/{job_id}/run-next", json=approval)
    assert response.status_code == expected, response.text
    if expected == 200:
        assert response.json()["started"] is True
    return response


def check_restore(client, db):
    assert check_sequences(db) == {}
    old_id = queued(client, [2])
    client.post(f"{CREATE}/{old_id}/stop").raise_for_status()
    table = db.table("translation_job_items")
    with db.connect() as conn:
        first_item = conn.execute(f"SELECT id FROM {table} WHERE job_id = ?", (old_id,)).fetchone()["id"]
        conn.execute("SELECT setval(pg_get_serial_sequence(?, 'id'), ?, false)", (table, first_item))
        sequence = conn.execute("SELECT pg_get_serial_sequence(?, 'id') AS name", (table,)).fetchone()["name"]
        before = conn.execute(f"SELECT last_value, is_called FROM {sequence}").fetchone()
    assert set(check_sequences(db)) == {"translation_job_items"}
    assert check_sequences(db) == {"translation_job_items": "next ID does not exceed highest restored ID"}
    with db.connect() as conn:
        assert conn.execute(f"SELECT last_value, is_called FROM {sequence}").fetchone() == before
    launch_id = str(uuid4())
    response = client.post(CREATE, json=form([1], launch_id=launch_id))
    assert response.status_code == 503 and "restored database sequences" in response.json()["detail"]
    assert db.translation_job(launch_id) is None
    assert [str(job["id"]) for job in db.translation_jobs()] == [old_id]
    with db.connect() as conn:
        assert conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] == 1
        # Only the disposable fixture performs this DBA correction.
        conn.execute(f"SELECT setval(pg_get_serial_sequence(?, 'id'), (SELECT MAX(id) FROM {table}))", (table,))
    assert check_sequences(db) == {}
    job_id = queued(client, [1], launch_id=launch_id)
    with db.connect() as conn:
        assert conn.execute(f"SELECT id FROM {table} WHERE job_id = ?", (job_id,)).fetchone()["id"] > first_item
    print("PASS PG18 stale restored sequence detection is read-only, launch rolls back, and fixture repair preserves prior IDs")
    return job_id


def check_execution(client, db, runner, key_file, provider, create):
    job_id = check_restore(client, db)
    run_url = f"{CREATE}/{job_id}/run-next"
    assert client.post(run_url).status_code == 400
    assert client.post(run_url + "?mock=true", json={"approve_spend": True}).status_code == 400
    action(client, db, job_id, caps={"max_total_budget": 1}, expected=409)
    assert client.post(run_url, headers={"Origin": "https://other.invalid"}).status_code == 403
    assert client.post(run_url, headers={owner_auth.CSRF_HEADER: ""}).status_code == 403
    assert client.post(run_url, headers={"Tailscale-User-Login": "other@example.invalid"}).status_code == 403
    action(client, db, job_id, expected=503)
    assert db.translation_job(job_id)["items"][0]["attempts"] == 0
    key_file.write_text(KEY + "\n")
    key_file.chmod(0o644)
    action(client, db, job_id, expected=503)
    key_file.chmod(0o640)
    runner.start_existing()
    assert not runner.active(job_id)
    client.post(f"{CREATE}/{job_id}/pause").raise_for_status()
    action(client, db, job_id, expected=409)
    client.post(f"{CREATE}/{job_id}/resume").raise_for_status()
    assert not runner.active(job_id) and create.call_count == 0

    started, release = Event(), Event()

    async def blocking_response(**_kwargs):
        started.set()
        if not await asyncio.to_thread(release.wait, 10):
            raise AssertionError("Fixture never released its provider")
        return SimpleNamespace(output_text=PROPOSAL, status="completed",
                               usage=SimpleNamespace(input_tokens=120, output_tokens=26))

    create.side_effect = blocking_response
    action(client, db, job_id)
    try:
        assert started.wait(10), "Approved job never reached the mock provider"
        action(client, db, job_id, expected=409)
        assert create.call_count == 1
    finally:
        release.set()
        wait_idle(runner, job_id)
    action(client, db, job_id, expected=409)
    assert provider.call_args.kwargs == {"api_key": KEY, "base_url": "https://api.openai.com/v1", "max_retries": 0}
    assert create.call_args.kwargs["model"] == "gpt-6-luna"
    assert create.call_args.kwargs["store"] is False and create.call_args.kwargs["max_output_tokens"] > 0
    review = db.translation_job_edition(job_id, 1)
    assert review["text"] == PROPOSAL and review["active"]["text"] == ENGLISH and not review["is_default"]
    assert db.chapter_text(NOVEL, 1, "original")["text"] == SOURCE
    finished = db.translation_job(job_id)
    assert finished["status"] == "completed" and finished["items"][0]["attempts"] == 1
    assert 0 < finished["actual_cost"] <= finished["max_total_budget"]

    duplicate_check = queued(client, [1])
    assert client.post(CREATE, json=form([1])).status_code == 409
    uncapped = queued(client, [3], max_total_budget=None)
    action(client, db, uncapped, expected=409)
    client.post(f"{CREATE}/{uncapped}/stop").raise_for_status()
    assert client.post(run_url, headers={"Origin": ORIGIN, owner_auth.CSRF_HEADER: ""}).status_code == 403
    token = client.cookies.get(owner_auth.COOKIE)
    client.put("/api/owner/admin", json={"active": False}).raise_for_status()
    assert client.post(run_url, headers={"Cookie": f"{owner_auth.COOKIE}={token}"}).status_code == 401
    client.put("/api/owner/admin", json={"active": True}).raise_for_status()
    print("PASS explicit confirmation, no startup/resume, CSRF/identity/revocation, missing/insecure credential, deduplication and edition preservation")

    client.post(f"{CREATE}/{duplicate_check}/stop").raise_for_status()
    cancelled = queued(client, [2, 3])
    started.clear()
    release.clear()
    action(client, db, cancelled)
    try:
        assert started.wait(10)
        client.post(f"{CREATE}/{cancelled}/pause").raise_for_status()
        assert client.post(f"{CREATE}/{cancelled}/resume").status_code == 409
        assert db.translation_job(cancelled)["status"] == "paused"
        client.post(f"{CREATE}/{cancelled}/stop").raise_for_status()
        action(client, db, cancelled, expected=409)
    finally:
        release.set()
        wait_idle(runner, cancelled)
    client.post(f"{CREATE}/{cancelled}/resume").raise_for_status()
    client.post(f"{CREATE}/{cancelled}/retry-failed").raise_for_status()
    saved = db.translation_job(cancelled)
    assert saved["status"] == "cancelled" and all(item["status"] == "cancelled" for item in saved["items"])
    assert sum(item["attempts"] for item in saved["items"]) == 1 and create.call_count == 2
    assert db.translation_job_editions(cancelled)["editions"] == []
    print("PASS pause blocks requeue while a request drains; cancellation prevents another call or review save and survives requeue/retry")


def check_budget(client, db, runner, create):
    estimate = client.post("/api/translation/estimate", json=form([2])).json()
    cap = estimate["budget_reservation"]
    assert cap > 0
    create.side_effect = type("BadRequestError", (Exception,), {"status_code": 400})(KEY + " raw response")
    for limiting_cap in ("max_total_budget", "max_per_chapter_budget"):
        caps = {"max_total_budget": cap * 2, "max_per_chapter_budget": cap * 2, limiting_cap: cap}
        job_id = queued(client, [2], **caps)
        calls = create.call_count
        action(client, db, job_id)
        wait_idle(runner, job_id)
        failed = db.translation_job(job_id)
        assert failed["status"] == "failed" and failed["items"][0]["error"] == "BadRequestError 400"
        assert KEY not in str(failed)
        client.post(f"{CREATE}/{job_id}/retry-failed").raise_for_status()
        assert not runner.active(job_id) and create.call_count == calls + 1
        action(client, db, job_id)
        wait_idle(runner, job_id)
        job = db.translation_job(job_id)
        assert job["status"] == "paused" and job["error"] == "budget_reached"
        assert job["items"][0]["attempts"] == 1 and create.call_count == calls + 1
        client.post(f"{CREATE}/{job_id}/stop").raise_for_status()
    print("PASS independent total and chapter retry limits prevent further provider calls; raw provider detail stays out of job data")


def main_test():
    url = os.environ["IAGT_AUTH_FIXTURE_DSN"]
    assert urlsplit(url).hostname == "127.0.0.1" and urlsplit(url).path == "/iagt_auth_fixture"
    with psycopg.connect(url) as conn:
        assert 180000 <= conn.info.server_version < 190000
    with fixture_store(url) as (db, owner), TemporaryDirectory() as temp:
        key_file = Path(temp) / "key"
        runner = main.TranslationRunner(db)
        with patch.object(main, "database", db), patch.object(main, "translation_runner", runner), \
             patch.object(main.app.state, "private_owner", owner, create=True), \
             patch.object(main, "OWNER_OPENAI_KEY_FILE", key_file), patch("openai.AsyncOpenAI") as provider:
            create = AsyncMock()
            provider.return_value.__aenter__.return_value.responses.create = create
            client = TestClient(fixture_ingress, base_url=ORIGIN, headers=HEADERS)
            assert client.post(f"{CREATE}/{uuid4()}/run-next").status_code == 401
            untrusted = TestClient(main.app, base_url=ORIGIN, headers=HEADERS)
            assert untrusted.post(f"{CREATE}/{uuid4()}/run-next").status_code == 403
            client.put("/api/owner/admin", json={"active": True}).raise_for_status()
            check_execution(client, db, runner, key_file, provider, create)
            check_budget(client, db, runner, create)


if __name__ == "__main__":
    main_test()
