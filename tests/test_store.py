"""Checkpoint store: transactional upserts under concurrency, run ownership and recovery.

Runs on SQLite always, and on PostgreSQL too when TEST_DATABASE_URL points at a scratch database, e.g.
    TEST_DATABASE_URL=postgresql+psycopg://postgres:<password>@localhost:5432/specforge_test
The PostgreSQL database is emptied before each test, so never point it at real data.
"""
import os
import threading

import pytest
from sqlalchemy import func, select, text

from specforge.store import COMPLETED, FAILED, IN_PROGRESS, RETRYING, Base, RunBusy, Store, TaskRun

URLS = ["sqlite"] + (["postgresql"] if os.environ.get("TEST_DATABASE_URL") else [])


@pytest.fixture(params=URLS)
def store(request, tmp_path) -> Store:
    if request.param == "sqlite":
        url = f"sqlite:///{(tmp_path / 'store.db').as_posix()}"
    else:
        url = os.environ["TEST_DATABASE_URL"]
        assert url.rstrip("/").endswith("_test"), "TEST_DATABASE_URL must name a scratch database ending in _test"
    st = Store(url)
    st.migrate()
    with st.tx() as s:
        for table in reversed(Base.metadata.sorted_tables):
            s.execute(text(f"DELETE FROM {table.name}"))
    yield st
    st.engine.dispose()


def open_run(store: Store, key: str = "f" * 64, **kw):
    return store.open_run(key, title="t", inputs=[], settings={}, out_dir="out", **kw)


def test_concurrent_task_upserts_never_duplicate(store):
    run_id, _ = open_run(store)
    errors = []

    def work():
        try:
            for _ in range(5):
                store.begin_task(run_id, "k" * 64, "RequirementList", 5)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    with store.session() as s:
        rows = list(s.scalars(select(TaskRun)))
    assert len(rows) == 1 and rows[0].attempts == 40 and rows[0].status == RETRYING


def test_task_lifecycle_and_stage_output(store):
    run_id, done = open_run(store)
    assert done == []
    store.begin_task(run_id, "a" * 64, "Review", 7)
    store.task_attempt_failed(run_id, "a" * 64, "timeout")
    store.complete_task(run_id, "a" * 64, '{"merges": []}', "ollama:test")
    assert store.task_output(run_id, "a" * 64) == '{"merges": []}'
    store.begin_stage(run_id, 7, "Quality review")
    store.complete_stage(run_id, 7, {"reqs": [1, 2]})
    assert store.stage_output(run_id, 7) == {"reqs": [1, 2]}
    assert open_run(store)[1] == [7]


def test_failed_run_keeps_completed_work_and_marks_the_rest_failed(store):
    run_id, _ = open_run(store)
    store.begin_stage(run_id, 1, "a")
    store.complete_stage(run_id, 1, {})
    store.begin_stage(run_id, 2, "b")
    store.begin_task(run_id, "b" * 64, "text", 2)
    store.finish_run(run_id, FAILED, "boom")
    stages = {s.stage: s.status for s in store.stages(run_id)}
    assert stages == {1: COMPLETED, 2: FAILED}
    with store.session() as s:
        assert s.scalar(select(func.count()).select_from(TaskRun).where(TaskRun.status == FAILED)) == 1
    assert store.run(run_id).status == FAILED


def test_a_live_run_is_not_taken_over(store):
    run_id, _ = open_run(store)
    with store.tx() as s:
        from specforge.store import Run
        s.get(Run, run_id).owner = "elsewhere:1"
    with pytest.raises(RunBusy):
        open_run(store)
    assert store.run(run_id).status == IN_PROGRESS
