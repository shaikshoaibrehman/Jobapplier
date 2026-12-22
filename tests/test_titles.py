"""/titles: suggestions are only searched after approval."""
import asyncio

from src import titles
from src.config import AppConfig


class LLM:
    async def json(self, system, prompt):
        return {"titles": ["Platform Engineer", "Python Developer", "Integration Engineer"]}


def test_suggest_skips_existing_and_needs_approval(memdb, prof):
    cfg = AppConfig.model_validate({"search": {"keywords": ["Python Developer"]}})
    got = asyncio.run(titles.suggest(LLM(), prof, cfg.search.keywords))
    assert got == ["Platform Engineer", "Integration Engineer"]
    titles.apply_to(cfg)
    assert cfg.search.keywords == ["Python Developer"]  # nothing added yet
    titles.approve(["Platform Engineer"])
    titles.apply_to(cfg)
    assert cfg.search.keywords == ["Python Developer", "Platform Engineer"]


def test_fallback_without_ai(memdb, prof):
    got = asyncio.run(titles.suggest(None, prof, ["Platform Engineer"]))
    assert "Platform Engineer" not in got and "Integration Engineer" in got
