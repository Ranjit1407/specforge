"""Shared fixtures: a scripted stand-in for the model, a throwaway checkpoint database and sample documents.

The fake model answers every request instantly with valid JSON derived from the prompt, so the whole pipeline runs
in seconds without Ollama or OpenRouter, and tests can count requests and inject failures.
"""
import json
import os
import re
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from specforge import llm as llm_module  # noqa: E402
from specforge.config import Settings  # noqa: E402
from specforge.store import Base, open_store  # noqa: E402
from sqlalchemy import text as sql  # noqa: E402

DOCS = {
    "orders.md": "# Ordering\n\nA clerk shall create an order for a registered customer. Orders above 500 USD need "
                 "manager approval before they are confirmed.\n\nThe clerk can cancel an order until it ships.",
    "billing.md": "# Billing\n\nThe system shall invoice the customer when an order ships. Invoices are due in 30 days. "
                  "\n\nA finance user can issue a credit note for a returned item.",
}


# Markers that identify which agent sent a prompt.
SCOPE = "preparing a Functional Requirements Document (FRD)"
EXTRACT = 'writing the functional requirements for the "'


class FakeModel:
    """Replaces LLM._call. `fail_on` maps a prompt marker to the number of times requests containing it fail."""

    def __init__(self):
        self.calls: list[str] = []
        self.fail_on: dict[str, int] = {}
        self.lock = threading.Lock()

    def reply(self, prompt: str, schema) -> str:
        ids = re.findall(r"\[(D\d+-\d{3})\]", prompt)
        name = schema.__name__ if schema else "text"
        if name == "text":
            return "Notes: ordering and billing rules " + " ".join(f"[{i}]" for i in ids[:3])
        if name == "ProjectContext":
            return json.dumps({"title": "Order Desk", "purpose": "Manage orders and invoices",
                               "scope_in": ["Ordering", "Billing"],
                               "roles": [{"role": "Clerk"}, {"role": "Finance user"}],
                               "modules": [{"name": "Ordering", "description": "orders", "search_queries": ["order"]},
                                           {"name": "Billing", "description": "invoices", "search_queries": ["invoice"]}]})
        if name == "Specification":
            return json.dumps({"assumptions": [{"assumption": "Customers are registered", "sources": ids[:1]}]})
        if name == "RequirementList":
            module = re.search(r'requirements for the "?([A-Za-z ]+?)"? module', prompt)
            label = module.group(1) if module else "General"
            fr = re.findall(r'"id": "(FR-\d{3})"', prompt)
            if fr:  # refiner: return the flagged requirements, rewritten
                return json.dumps({"requirements": [{"id": i, "title": f"Refined {i}", "description": "Refined text",
                                                     "sources": ids[:1]} for i in dict.fromkeys(fr)]})
            return json.dumps({"requirements": [
                {"title": f"{label} rule {n}", "description": f"The system shall handle {label.lower()} case {n}.",
                 "sources": ids[n - 1:n], "acceptance_criteria": ["Given x, when y, then z"]} for n in (1, 2)]})
        if name == "Review":
            fr = re.findall(r'"id": "(FR-\d{3})"', prompt)
            return json.dumps({"issues": [{"req_id": fr[0], "type": "vague", "note": "be precise"}] if fr else []})
        if name == "Consolidation":  # one capability covering the whole batch, plus a rule and a validation
            local = re.findall(r'"id": "(R\d+)"', prompt)
            return json.dumps({"requirements": [{"title": "Handle the module", "description": "The system shall handle it.",
                                                 "expected_results": ["It is handled"], "covers": local}],
                               "business_rules": [{"rule": "Invoices are due in 30 days", "covers": local[:1]}],
                               "validations": [{"check": "Order total is numeric", "on_failure": "Reject the order",
                                                "covers": local[-1:]}]})
        if name == "Summary":
            return json.dumps({"objective": "Run the order desk", "overview": "Orders and invoices"})
        raise AssertionError(f"unexpected schema {name}")

    def __call__(self, llm, prompt, max_tokens, json_mode=False, schema=None, omit=None):
        """Stands in for one attempt at the local model: returns (reply, None) or (None, error) like the real one,
        so the client's retry loop and checkpoint logging run unchanged."""
        with self.lock:
            self.calls.append(prompt)
            for marker, remaining in self.fail_on.items():
                if remaining and marker in prompt:
                    self.fail_on[marker] = remaining - 1
                    return None, llm_module.LLMError(f"injected failure ({marker})")
        return self.reply(prompt, schema), None


@pytest.fixture
def fake_model(monkeypatch):
    model = FakeModel()
    monkeypatch.setattr(llm_module.LLM, "_call_local", lambda self, *a, **k: model(self, *a, **k))
    # No real Ollama in tests: keep the default characters-per-token ratio.
    monkeypatch.setattr(llm_module.LLM, "calibrate", lambda self, text: None)
    return model


@pytest.fixture
def docs(tmp_path) -> Path:
    folder = tmp_path / "docs"
    folder.mkdir()
    for name, text in DOCS.items():
        (folder / name).write_text(text, encoding="utf-8")
    return folder


@pytest.fixture
def database_url(tmp_path) -> str:
    """A throwaway SQLite file, or the scratch PostgreSQL database in TEST_DATABASE_URL, emptied first."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        return f"sqlite:///{(tmp_path / 'cp.db').as_posix()}"
    assert url.rstrip("/").endswith("_test"), "TEST_DATABASE_URL must name a scratch database ending in _test"
    store = open_store(url)
    with store.tx() as s:
        for table in reversed(Base.metadata.sorted_tables):
            s.execute(sql(f"DELETE FROM {table.name}"))
    return url


@pytest.fixture
def settings(tmp_path, database_url) -> Settings:
    return Settings(llm_mode="ollama", api_key="", ollama_models=["fake"], use_dense=False,
                    cache_dir=tmp_path / "cache", database_url=database_url, max_attempts=1, retry_base_seconds=0)
