from __future__ import annotations

import os
from pathlib import Path

import pytest

import honest_agent.cli as cli_mod


@pytest.fixture(autouse=True)
def _restore_environ():
    """`honest-agent` loads .env into os.environ (load_dotenv), and a key one test loads
    would still be set in the next: with two providers' keys and no model, `run` stops.
    Each test starts from the environment pytest started with."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def fake_run(monkeypatch) -> dict:
    """Replaces `run`'s async part (MCP connection, model calls) with a stub. Returns a dict
    that fills with the settings `run` resolved, by name, e.g. fake_run["mcp_url"]."""
    captured: dict = {}

    async def fake_run_async(**settings):
        captured.update(settings)
        # The models by name, with their efforts, as tests check them; the refs as passed.
        model, graders = settings["model"], settings["graders"]
        captured.update(
            model=model.name,
            model_ref=model,
            effort=model.effort,
            graders={method: ref.name for method, ref in graders.items()},
            grader_refs=graders,
            grading_effort=graders["llm_judge"].effort,
        )

    monkeypatch.setattr(cli_mod, "run_evals", fake_run_async)
    return captured


@pytest.fixture
def in_tmp_dir(tmp_path: Path, monkeypatch) -> Path:
    """Runs the test from an empty temporary folder."""
    monkeypatch.chdir(tmp_path)
    return tmp_path
