"""Web API: jobs survive a server restart, interrupted jobs resume, and a re-upload reuses the finished run."""
import time

import pytest
from fastapi.testclient import TestClient

from conftest import DOCS
from specforge import web
from specforge.config import Settings


@pytest.fixture
def client(tmp_path, monkeypatch, fake_model, settings):
    monkeypatch.setattr(web, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(web, "Settings", lambda **kw: Settings(**{**settings.__dict__, **kw, "llm_mode": "ollama"}))
    monkeypatch.setattr(web, "jobs", {})
    with TestClient(web.app) as c:
        yield c


def upload(client) -> str:
    files = [("files", (name, text.encode(), "text/markdown")) for name, text in DOCS.items()]
    return client.post("/api/jobs", files=files, data={"title": "", "llm_mode": "ollama"}).json()["id"]


def wait(client, job_id: str) -> dict:
    for _ in range(300):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in web.TERMINAL:
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_upload_runs_and_reupload_reuses_checkpoints(client, fake_model):
    first = wait(client, upload(client))
    assert first["status"] == "done" and first["frd"]["requirements"]
    fake_model.calls.clear()
    second = wait(client, upload(client))
    assert second["status"] == "done" and fake_model.calls == []
    assert client.get(f"/api/jobs/{second['id']}/download/docx").status_code == 200


def test_interrupted_job_survives_restart_and_resumes(client, fake_model):
    fake_model.fail_on["reviewer_notes"] = 99
    job_id = upload(client)
    assert wait(client, job_id)["status"] == "error"
    # Simulate a crash mid-run: the saved job still says "running" and the in-memory list is gone.
    store = web._store()
    store.save_job(job_id, status="running")
    web.jobs.clear()
    web._restore_jobs()
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "error" and job["error"] == web.INTERRUPTED and job["resumable"]

    fake_model.fail_on.clear()
    fake_model.calls.clear()
    assert client.post(f"/api/jobs/{job_id}/resume").status_code == 200
    job = wait(client, job_id)
    assert job["status"] == "done"
    assert fake_model.calls and len(fake_model.calls) < 10  # only the stages after the review ran


def test_resume_rejects_a_running_or_finished_job(client):
    job_id = upload(client)
    wait(client, job_id)
    assert client.post(f"/api/jobs/{job_id}/resume").status_code == 409


def test_a_page_left_open_across_a_restart_learns_how_the_job_ended(client, fake_model):
    # The page had seen many events before the restart; the restored job has none, so its stream used to close
    # without a word and the browser reconnected forever, with Stop doing nothing.
    fake_model.fail_on["reviewer_notes"] = 99
    job_id = upload(client)
    wait(client, job_id)
    web._store().save_job(job_id, status="running")
    web.jobs.clear()
    web._restore_jobs()

    stream = client.get(f"/api/jobs/{job_id}/events", headers={"Last-Event-ID": "500"}).text
    assert '"status": "error"' in stream and web.INTERRUPTED in stream
    stopped = client.post(f"/api/jobs/{job_id}/cancel").json()
    assert stopped == {"status": "error", "error": web.INTERRUPTED}
