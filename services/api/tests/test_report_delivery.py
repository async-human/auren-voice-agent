"""The report-delivery workflow: ordering guarantees that used to be prompt text."""

from __future__ import annotations

import httpx
import pytest

from app.config import Settings
from app.db import create_engine, create_schema, create_session_factory
from app.models.tables import PendingAction, ScheduledJob, WorkflowRun
from app.services import approvals
from app.tools.base import ToolResult
from app.workflows import engine, report_delivery
from sqlalchemy import select

USER = "test-user"
# Artifact ids are validated as 32-character lowercase hex.
ARTIFACT_ID = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"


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


@pytest.fixture
def fake_tools(monkeypatch):
    """Stand in for the network-backed tools, recording call order."""
    calls: list[str] = []

    async def fake_search(context, args):
        calls.append(f"search:{args.query}")
        return ToolResult(summary=f"Found things about {args.query}", data={"hits": []})

    async def fake_create_document(context, args):
        calls.append("create_document")
        return ToolResult(
            summary="Created report.docx",
            data={"artifact": {"id": ARTIFACT_ID, "filename": "report.docx"}},
        )

    async def fake_list_artifacts(context, args):
        return ToolResult(summary="", data={"artifacts": [{"id": ARTIFACT_ID}]})

    async def fake_draft(context, args):
        calls.append(f"draft:{','.join(args.artifact_ids)}")
        action = await approvals.propose_action(
            context.session,
            user_id=context.user_id,
            tool="send_email",
            arguments={"to": args.to},
            preview=f"To {args.to}",
        )
        return ToolResult(
            summary="Draft ready", data={"action_id": action.id, "draft_id": "d-1"}
        )

    monkeypatch.setattr(report_delivery.web_search, "search_web", fake_search)
    monkeypatch.setattr(
        report_delivery.artifact_tools, "create_document", fake_create_document
    )
    monkeypatch.setattr(
        report_delivery.artifact_tools, "list_artifacts", fake_list_artifacts
    )
    monkeypatch.setattr(report_delivery.email_tools, "draft_email", fake_draft)
    return calls


def _state(**overrides):
    base = {
        "report_title": "Q3 Summary",
        "report_markdown": "# Q3\nIt went well.",
        "recipient": "alex@example.com",
        "email_subject": "Q3 Summary",
        "email_body": "Attached.",
        "queries": ["q3 market data"],
        "reply_check_hours": 48,
    }
    base.update(overrides)
    return base


async def _start(session_factory, settings, http, **overrides):
    async with session_factory() as session:
        run = await engine.start_run(
            session,
            user_id=USER,
            definition_key="report_delivery",
            goal="deliver report",
            initial_state=_state(**overrides),
        )
        return await engine.advance(session, run, settings=settings, http=http)


async def test_stops_at_approval_before_anything_is_sent(
    session_factory, settings, http, fake_tools
):
    run = await _start(session_factory, settings, http)

    assert run.status == "awaiting_approval"
    # The document exists and is attached before approval is even requested.
    assert fake_tools == [
        "search:q3 market data",
        "create_document",
        f"draft:{ARTIFACT_ID}",
    ]


async def test_approval_completes_the_run_and_schedules_a_reply_check(
    session_factory, settings, http, fake_tools
):
    run = await _start(session_factory, settings, http)

    async with session_factory() as session:
        action = await session.scalar(select(PendingAction))
        await approvals.resolve_action(
            session, action, status="executed", actor="user", result_summary="Sent"
        )

    async with session_factory() as session:
        run = await session.get(WorkflowRun, run.id)
        run = await engine.advance(session, run, settings=settings, http=http)

    assert run.status == "completed"

    async with session_factory() as session:
        jobs = (
            await session.scalars(
                select(ScheduledJob).where(ScheduledJob.job_type == "email_reply_check")
            )
        ).all()
    assert len(jobs) == 1
    assert jobs[0].payload["query"] == "from:alex@example.com"


async def test_decline_skips_the_reply_check(
    session_factory, settings, http, fake_tools
):
    run = await _start(session_factory, settings, http)

    async with session_factory() as session:
        action = await session.scalar(select(PendingAction))
        await approvals.resolve_action(
            session, action, status="rejected", actor="user", result_summary="No"
        )

    async with session_factory() as session:
        run = await session.get(WorkflowRun, run.id)
        run = await engine.advance(session, run, settings=settings, http=http)

    assert run.status == "completed"
    assert run.context["approval_declined"] is True

    async with session_factory() as session:
        jobs = (
            await session.scalars(
                select(ScheduledJob).where(ScheduledJob.job_type == "email_reply_check")
            )
        ).all()
    assert jobs == [], "nothing was sent, so there is no reply to watch for"


async def test_missing_report_body_fails_before_any_email_work(
    session_factory, settings, http, fake_tools
):
    run = await _start(session_factory, settings, http, report_markdown="   ")

    assert run.status == "failed"
    assert not any(call.startswith("draft:") for call in fake_tools)


async def test_research_is_optional(session_factory, settings, http, fake_tools):
    run = await _start(session_factory, settings, http, queries=[])

    assert run.status == "awaiting_approval"
    assert not any(call.startswith("search:") for call in fake_tools)
