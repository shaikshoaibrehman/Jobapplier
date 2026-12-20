"""Regression tests for the final sweep: malformed LLM tailoring output must degrade gracefully."""
import asyncio

import pytest

from src.config import TailorCfg
from src.llm.ollama_client import LLMError
from src.tailoring.tailor import ResumeTailor

REQS = {"required_skills": ["Python"], "keywords": ["Python"]}


class FakeLLM:
    model = "fake"

    def __init__(self, tailored):
        self.responses = [tailored]  # one LLM call per job

    async def json(self, system, prompt):
        if not self.responses:
            raise LLMError("no more")
        return self.responses.pop(0)


def tailor(prof, tailored):
    return asyncio.run(ResumeTailor(FakeLLM(tailored), prof, TailorCfg()).tailor("Backend Engineer", "Acme", "JD", None))


@pytest.mark.parametrize("bad_index", [None, "abc", "missing"])
def test_bad_role_index_is_skipped_not_fatal(prof, bad_index):
    entry = {"bullets": ["Rewritten bullet A", "Rewritten bullet B"]}
    if bad_index != "missing":
        entry["index"] = bad_index
    t = tailor(prof, {"summary": "New summary.", "experience": [entry]})
    assert t.used_llm and t.summary == "New summary."
    assert t.roles[0].bullets == prof.experience[0].bullets  # untouched, not crashed


def test_string_where_list_expected_is_ignored(prof):
    t = tailor(prof, {"skills": "Python, Kafka", "keywords_added": "Kafka",
                      "experience": [{"index": 0, "bullets": "Built Django REST APIs serving 2M requests/day."}]})
    assert t.skills == prof.skills[:20]  # not ['P', 'y', 't', ...]
    assert t.keywords_added == []
    assert t.roles[0].bullets == prof.experience[0].bullets


def test_index_zero_is_kept(prof):
    t = tailor(prof, {"experience": [{"index": 0, "bullets": ["Built Django REST APIs serving 2M requests/day.",
                                                              "Cut AWS costs by 30% with Docker containers."]}]})
    assert t.roles[0].bullets[1] == "Cut AWS costs by 30% with Docker containers."


def test_non_string_summary_is_handled(prof):
    assert tailor(prof, {"summary": ["Backend engineer.", "Loves Python."]}).summary == "Backend engineer. Loves Python."
    base = ResumeTailor(None, prof, TailorCfg()).base(None).summary
    assert tailor(prof, {"summary": {"text": "x"}}).summary == base  # junk ignored, base summary kept


def test_unexpected_error_during_merge_falls_back_to_base(prof, monkeypatch):
    from src.tailoring import guardrails

    def boom(*a, **k):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(guardrails, "sanitize_skills", boom)
    t = tailor(prof, {"summary": "New summary."})
    assert not t.used_llm and t.summary == ResumeTailor(None, prof, TailorCfg()).base(None).summary and any("unusable" in c for c in t.changes)
