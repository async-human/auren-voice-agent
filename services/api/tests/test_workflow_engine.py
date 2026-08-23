"""Deterministic workflow engine: progress, verification, failure, resume."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import create_engine, create_schema, create_session_factory
from app.models.tables import PendingAction, WorkflowRun, WorkflowStepRun, utcnow
from app.services import approvals
from app.workflows import definitions, engine
from app.workflows.definitions import (
    StepDefinition,
    StepFailure,
    StepOutcome,
    WorkflowDefinition,
)

USER = "test-user"


@pytest.fixture
async def session_factory(settings: Settings):
    db_engine = create_engine(settings)
    await create_schema(db_engine)
    yield create_session_factory(db_engine)
    await db_engine.dispose()


@pytest.fixture
async def http() -> httpx.AsyncClient:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))
    ) as client:
        yield client


@pytest.fixture(autouse=True)
def clean_registry():
    saved = dict(definitions._REGISTRY)
    yield
    definitions._REGISTRY.clear()
    definitions._REGISTRY.update(saved)


def _register(key: str, steps, version: int = 1) -> WorkflowDefinition:
    definitions._REGISTRY.pop(key, None)
    return definitions.register(
        WorkflowDefinition(
            key=key, version=version, title=key, description=key, steps=tuple(steps)
        )
    )


async def _advance(session_factory, settings, http, run_id: str) -> WorkflowRun:
    async with session_factory() as session:
        run = await session.get(WorkflowRun, run_id)
        return await engine.advance(session, run, settings=settings, http=http)


async def _steps(session_factory, run_id: str) -> dict[str, WorkflowStepRun]:
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(WorkflowStepRun).where(WorkflowStepRun.workflow_run_id == run_id)
            )
        ).all()
        return {row.step_key: row for row in rows}


async def test_runs_every_step_and_threads_state(session_factory, settings, http):
    calls: list[str] = []

    async def first(context):
        calls.append("first")
        return StepOutcome.ok("loaded", customer="Alex")

    async def second(context):
        calls.append("second")
        assert context.require("customer") == "Alex"
        return StepOutcome.ok("greeted", greeting=f"Hi {context.get('customer')}")

    _register("linear", [
        StepDefinition(key="first", title="First", run=first),
        StepDefinition(key="second", title="Second", run=second, requires=("customer",)),
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="linear", goal="test"
        )
    run = await _advance(session_factory, settings, http, run.id)

    assert calls == ["first", "second"]
    assert run.status == "completed"
    assert run.context["greeting"] == "Hi Alex"


async def test_completed_steps_are_not_re_run_on_reentry(session_factory, settings, http):
    counts = {"a": 0, "b": 0}

    async def step_a(context):
        counts["a"] += 1
        return StepOutcome.ok("a")

    async def step_b(context):
        counts["b"] += 1
        # Park so the run stays resumable rather than completing.
        return StepOutcome(status="awaiting_external", summary="waiting")

    _register("reentry", [
        StepDefinition(key="a", title="A", run=step_a),
        StepDefinition(key="b", title="B", run=step_b),
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="reentry", goal="test"
        )
    await _advance(session_factory, settings, http, run.id)
    await _advance(session_factory, settings, http, run.id)
    await _advance(session_factory, settings, http, run.id)

    assert counts["a"] == 1, "a completed once and must not run again"


async def test_failed_verification_fails_the_step(session_factory, settings, http):
    async def writes(context):
        return StepOutcome.ok("claimed success")

    async def verifier(context):
        return False

    _register("unverified", [
        StepDefinition(
            key="write",
            title="Write",
            run=writes,
            verify=verifier,
            max_attempts=1,
        )
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="unverified", goal="test"
        )
    run = await _advance(session_factory, settings, http, run.id)

    assert run.status == "failed"
    rows = await _steps(session_factory, run.id)
    assert rows["write"].status == "failed"
    assert not rows["write"].verified


async def test_retryable_failure_schedules_a_retry(session_factory, settings, http):
    attempts = {"n": 0}

    async def flaky(context):
        attempts["n"] += 1
        raise StepFailure("transient")

    _register("flaky", [
        StepDefinition(key="flaky", title="Flaky", run=flaky, max_attempts=3)
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="flaky", goal="test"
        )
    await _advance(session_factory, settings, http, run.id)

    rows = await _steps(session_factory, run.id)
    assert attempts["n"] == 1, "engine backs off rather than spinning"
    assert rows["flaky"].status == "pending"
    assert rows["flaky"].resume_at is not None


async def test_non_retryable_failure_stops_immediately(session_factory, settings, http):
    async def fatal(context):
        raise StepFailure("bad input", retryable=False)

    _register("fatal", [StepDefinition(key="fatal", title="Fatal", run=fatal)])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="fatal", goal="test"
        )
    run = await _advance(session_factory, settings, http, run.id)
    assert run.status == "failed"


async def test_on_failure_continue_keeps_the_run_moving(session_factory, settings, http):
    reached = {"after": False}

    async def optional(context):
        raise StepFailure("no matter", retryable=False)

    async def after(context):
        reached["after"] = True
        return StepOutcome.ok("done")

    _register("continue", [
        StepDefinition(
            key="optional", title="Optional", run=optional, on_failure="continue"
        ),
        StepDefinition(key="after", title="After", run=after),
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="continue", goal="test"
        )
    run = await _advance(session_factory, settings, http, run.id)

    assert reached["after"]
    assert run.status == "completed"


async def test_compensation_runs_then_stops(session_factory, settings, http):
    compensated = {"ran": False}

    async def booking(context):
        raise StepFailure("payment declined", retryable=False)

    async def undo(context):
        compensated["ran"] = True
        return StepOutcome.ok("undone")

    _register("compensating", [
        StepDefinition(
            key="book",
            title="Book",
            run=booking,
            on_failure="compensate",
            compensate=undo,
        )
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="compensating", goal="test"
        )
    run = await _advance(session_factory, settings, http, run.id)

    assert compensated["ran"]
    assert run.status == "failed"
    rows = await _steps(session_factory, run.id)
    assert rows["book"].status == "compensated"


async def test_skip_predicate_bypasses_a_step(session_factory, settings, http):
    ran = {"skipped_step": False}

    async def never(context):
        ran["skipped_step"] = True
        return StepOutcome.ok("ran")

    _register("skipping", [
        StepDefinition(
            key="maybe",
            title="Maybe",
            run=never,
            skip_if=lambda state: state.get("skip") is True,
        )
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session,
            user_id=USER,
            definition_key="skipping",
            goal="test",
            initial_state={"skip": True},
        )
    run = await _advance(session_factory, settings, http, run.id)

    assert not ran["skipped_step"]
    assert run.status == "completed"
    rows = await _steps(session_factory, run.id)
    assert rows["maybe"].status == "skipped"


async def test_goto_branches_forward(session_factory, settings, http):
    visited: list[str] = []

    async def start(context):
        visited.append("start")
        return StepOutcome(status="completed", summary="branch", goto="end")

    async def middle(context):
        visited.append("middle")
        return StepOutcome.ok("middle")

    async def end(context):
        visited.append("end")
        return StepOutcome.ok("end")

    _register("branching", [
        StepDefinition(key="start", title="Start", run=start),
        StepDefinition(key="middle", title="Middle", run=middle),
        StepDefinition(key="end", title="End", run=end),
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="branching", goal="test"
        )
    await _advance(session_factory, settings, http, run.id)

    assert visited == ["start", "end"]


async def test_missing_required_state_fails_the_step(session_factory, settings, http):
    async def needs(context):
        return StepOutcome.ok("never reached")

    _register("requires", [
        StepDefinition(key="needs", title="Needs", run=needs, requires=("absent",))
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="requires", goal="test"
        )
    run = await _advance(session_factory, settings, http, run.id)
    assert run.status == "failed"


# --- The interruption story: a call drops mid-approval and the run survives. ---


async def test_run_parks_on_approval_and_resumes_where_it_stopped(
    session_factory, settings, http
):
    executed: list[str] = []

    async def prepare(context):
        executed.append("prepare")
        return StepOutcome.ok("prepared", amount=340.5)

    async def request_approval(context):
        executed.append("request_approval")
        action = await approvals.propose_action(
            context.session,
            user_id=context.user_id,
            tool="charge",
            arguments={"amount": context.require("amount")},
            preview="Approve 340.50?",
            workflow_run_id=context.run.id,
        )
        return StepOutcome(
            status="awaiting_approval",
            summary="Waiting on the customer",
            pending_action_id=action.id,
            awaiting_reason="customer hung up before answering",
        )

    async def after_approval(context):
        executed.append("after_approval")
        return StepOutcome.ok("recorded")

    _register("approval", [
        StepDefinition(key="prepare", title="Prepare", run=prepare),
        StepDefinition(key="approve", title="Approve", run=request_approval),
        StepDefinition(key="record", title="Record", run=after_approval),
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="approval", goal="authorize work"
        )
    run = await _advance(session_factory, settings, http, run.id)

    assert run.status == "awaiting_approval"
    assert run.awaiting_reason == "customer hung up before answering"
    assert executed == ["prepare", "request_approval"]

    # The customer is gone. Re-entering must change nothing.
    run = await _advance(session_factory, settings, http, run.id)
    assert executed == ["prepare", "request_approval"]
    assert run.status == "awaiting_approval"

    # They call back and approve.
    rows = await _steps(session_factory, run.id)
    async with session_factory() as session:
        action = await session.get(PendingAction, rows["approve"].pending_action_id)
        await approvals.resolve_action(
            session, action, status="executed", actor="user", result_summary="Approved"
        )

    run = await _advance(session_factory, settings, http, run.id)

    assert run.status == "completed"
    # prepare never re-ran; only the remaining work happened.
    assert executed == ["prepare", "request_approval", "after_approval"]


async def test_declined_approval_records_the_decision_without_failing(
    session_factory, settings, http
):
    async def request_approval(context):
        action = await approvals.propose_action(
            context.session,
            user_id=context.user_id,
            tool="charge",
            arguments={},
            preview="Approve?",
            workflow_run_id=context.run.id,
        )
        return StepOutcome(
            status="awaiting_approval", pending_action_id=action.id, summary="waiting"
        )

    async def follow_up(context):
        return StepOutcome.ok("logged the decline")

    _register("declined", [
        StepDefinition(key="approve", title="Approve", run=request_approval),
        StepDefinition(key="follow_up", title="Follow up", run=follow_up),
    ])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="declined", goal="test"
        )
    run = await _advance(session_factory, settings, http, run.id)

    rows = await _steps(session_factory, run.id)
    async with session_factory() as session:
        action = await session.get(PendingAction, rows["approve"].pending_action_id)
        await approvals.resolve_action(
            session, action, status="rejected", actor="user", result_summary="No thanks"
        )

    run = await _advance(session_factory, settings, http, run.id)

    assert run.status == "completed"
    assert run.context["approval_declined"] is True
    assert run.context["approval_note"] == "No thanks"


async def test_awaiting_external_respects_resume_time(session_factory, settings, http):
    from datetime import timedelta

    calls = {"n": 0}

    async def waiter(context):
        calls["n"] += 1
        return StepOutcome(
            status="awaiting_external",
            summary="waiting for the parts desk",
            resume_at=utcnow() + timedelta(hours=1),
        )

    _register("waiting", [StepDefinition(key="wait", title="Wait", run=waiter)])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="waiting", goal="test"
        )
    await _advance(session_factory, settings, http, run.id)
    await _advance(session_factory, settings, http, run.id)

    assert calls["n"] == 1, "a future resume_at must not be re-entered early"


async def test_terminal_run_is_not_advanced_again(session_factory, settings, http):
    calls = {"n": 0}

    async def once(context):
        calls["n"] += 1
        return StepOutcome.ok("done")

    _register("terminal", [StepDefinition(key="once", title="Once", run=once)])

    async with session_factory() as session:
        run = await engine.start_run(
            session, user_id=USER, definition_key="terminal", goal="test"
        )
    await _advance(session_factory, settings, http, run.id)
    await _advance(session_factory, settings, http, run.id)
    assert calls["n"] == 1


async def test_definition_rejects_duplicate_step_keys():
    async def noop(context):
        return StepOutcome.ok()

    with pytest.raises(ValueError, match="duplicate step keys"):
        WorkflowDefinition(
            key="dupe",
            version=1,
            title="Dupe",
            description="",
            steps=(
                StepDefinition(key="same", title="A", run=noop),
                StepDefinition(key="same", title="B", run=noop),
            ),
        )


async def test_definition_requires_a_compensator_when_declared():
    async def noop(context):
        return StepOutcome.ok()

    with pytest.raises(ValueError, match="no compensate handler"):
        WorkflowDefinition(
            key="bad",
            version=1,
            title="Bad",
            description="",
            steps=(
                StepDefinition(
                    key="x", title="X", run=noop, on_failure="compensate"
                ),
            ),
        )
