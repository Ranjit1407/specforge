"""Checkpoint, resume and idempotency tests for the pipeline, using the fake model from conftest.py."""
import json
import threading
from datetime import timedelta

import pytest

from conftest import EXTRACT, SCOPE
from specforge import store as store_module
from specforge.llm import Cancelled, LLMError
from specforge.pipeline import build_frd
from specforge.store import COMPLETED, FAILED, Run, RunBusy, StageRun, TaskRun, open_store
from sqlalchemy import func, select


def frd_json(out) -> dict:
    data = json.loads((out / "frd.json").read_text(encoding="utf-8"))
    data["info"].pop("date")
    return data


def counts(store, model, **where) -> int:
    with store.session() as s:
        return s.scalar(select(func.count()).select_from(model).filter_by(**where))


def test_normal_run_checkpoints_every_stage(docs, settings, fake_model, tmp_path):
    frd = build_frd([docs], tmp_path / "out", settings)
    store = open_store(settings.database_url)
    with store.session() as s:
        run = s.scalars(select(Run)).one()
        stages = list(s.scalars(select(StageRun).where(StageRun.run_id == run.id).order_by(StageRun.stage)))
    assert run.status == COMPLETED and run.duration_ms is not None
    assert [st.stage for st in stages] == list(range(1, 11))
    assert all(st.status == COMPLETED and st.duration_ms is not None for st in stages)
    assert counts(store, TaskRun, run_id=run.id, status=COMPLETED) == len(fake_model.calls)
    assert frd.requirements and frd.business_rules and frd.validations


def test_failed_run_resumes_from_last_checkpoint(docs, settings, fake_model, tmp_path):
    # The refiner (stage 8) fails every attempt on the first run.
    fake_model.fail_on["reviewer_notes"] = 99
    with pytest.raises(LLMError):
        build_frd([docs], tmp_path / "out", settings)
    first_calls = len(fake_model.calls)
    store = open_store(settings.database_url)
    with store.session() as s:
        run = s.scalars(select(Run)).one()
        status = {st.stage: st.status for st in s.scalars(select(StageRun).where(StageRun.run_id == run.id))}
    assert run.status == FAILED
    assert all(status[n] == COMPLETED for n in range(1, 8)) and status[8] == FAILED

    fake_model.fail_on.clear()
    fake_model.calls.clear()
    build_frd([docs], tmp_path / "out", settings)
    # Only the refiner, consolidation and summary requests run again; nothing from stages 1-7.
    assert fake_model.calls and len(fake_model.calls) < first_calls
    assert all("reviewer_notes" in p or "condensing detailed requirements" in p or "objective" in p.lower()
               for p in fake_model.calls)
    with store.session() as s:
        runs = list(s.scalars(select(Run)))
    assert len(runs) == 1 and runs[0].status == COMPLETED and runs[0].attempts == 2


def test_same_upload_after_completion_makes_no_model_calls(docs, settings, fake_model, tmp_path):
    build_frd([docs], tmp_path / "a", settings)
    fake_model.calls.clear()
    # A second upload: same content in a different folder.
    copy = tmp_path / "upload2"
    copy.mkdir()
    for f in docs.iterdir():
        (copy / f.name).write_bytes(f.read_bytes())
    build_frd([copy], tmp_path / "b", settings)
    assert fake_model.calls == []
    a, b = frd_json(tmp_path / "a"), frd_json(tmp_path / "b")
    # Everything matches except the file paths, which name the folder each upload came from.
    assert [f["path"].split("/")[-1] for f in a.pop("files")] == [f["path"].split("/")[-1] for f in b.pop("files")]
    assert a.pop("sources").keys() == b.pop("sources").keys()
    assert a == b


def test_changed_document_starts_a_new_run(docs, settings, fake_model, tmp_path):
    build_frd([docs], tmp_path / "a", settings)
    (docs / "billing.md").write_text("# Billing\n\nInvoices are due in 45 days.", encoding="utf-8")
    fake_model.calls.clear()
    build_frd([docs], tmp_path / "b", settings)
    assert fake_model.calls
    assert counts(open_store(settings.database_url), Run) == 2


def test_retries_do_not_duplicate_records(docs, settings, fake_model, tmp_path):
    # Each request type fails once and succeeds on the retry inside the same run.
    settings.max_attempts = 3
    fake_model.fail_on.update({"part 1": 1, '"Ordering" module': 1, "reviewer_notes": 1})
    frd = build_frd([docs], tmp_path / "out", settings)
    store = open_store(settings.database_url)
    with store.session() as s:
        keys = list(s.scalars(select(TaskRun.key)))
        retried = list(s.scalars(select(TaskRun).where(TaskRun.attempts > 1)))
    assert len(keys) == len(set(keys))
    assert retried and all(t.status == COMPLETED for t in retried)
    ids = [r.id for r in frd.requirements]
    assert len(ids) == len(set(ids))
    assert counts(store, StageRun) == 10


def test_cancelled_run_is_resumable(docs, settings, fake_model, tmp_path):
    cancel = threading.Event()
    original = fake_model.reply

    def stop_after_scope(prompt, schema):
        if schema is not None and schema.__name__ == "RequirementList":
            cancel.set()
        return original(prompt, schema)

    fake_model.reply = stop_after_scope
    with pytest.raises(Cancelled):
        build_frd([docs], tmp_path / "out", settings, cancel=cancel)
    fake_model.reply = original
    store = open_store(settings.database_url)
    with store.session() as s:
        run = s.scalars(select(Run)).one()
    assert run.status == FAILED and run.error == "stopped by the user"
    fake_model.calls.clear()
    build_frd([docs], tmp_path / "out", settings)
    assert not any(SCOPE in p for p in fake_model.calls)


def test_crashed_run_is_recovered_and_resumed(docs, settings, fake_model, tmp_path, monkeypatch):
    fake_model.fail_on["reviewer_notes"] = 99
    with pytest.raises(LLMError):
        build_frd([docs], tmp_path / "out", settings)
    store = open_store(settings.database_url)
    # Simulate a process that died mid-stage: still IN_PROGRESS, owned by another process, heartbeat fresh.
    with store.tx() as s:
        run = s.scalars(select(Run)).one()
        run.status, run.owner, run.heartbeat_at = "IN_PROGRESS", "otherhost:1", store_module._now()
    fake_model.fail_on.clear()
    with pytest.raises(RunBusy):
        build_frd([docs], tmp_path / "out", settings)
    # Once its heartbeat is stale, the server's start-up recovery marks it FAILED and it resumes.
    with store.tx() as s:
        s.scalars(select(Run)).one().heartbeat_at = store_module._now() - timedelta(seconds=store_module.STALE_AFTER + 5)
    assert store.recover_interrupted() == 1
    fake_model.calls.clear()
    build_frd([docs], tmp_path / "out", settings)
    assert fake_model.calls and not any(SCOPE in p or EXTRACT in p for p in fake_model.calls)


def test_no_cache_starts_fresh(docs, settings, fake_model, tmp_path):
    build_frd([docs], tmp_path / "a", settings)
    fake_model.calls.clear()
    settings.use_cache = False
    build_frd([docs], tmp_path / "b", settings)
    assert fake_model.calls
    assert counts(open_store(settings.database_url), Run) == 2
