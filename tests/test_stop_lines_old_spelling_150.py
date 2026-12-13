"""Stop rows stored in the earlier "hosted" spelling read like their "online" twins (#150).

Unreleased builds stored the seven stop lines with a "hosted" first word. Each is recognized by
an exact lookup of its whole sentence, never written again, and never shown raw."""

from __future__ import annotations

import ast
import asyncio
from importlib import resources
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import errors, paths
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, make_async_engine, reset_engine
from kestrel.db.models import Quarantine
from kestrel.errors import SendStop, refusal_shown, refused_send_words, stop_of
from kestrel.pipeline._shared import rescore_failure_prefix
from kestrel.services.backup import create_backup, restore_backup
from kestrel.web import retry_groups
from kestrel.web.fit import failure_words
from kestrel.web.retry_words import not_sent, plain_reason, recorded_words
from kestrel.web.unscored import stopped_words

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

NEW = "online send stopped: "
OLD = "hosted send stopped: "
# The spec's seven remainders, spelled out so a changed product table cannot move the test.
STOPS = (
    ("confidential mode was turned on before any request of this call was sent",
     errors.STOP_TURNED_ON, False),
    ("confidential mode was turned on after a request of this call was sent",
     errors.STOP_TURNED_ON, True),
    ("the marked employer changed before any request of this call was sent",
     errors.STOP_EMPLOYER_CHANGED, False),
    ("the marked employer changed after a request of this call was sent",
     errors.STOP_EMPLOYER_CHANGED, True),
    ("the privacy setting could not be read before any request of this call was sent",
     errors.STOP_UNREADABLE, False),
    ("the privacy setting could not be read after a request of this call was sent",
     errors.STOP_UNREADABLE, True),
    ("the send plan refused a later request after a request of this call was sent",
     errors.STOP_PLAN_REFUSED, True),
)
RESTS = [rest for rest, _kind, _sent in STOPS]
READERS = (stop_of, refused_send_words, plain_reason, not_sent, recorded_words, failure_words,
           stopped_words)


def _read(stored: str) -> dict:
    return {reader.__name__: reader(stored) for reader in READERS}


def _wrapped(line: str) -> dict[str, str]:
    """Every envelope Kestrel writes around a stored line (R3)."""
    return {
        "dead task": errors.DEAD_TASK_MARK + line,
        "score again and dead task": rescore_failure_prefix(7) + errors.DEAD_TASK_MARK + line,
        "score again": rescore_failure_prefix(7) + line,
        "kind tail": line + errors.KIND_MARK + "unreadable",
        "code tail": line + errors.CODE_MARK + "E-INVENTED",
        "detail tail": line + errors.DETAIL_MARK + "invented detail",
        "tier 2 prefix": "t2 quarantine: " + line,
        "research prefix": "Research failed: " + line,
        "trailing whitespace": line + " \n",
    }


@pytest.mark.parametrize(("rest", "kind", "sent"), STOPS)
def test_an_old_line_reads_exactly_like_its_twin(rest, kind, sent):
    assert stop_of(OLD + rest) == SendStop(kind, sent)
    got = _read(OLD + rest)
    assert got == _read(NEW + rest)
    assert not_sent(OLD + rest) is (not sent)
    assert "hosted" not in got["recorded_words"].lower()


@pytest.mark.parametrize("rest", RESTS)
def test_a_wrapped_old_line_reads_like_its_wrapped_twin(rest):
    old, new = _wrapped(OLD + rest), _wrapped(NEW + rest)
    assert {n: _read(s) for n, s in old.items()} == {n: _read(s) for n, s in new.items()}
    assert [n for n, s in old.items() if stop_of(s) is None] == []
    shown = refusal_shown("Research failed: " + OLD + rest, failed=True)
    assert shown == refusal_shown("Research failed: " + NEW + rest, failed=True)
    assert "hosted" not in shown.lower()


def test_the_old_plan_refused_line_never_says_the_model_was_unreachable():
    assert stopped_words(OLD + RESTS[6]) != "Kestrel could not reach the model."


def test_new_rows_are_only_ever_written_in_the_online_spelling():
    lines = [SendStop(kind, sent).line for _rest, kind, sent in STOPS]
    assert lines == [NEW + rest for rest in RESTS]
    assert len(errors._STOP_LINES) == len(STOPS)


@pytest.mark.parametrize("stored", [
    "Hosted send stopped: " + RESTS[3],
    "Online send stopped: " + RESTS[3],
    OLD + RESTS[3] + " extra",
    NEW + RESTS[3] + " extra",
    OLD + RESTS[3][:-1],
    NEW + RESTS[3][:-1],
    OLD + "an invented remainder",
    OLD,
    OLD.strip(),
    NEW,
    "the provider declined this request: " + OLD + RESTS[0],
])
def test_a_line_that_is_not_exactly_in_the_table_is_an_ordinary_failure(stored):
    assert stop_of(stored) is None
    assert not_sent(stored) is False


