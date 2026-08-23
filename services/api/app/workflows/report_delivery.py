"""Research a topic, produce a document, and deliver it for approval.

This procedure used to live in TOOL_INSTRUCTIONS as prose the model was asked
to follow — plan the workflow, run searches in parallel, synthesize only after
results arrive, never claim a file exists before the tool returns an id, attach
that exact id to the draft, send only after approval, then check for a reply.
Each of those was a probabilistic instruction, and chaining ten of them is how a
live demo drops the fourth one.

Here the order is structural. The model still writes the report and the covering
note; it no longer remembers the sequence, and the send cannot happen before the
approval because no code path reaches it first.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from app.models.tables import ScheduledJob, utcnow
from app.tools import artifacts as artifact_tools
from app.tools import email_tools, web_search
from app.tools.base import ToolContext, ToolError
from app.workflows.definitions import (
    StepContext,
    StepDefinition,
    StepFailure,
    StepOutcome,
    WorkflowDefinition,
    register,
)

MAX_QUERIES = 4


def _tool_context(context: StepContext) -> ToolContext:
    return ToolContext(
        user_id=context.user_id,
        settings=context.settings,
        http=context.http,
        session=context.session,
    )


async def gather_research(context: StepContext) -> StepOutcome:
    """Run the requested searches concurrently and keep every hit."""
    queries = [str(query) for query in context.get("queries") or [] if str(query).strip()]
    if not queries:
        return StepOutcome.ok("No research requested.", research=[])

    tool_context = _tool_context(context)
    results = await asyncio.gather(
        *(
            web_search.search_web(
                tool_context, web_search.WebSearchArgs(query=query, max_results=4)
            )
            for query in queries[:MAX_QUERIES]
        ),
        return_exceptions=True,
    )

    findings: list[dict[str, object]] = []
    failures: list[str] = []
    for query, result in zip(queries, results):
        if isinstance(result, Exception):
            failures.append(f"{query}: {result}")
            continue
        findings.append({"query": query, "summary": result.summary, **(result.data or {})})

    if not findings:
        raise StepFailure(f"Every search failed ({'; '.join(failures)}).")
    return StepOutcome.ok(
        f"Gathered {len(findings)} of {len(queries)} research threads.",
        research=findings,
        research_failures=failures,
    )


async def build_document(context: StepContext) -> StepOutcome:
    """Turn the composed report into a real artifact and keep its id."""
    body = str(context.require("report_markdown")).strip()
    if not body:
        raise StepFailure("The report body is empty.", retryable=False)

    result = await artifact_tools.create_document(
        _tool_context(context),
        artifact_tools.CreateDocumentArgs(
            title=str(context.require("report_title")),
            content=body,
            format=str(context.get("report_format") or "docx"),
        ),
    )
    artifact = (result.data or {}).get("artifact") or {}
    artifact_id = artifact.get("id")
    if not artifact_id:
        # Never let a later step attach a file that does not exist.
        raise StepFailure("Document creation returned no artifact id.")
    return StepOutcome.ok(result.summary, artifact_id=artifact_id)


async def verify_document(context: StepContext) -> bool:
    artifact_id = context.get("artifact_id")
    if not artifact_id:
        return False
    result = await artifact_tools.list_artifacts(
        _tool_context(context), artifact_tools.ListArtifactsArgs()
    )
    known = {
        str(item.get("id"))
        for item in (result.data or {}).get("artifacts") or []
        if isinstance(item, dict)
    }
    return str(artifact_id) in known


async def draft_and_request_approval(context: StepContext) -> StepOutcome:
    """Create the Gmail draft. Its pending action is what the run waits on."""
    tool_context = _tool_context(context)
    try:
        result = await email_tools.draft_email(
            tool_context,
            email_tools.DraftEmailArgs(
                to=str(context.require("recipient")),
                subject=str(context.require("email_subject")),
                body=str(context.require("email_body")),
                artifact_ids=[str(context.require("artifact_id"))],
            ),
        )
    except ToolError as error:
        raise StepFailure(str(error)) from error

    data = result.data or {}
    pending_action_id = data.get("action_id")
    if not pending_action_id:
        raise StepFailure("The draft produced no approval to wait on.")
    return StepOutcome(
        status="awaiting_approval",
        summary=result.summary,
        pending_action_id=str(pending_action_id),
        awaiting_reason="Waiting for you to approve the draft before it sends.",
        state_updates={"draft_id": data.get("draft_id")},
        output={"draft_id": data.get("draft_id")},
    )


async def schedule_reply_check(context: StepContext) -> StepOutcome:
    """Watch for a reply after the send, without ever answering on its own."""
    recipient = str(context.get("recipient") or "").strip()
    delay_hours = int(context.get("reply_check_hours") or 48)
    job = ScheduledJob(
        user_id=context.user_id,
        job_type="email_reply_check",
        payload={
            "message": f"Check whether {recipient or 'they'} replied.",
            "query": f"from:{recipient}" if recipient else "in:inbox is:unread",
        },
        run_at=utcnow() + timedelta(hours=delay_hours),
        status="scheduled",
        workflow_run_id=context.run.id,
    )
    context.session.add(job)
    await context.session.commit()
    return StepOutcome.ok(
        f"I'll check for a reply in {delay_hours} hours.", reply_check_job_id=job.id
    )


async def record_decline(context: StepContext) -> StepOutcome:
    note = str(context.get("approval_note") or "You declined the draft.")
    return StepOutcome.ok(f"Left the draft unsent. {note}")


DEFINITION = register(
    WorkflowDefinition(
        key="report_delivery",
        version=1,
        title="Research, write, and deliver a report",
        description=(
            "Gathers research, produces a document artifact, drafts a covering "
            "email with it attached, and sends only after explicit approval."
        ),
        steps=(
            StepDefinition(
                key="research",
                title="Gather research",
                run=gather_research,
                speak="Let me pull the research together.",
                max_attempts=2,
            ),
            StepDefinition(
                key="document",
                title="Write the document",
                run=build_document,
                verify=verify_document,
                requires=("report_title", "report_markdown"),
                speak="Writing that up now.",
            ),
            StepDefinition(
                key="draft",
                title="Draft the email for approval",
                run=draft_and_request_approval,
                requires=("recipient", "email_subject", "email_body", "artifact_id"),
                speak="Drafting the email.",
            ),
            StepDefinition(
                key="declined",
                title="Record that the draft was declined",
                run=record_decline,
                skip_if=lambda state: not state.get("approval_declined"),
            ),
            StepDefinition(
                key="reply_check",
                title="Schedule a reply check",
                run=schedule_reply_check,
                # Nothing to watch for when the mail never went out.
                skip_if=lambda state: bool(state.get("approval_declined")),
                on_failure="continue",
            ),
        ),
    )
)
