"""DM-00: the backend presents itself as Datamatic, and nothing else, to users and operators."""

from __future__ import annotations

import re

import pytest
from httpx import ASGITransport, AsyncClient

LEGACY = re.compile(
    r"atlas|unity\s?works|datmatic|ai[ -]coding[ -]assistant|\bAI Assistant\b", re.I
)


def test_api_metadata_names_datamatic() -> None:
    from app.main import app

    assert app.title == "Datamatic API"
    assert "Datamatic" in app.description
    assert not LEGACY.search(app.title + app.description)


def test_openapi_document_carries_the_datamatic_title() -> None:
    from app.main import app

    info = app.openapi()["info"]
    assert info["title"] == "Datamatic API"
    assert not LEGACY.search(str(info))


@pytest.mark.asyncio
async def test_health_and_root_report_the_datamatic_service() -> None:
    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        health = (await client.get("/api/v1/admin/health")).json()
        root = (await client.get("/")).json()
    assert health == {"status": "ok", "service": "datamatic-api"}
    assert root["service"] == "Datamatic API"


def test_assistant_introduces_itself_as_datamatic() -> None:
    from app.shared.identity import ASSISTANT_IDENTITY, ASSISTANT_NAME

    assert ASSISTANT_NAME == "Datamatic"
    expected = 'answer: "I am Datamatic. Datamatic is the company’s internal operations assistant."'
    assert expected in ASSISTANT_IDENTITY
    assert "Atlas" not in ASSISTANT_IDENTITY
    # DM-00A: no person-specific or invented ownership claim in the self-description.
    for claim in ("Jeyachandran", "UnityWorks", "Continental Catering", "developed by"):
        assert claim not in ASSISTANT_IDENTITY


def test_a_built_persona_prompt_carries_the_self_description() -> None:
    from app.voice.persona import build_system_instruction

    prompt = build_system_instruction([], "")
    assert "Datamatic is the company’s internal operations assistant." in prompt
    assert not LEGACY.search(prompt) and "Jeyachandran" not in prompt


def test_every_system_prompt_introduction_says_datamatic() -> None:
    from app.agents import orchestrator
    from app.cognitive_integration import adapters_prod, pipeline
    from app.document_platform.conversation import assistant, brain
    from app.intelligence.prompt import composer
    from app.prompts.modules.base import personas
    from app.voice import persona

    for module in (
        orchestrator,
        adapters_prod,
        pipeline,
        assistant,
        brain,
        composer,
        personas,
        persona,
    ):
        text = open(module.__file__, encoding="utf-8").read()
        assert "You are Datamatic" in text, module.__name__
        assert "You are Atlas" not in text, module.__name__


def test_verification_email_is_from_datamatic() -> None:
    from app.mailer.templates import signup_code

    msg = signup_code("person@example.test", "Pat", "123456", 10)
    assert msg.subject == "123456 is your Datamatic verification code"
    assert "Datamatic" in msg.text and "Datamatic" in msg.html
    assert not LEGACY.search(msg.subject + msg.text + msg.html)


def test_generated_files_are_authored_by_datamatic() -> None:
    from app.document_platform.generation.builders import excel, pdf, word

    for module in (excel, pdf, word):
        source = open(module.__file__, encoding="utf-8").read()
        assert "Datamatic Generation Platform" in source
        assert "UnityWorks" not in source


def test_distribution_is_datamatic_backend() -> None:
    import tomllib
    from pathlib import Path

    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["name"] == "datamatic-backend"
    assert not LEGACY.search(project["description"])


def test_builtin_docs_skill_is_datamatic_docs() -> None:
    from app.skills.service import load_builtin_packages

    slugs = {pkg.skill.name for pkg in load_builtin_packages()}
    assert "datamatic-docs" in slugs
    assert not any("atlas" in s for s in slugs)