def test_the_old_spelling_is_written_down_in_one_place():
    root = Path(str(resources.files("kestrel")))
    found = [
        path.relative_to(root).as_posix()
        for path in sorted(root.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and "hosted send stopped" in node.value
    ]
    assert found == ["errors.py"]


# --------------------------------------------------------------------------- mixed db, restore
PRIOR = (f"{errors.HOSTED_REFUSAL} (the marked employer changed after the send plan was made)"
         "; a request of this call had already been sent")
STORED = [*(OLD + rest for rest in RESTS), *(NEW + rest for rest in RESTS), PRIOR]


async def _with_session(work):
    engine = make_async_engine(paths.db_path())
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            return await work(session)
    finally:
        await engine.dispose()
        forget_engine()


def _fresh_db() -> None:
    asyncio.run(reset_engine())
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)
    migrate.run_migrations()


async def _seed(session) -> None:
    session.add_all([Quarantine(tier=2, error=stored, attempts=1) for stored in STORED])
    await session.commit()


async def _views(session) -> list[tuple]:
    from kestrel.web.pages.runs_detail import _quarantine_rows

    rows = await _quarantine_rows(session, resolved_cap=0)
    views = [retry_groups.view(r) for r in sorted(rows, key=lambda r: r["q"].id)]
    return [(v["q"].error, v["recorded"], v["reason"], v["not_sent"]) for v in views]


def test_a_restored_mixed_database_keeps_each_row_and_reads_it_by_its_own_line(tmp_path):
    _fresh_db()
    asyncio.run(_with_session(_seed))
    archive = create_backup(tmp_path)
    _fresh_db()

    restore_backup(archive)
    got = asyncio.run(_with_session(_views))

    assert [row[0] for row in got] == STORED  # byte for byte: nothing rewritten
    old, new, prior = got[:7], got[7:14], got[14]
    assert [row[1:] for row in old] == [row[1:] for row in new]
    assert [row[3] for row in old] == [not sent for _rest, _kind, sent in STOPS]
    assert prior[1:] == new[3][1:]


# ------------------------------------------- R2: every refusal_of and stop_of caller, each pair
def _result(line: str, *, sent: bool = True) -> SimpleNamespace:
    """A guard or transmit result that carries only the stored line (no typed stop)."""
    return SimpleNamespace(stop=None, error=line, sent=sent, quarantined=False)


def _callers(line: str) -> dict:
    """What every direct caller of refusal_of and stop_of decides or shows for one stored line."""
    from kestrel.docs.assess import failure_error
    from kestrel.llm.seal import SealRefused
    from kestrel.web.pages.documents import refusal_words
    from kestrel.web.pages.role import _refusal_sentence, _unusable_answer_message
    from kestrel.web.retry_words import is_held

    return {
        "refused_send_words": refused_send_words(line),
        "seal stop after a send": SealRefused(line, "invented why").stop(True),
        "seal stop before a send": SealRefused(line, "invented why").stop(False),
        "fit failure_words": failure_words(line),
        "documents refusal_words": refusal_words(line),
        "escalate and role stop_of(result)": stop_of(_result(line)),
        "assess failure_error": failure_error(_result(line)),
        "role unusable answer": _unusable_answer_message(_result(line)),
        "role refusal sentence": _refusal_sentence(line),
        "role refusal sentence from a result": _refusal_sentence(line, _result(line)),
        "retry is_held": is_held(line),
        "retry plain_reason": plain_reason(line),
        "retry not_sent": not_sent(line),
    }


@pytest.mark.parametrize("rest", RESTS)
def test_refusal_of_knows_both_spellings_and_keeps_the_stored_line(rest):
    for line in (OLD + rest, NEW + rest):
        assert errors.refusal_of(line) == line  # never rewritten to the other spelling
        for name, stored in _wrapped(line).items():
            assert errors.refusal_of(stored) == line, name


@pytest.mark.parametrize(("rest", "kind", "sent"), STOPS)
def test_every_caller_reads_an_old_line_like_its_twin(rest, kind, sent):
    for name, stored in _wrapped(OLD + rest).items():
        assert _callers(stored) == _callers(_wrapped(NEW + rest)[name]), name
    got = _callers(OLD + rest)
    assert got == _callers(NEW + rest)
    assert got["escalate and role stop_of(result)"] == SendStop(kind, sent)
    assert got["seal stop after a send"] == SendStop(errors.STOP_PLAN_REFUSED, True)
    assert got["retry is_held"] is False
    assert got["retry not_sent"] is (not sent)
    shown = [v for v in got.values() if isinstance(v, str)]
    assert [v for v in shown if "hosted" in v.lower()] == []


@pytest.mark.parametrize("rest", RESTS)
def test_a_successful_research_text_is_kept_verbatim(rest):
    for line in (OLD + rest, NEW + rest):
        for text in ("Research failed: " + line, line, "An invented summary that quotes " + line):
            assert refusal_shown(text, failed=False) == text
