"""D-DIAG-701, D-DIAG-702: the import line takes its model, tier, token counts and schema field
path from the code that knows them, and a name inside a failing field path never reaches the log.

INVARIANT: the field path in kestrel.log is dotted schema names and indexes only; a key the model
chose is `other`. Invented text only; no network."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ValidationError

from kestrel import logging_setup, paths, ui_events
from kestrel.llm.client import ChatResult
from kestrel.llm.guard import GuardResult, ValidationReason
from tests.test_import_by_reference import RESUME, ROLE1, ROLE2, _Fake

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

NAME = "SyntheticName"


@pytest.fixture
def file_log():
    logging_setup._configured = False
    before = list(logging.getLogger().handlers)
    logging_setup.configure_logging()
    yield paths.logs_dir() / "kestrel.log"
    root = logging.getLogger()
    for handler in list(root.handlers):
        if handler not in before:
            handler.close()
            root.removeHandler(handler)
    logging_setup._configured = False


class _Counting(_Fake):
    """The fake with token counts on every answer and the settings the import reads."""

    def __init__(self, model: str) -> None:
        super().__init__(roles=(ROLE1, ROLE2))
        tier = SimpleNamespace(model=model)
        self.settings = SimpleNamespace(llm=SimpleNamespace(
            tiers={"tier1": tier, "tier2": tier, "tier3": tier, "docsel": tier}))

    async def complete(self, **kw):
        res = await super().complete(**kw)
        return ChatResult(content=res.content, model=res.model, prompt_tokens=10,
                          completion_tokens=3)


async def _propose(client, **kw):
    """What the web caller does around propose_import: collect the facts, note them whatever way
    the import ends."""
    from kestrel.docs import imports

    facts = imports.begin_facts()
    try:
        return await imports.propose_import(client, RESUME, source_format="md", **kw)
    finally:
        ui_events.note_import(**facts.fields())


def _validation_error(loc_model: type[BaseModel], payload: dict) -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        loc_model.model_validate(payload)
    return caught.value


def test_a_finished_import_notes_its_model_tier_and_token_totals() -> None:
    model = sorted(ui_events._catalog_models())[0]
    notes = ui_events.begin_import_notes()
    fake = _Counting(model)
    prop = asyncio.run(_propose(fake))
    assert prop.error is None
    calls = len(fake.sent)
    assert calls >= 3
    assert notes["prompt_tokens"] == 10 * calls and notes["completion_tokens"] == 3 * calls
    assert notes["model"] == model
    assert notes["tier"] == "docsel"


def test_a_failed_import_still_notes_its_tokens() -> None:
    notes = ui_events.begin_import_notes()
    fake = _Counting("some-model")
    fake.fail_role = 0
    prop = asyncio.run(_propose(fake))
    assert prop.error is not None
    assert notes["prompt_tokens"] == 10 * len(fake.sent) and notes["prompt_tokens"] > 0


def test_a_schema_failure_notes_its_dotted_path_of_names_and_indexes() -> None:
    class Inner(BaseModel):
        bullets: list[int]

    class Outer(BaseModel):
        roles: list[Inner]

    exc = _validation_error(Outer, {"roles": [{"bullets": ["x"]}]})
    reason = ValidationReason(exc)
    assert reason.field_path == "roles.0.bullets.0"

    async def refused(client, spec, messages, **kw):
        return GuardResult(ok=False, error=reason, quarantined=True)

    notes = ui_events.begin_import_notes()
    import kestrel.docs.imports as imports

    original = imports.run_prompt
    imports.run_prompt = refused
    try:
        prop = asyncio.run(_propose(_Fake()))
    finally:
        imports.run_prompt = original
    assert prop.error is not None
    assert notes["field_path"] == "roles.0.bullets.0"


def test_a_synthetic_name_inside_the_failing_path_is_other_in_the_log(file_log) -> None:
    import kestrel.docs.imports as imports
    from kestrel.web.pages import documents

    class Outer(BaseModel):
        roles: dict[str, int]

    reason = ValidationReason(_validation_error(Outer, {"roles": {NAME: "x"}}))
    assert reason.field_path == f"roles.{NAME}"

    async def refused(client, spec, messages, **kw):
        return GuardResult(ok=False, error=reason, quarantined=True)

    async def run() -> None:
        ui_events.reset_limiter()
        line = documents._ImportLog("propose")
        original = imports.run_prompt
        imports.run_prompt = refused
        try:
            prop = await _propose(_Fake())
        finally:
            imports.run_prompt = original
        assert prop.error is not None
        line.done("error", "schema_failed", {})

    asyncio.run(run())
    text = file_log.read_text(encoding="utf-8")
    row = [ln for ln in text.splitlines() if "diag_import_stage" in ln][0]
    assert '"field_path": "other"' in row
    assert NAME not in text and json.dumps(NAME) not in text
