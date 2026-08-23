"""Re-entrant execution engine for declarative workflows.

`advance` is the only entry point and it is safe to call from anywhere: a voice
session, a scheduled job, or the approval-resolution path. It walks the
definition from the first non-terminal step, executes what is runnable, and
returns as soon as it hits a pause or the end of the list. Steps that already
completed are never re-run, so a resume after a dropped call costs nothing and
repeats no side effects.

The invariants worth stating, because the demo depends on them:

* Procedure lives here, never in a prompt.
* A step is complete only once its verifier agrees; a 200 is not evidence.
* Pauses are first-class states, not exceptions.
* Every transition writes an audit row, so the execution trace is a record
  rather than a reconstruction.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.tables import WorkflowRun, WorkflowStepRun, utcnow
from app.services import approvals
from app.workflows.definitions import (
    StepContext,
    StepDefinition,
    StepFailure,
    StepOutcome,
    WorkflowDefinition,
    get_definition,
)

logger = logging.getLogger("auren.workflows")

TERMINAL_STEP_STATUSES = frozenset({"completed", "skipped", "failed", "compensated"})
PAUSED_STEP_STATUSES = frozenset({"awaiting_approval", "awaiting_external"})
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})

# Guards against a definition whose branches cycle. Generous enough that no
# honest workflow reaches it.
MAX_STEPS_PER_ADVANCE = 100

RESUME_JOB_TYPE = "resume_workflow"


def _as_utc(value: "datetime | None") -> "datetime | None":
    """SQLite hands back naive datetimes; comparisons must not depend on backend."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)



async def schedule_resume(
    session: AsyncSession, run: WorkflowRun, when: "datetime"
) -> None:
    """Queue a background wake-up for a parked run.

    Without this a run that parks on a retry backoff or an external wait sits
    until something else happens to call `advance`. Deduplicated per run so a
    step that parks repeatedly does not pile up jobs.
    """
    from app.models.tables import ScheduledJob

    existing = await session.scalar(
        select(ScheduledJob).where(
            ScheduledJob.workflow_run_id == run.id,
            ScheduledJob.job_type == RESUME_JOB_TYPE,
            ScheduledJob.status == "scheduled",
        )
    )
    if existing is not None:
        # Keep the earlier wake-up; it will re-park if it is still too soon.
        existing.run_at = min(_as_utc(existing.run_at) or when, when)
        return
    session.add(
        ScheduledJob(
            user_id=run.user_id,
            job_type=RESUME_JOB_TYPE,
            payload={"workflow_run_id": run.id, "message": run.goal},
            run_at=when,
            status="scheduled",
            workflow_run_id=run.id,
        )
    )


class WorkflowEngineError(Exception):
    """The run cannot be advanced at all (missing definition, corrupt state)."""


async def start_run(
    session: AsyncSession,
    *,
    user_id: str,
    definition_key: str,
    goal: str,
    initial_state: dict[str, Any] | None = None,
) -> WorkflowRun:
    """Create a run bound to a definition, with its step rows materialized."""
    definition = get_definition(definition_key)
    run = WorkflowRun(
        user_id=user_id,
        goal=goal,
        plan=[step.title for step in definition.steps],
        definition_key=definition.key,
        definition_version=definition.version,
        status="active",
        current_step=0,
        context=dict(initial_state or {}),
    )
    session.add(run)
    await session.flush()

    for index, step in enumerate(definition.steps):
        session.add(
            WorkflowStepRun(
                workflow_run_id=run.id,
                user_id=user_id,
                step_key=step.key,
                step_index=index,
                status="pending",
            )
        )
    await session.commit()
    await session.refresh(run)
    await approvals.record_audit(
        session,
        user_id=user_id,
        tool=f"workflow:{definition.key}",
        event_type="workflow_started",
        actor="system",
        summary=goal,
        details={"workflow_run_id": run.id, "version": definition.version},
    )
    return run


async def _load_step_rows(
    session: AsyncSession, run: WorkflowRun
) -> dict[str, WorkflowStepRun]:
    rows = (
        await session.scalars(
            select(WorkflowStepRun)
            .where(WorkflowStepRun.workflow_run_id == run.id)
            .order_by(WorkflowStepRun.step_index)
        )
    ).all()
    return {row.step_key: row for row in rows}


def _next_runnable(
    definition: WorkflowDefinition,
    rows: dict[str, WorkflowStepRun],
    *,
    start_index: int,
) -> StepDefinition | None:
    for step in definition.steps[start_index:]:
        row = rows.get(step.key)
        if row is None:
            return step
        if row.status in TERMINAL_STEP_STATUSES:
            continue
        return step
    return None


async def _record(
    session: AsyncSession,
    run: WorkflowRun,
    step: StepDefinition,
    *,
    event_type: str,
    summary: str | None,
    details: dict[str, Any] | None = None,
) -> None:
    await approvals.record_audit(
        session,
        user_id=run.user_id,
        tool=f"workflow:{run.definition_key}:{step.key}",
        event_type=event_type,
        actor="system",
        summary=summary,
        details={"workflow_run_id": run.id, "step": step.key, **(details or {})},
    )


async def _apply_failure(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    definition: WorkflowDefinition,
    step: StepDefinition,
    row: WorkflowStepRun,
    context: StepContext,
    error: Exception,
    retryable: bool,
) -> bool:
    """Record a failed attempt. Returns True when the run should keep going."""
    row.last_error = str(error)[:2000]

    if retryable and row.attempts < step.max_attempts:
        row.status = "pending"
        row.resume_at = utcnow() + timedelta(
            seconds=step.retry_backoff_seconds * row.attempts
        )
        await schedule_resume(session, run, row.resume_at)
        await session.commit()
        await _record(
            session,
            run,
            step,
            event_type="step_retry_scheduled",
            summary=str(error)[:500],
            details={"attempt": row.attempts, "resume_at": row.resume_at.isoformat()},
        )
        # Stop this pass; the scheduler re-enters once the backoff elapses.
        return False

    if step.on_failure == "compensate" and step.compensate is not None:
        try:
            await step.compensate(context)
            row.status = "compensated"
        except Exception:  # noqa: BLE001 - compensation must not mask the cause
            logger.exception("Compensation failed for step %s", step.key)
            row.status = "failed"
        run.status = "failed"
        run.result_summary = f"Step '{step.title}' failed: {error}"
        await session.commit()
        await _record(
            session, run, step, event_type="step_compensated", summary=str(error)[:500]
        )
        return False

    row.status = "failed"
    row.completed_at = utcnow()
    if step.on_failure == "continue":
        await session.commit()
        await _record(
            session,
            run,
            step,
            event_type="step_failed_continuing",
            summary=str(error)[:500],
        )
        return True

    run.status = "failed"
    run.result_summary = f"Step '{step.title}' failed: {error}"
    await session.commit()
    await _record(
        session, run, step, event_type="step_failed", summary=str(error)[:500]
    )
    return False


async def advance(
    session: AsyncSession,
    run: WorkflowRun,
    *,
    settings: Settings,
    http: httpx.AsyncClient,
) -> WorkflowRun:
    """Drive `run` as far as it will go, then return it.

    Returns when the run completes, fails, or parks on a pause. Calling it again
    on a parked run is harmless and is exactly how resume works.
    """
    if run.definition_key is None:
        raise WorkflowEngineError(
            f"Run {run.id} is not engine-driven; it has no definition_key."
        )
    definition = get_definition(run.definition_key)

    if run.status in TERMINAL_RUN_STATUSES:
        return run

    rows = await _load_step_rows(session, run)
    # A definition may have gained steps since the run started.
    for index, step in enumerate(definition.steps):
        if step.key not in rows:
            row = WorkflowStepRun(
                workflow_run_id=run.id,
                user_id=run.user_id,
                step_key=step.key,
                step_index=index,
                status="pending",
            )
            session.add(row)
            rows[step.key] = row
    await session.commit()

    start_index = 0
    for _ in range(MAX_STEPS_PER_ADVANCE):
        step = _next_runnable(definition, rows, start_index=start_index)
        if step is None:
            run.status = "completed"
            run.current_step = len(definition.steps)
            if not run.result_summary:
                run.result_summary = f"{definition.title} completed."
            run.awaiting_reason = None
            await session.commit()
            await approvals.record_audit(
                session,
                user_id=run.user_id,
                tool=f"workflow:{definition.key}",
                event_type="workflow_completed",
                actor="system",
                summary=run.result_summary,
                details={"workflow_run_id": run.id},
            )
            return run

        row = rows[step.key]
        state = dict(run.context or {})

        # A parked step stays parked until its awaited event lands.
        if row.status in PAUSED_STEP_STATUSES:
            resume_at = _as_utc(row.resume_at)
            if resume_at is not None and resume_at > utcnow():
                return run
            if row.status == "awaiting_approval":
                resolved = await _resolve_awaited_approval(session, row)
                if resolved is None:
                    return run
                approved, note = resolved
                # The step's own work finished when it proposed the approval;
                # re-running it here would propose a second one and loop. Either
                # decision therefore completes the step and moves on, with the
                # outcome left in state for later steps to branch on.
                row.status = "completed"
                row.summary = note
                row.completed_at = utcnow()
                merged = dict(state)
                merged["approval_declined"] = not approved
                merged["approval_note"] = note
                run.context = merged
                await session.commit()
                await _record(
                    session,
                    run,
                    step,
                    event_type="step_approved" if approved else "step_declined",
                    summary=note,
                )
                start_index = definition.index_of(step.key) + 1
                continue

        if row.status == "pending" and row.resume_at is not None:
            if (_as_utc(row.resume_at) or utcnow()) > utcnow():
                return run
            row.resume_at = None

        if step.skip_if is not None and step.skip_if(state):
            row.status = "skipped"
            row.completed_at = utcnow()
            await session.commit()
            await _record(
                session, run, step, event_type="step_skipped", summary=step.title
            )
            start_index = definition.index_of(step.key) + 1
            continue

        missing = [key for key in step.requires if key not in state]
        if missing:
            row.attempts += 1
            context = StepContext(
                user_id=run.user_id,
                settings=settings,
                http=http,
                session=session,
                run=run,
                step=row,
                state=state,
            )
            keep_going = await _apply_failure(
                session,
                run=run,
                definition=definition,
                step=step,
                row=row,
                context=context,
                error=StepFailure(
                    f"Missing required state: {', '.join(missing)}", retryable=False
                ),
                retryable=False,
            )
            if not keep_going:
                return run
            start_index = definition.index_of(step.key) + 1
            continue

        row.status = "running"
        row.attempts += 1
        if row.started_at is None:
            row.started_at = utcnow()
        run.current_step = row.step_index
        run.status = "running"
        await session.commit()
        await _record(
            session,
            run,
            step,
            event_type="step_started",
            summary=step.title,
            details={"attempt": row.attempts},
        )

        context = StepContext(
            user_id=run.user_id,
            settings=settings,
            http=http,
            session=session,
            run=run,
            step=row,
            state=state,
        )

        try:
            outcome = await step.run(context)
        except StepFailure as error:
            keep_going = await _apply_failure(
                session,
                run=run,
                definition=definition,
                step=step,
                row=row,
                context=context,
                error=error,
                retryable=error.retryable,
            )
            if not keep_going:
                return run
            start_index = definition.index_of(step.key) + 1
            continue
        except Exception as error:  # noqa: BLE001 - an unexpected bug is still a failure
            logger.exception("Step %s raised", step.key)
            keep_going = await _apply_failure(
                session,
                run=run,
                definition=definition,
                step=step,
                row=row,
                context=context,
                error=error,
                retryable=True,
            )
            if not keep_going:
                return run
            start_index = definition.index_of(step.key) + 1
            continue

        merged_state = {**state, **outcome.state_updates}

        if outcome.status in PAUSED_STEP_STATUSES:
            row.status = outcome.status
            row.summary = outcome.summary or step.title
            row.output = outcome.output or None
            row.pending_action_id = outcome.pending_action_id
            row.resume_at = outcome.resume_at
            run.context = merged_state
            run.status = (
                "awaiting_approval"
                if outcome.status == "awaiting_approval"
                else "awaiting_input"
            )
            run.awaiting_reason = outcome.awaiting_reason or outcome.summary or None
            if outcome.resume_at is not None:
                await schedule_resume(session, run, outcome.resume_at)
            await session.commit()
            await _record(
                session,
                run,
                step,
                event_type=f"step_{outcome.status}",
                summary=row.summary,
                details={"pending_action_id": outcome.pending_action_id},
            )
            return run

        if outcome.status == "failed":
            keep_going = await _apply_failure(
                session,
                run=run,
                definition=definition,
                step=step,
                row=row,
                context=context,
                error=StepFailure(outcome.summary or "Step reported failure."),
                retryable=True,
            )
            if not keep_going:
                return run
            start_index = definition.index_of(step.key) + 1
            continue

        # Verification is deliberately separate from execution: the handler says
        # what it did, the verifier says whether the world agrees.
        if step.verify is not None:
            verify_context = StepContext(
                user_id=run.user_id,
                settings=settings,
                http=http,
                session=session,
                run=run,
                step=row,
                state=merged_state,
            )
            try:
                verified = await step.verify(verify_context)
            except Exception as error:  # noqa: BLE001
                logger.exception("Verifier for step %s raised", step.key)
                verified = False
                verify_error: Exception = error
            else:
                verify_error = StepFailure(
                    f"Could not verify that '{step.title}' took effect."
                )
            if not verified:
                keep_going = await _apply_failure(
                    session,
                    run=run,
                    definition=definition,
                    step=step,
                    row=row,
                    context=verify_context,
                    error=verify_error,
                    retryable=True,
                )
                if not keep_going:
                    return run
                start_index = definition.index_of(step.key) + 1
                continue
            row.verified = True

        row.status = "completed"
        row.summary = outcome.summary or step.title
        row.output = outcome.output or None
        row.completed_at = utcnow()
        row.last_error = None
        row.resume_at = None
        run.context = merged_state
        run.awaiting_reason = None
        await session.commit()
        await _record(
            session,
            run,
            step,
            event_type="step_completed",
            summary=row.summary,
            details={"verified": row.verified},
        )

        if outcome.goto is not None:
            if not definition.has_step(outcome.goto):
                raise WorkflowEngineError(
                    f"Step '{step.key}' branched to unknown step '{outcome.goto}'."
                )
            start_index = definition.index_of(outcome.goto)
        else:
            start_index = definition.index_of(step.key) + 1

    raise WorkflowEngineError(
        f"Run {run.id} exceeded {MAX_STEPS_PER_ADVANCE} steps in one advance; "
        "check the definition for a branch cycle."
    )


async def _resolve_awaited_approval(
    session: AsyncSession, row: WorkflowStepRun
) -> tuple[bool, str] | None:
    """Inspect the approval a step is parked on.

    None means still pending. Otherwise (approved, note).
    """
    from app.models.tables import PendingAction

    if row.pending_action_id is None:
        return True, "No approval was required."
    action = await session.get(PendingAction, row.pending_action_id)
    if action is None:
        return False, "The approval request is no longer available."
    if action.status in {"pending", "executing"}:
        return None
    if action.status == "executed":
        return True, action.result_summary or "Approved."
    if action.status == "rejected":
        return False, action.result_summary or "Declined by the customer."
    if action.status == "expired":
        return False, "The approval request expired before a decision."
    return False, action.result_summary or f"Approval ended as {action.status}."


async def resume_run(
    session: AsyncSession,
    *,
    run_id: str,
    settings: Settings,
    http: httpx.AsyncClient,
) -> WorkflowRun | None:
    """Resume a parked run by id. Safe to call speculatively."""
    run = await session.get(WorkflowRun, run_id)
    if run is None or run.definition_key is None:
        return None
    if run.status in TERMINAL_RUN_STATUSES:
        return run
    return await advance(session, run, settings=settings, http=http)
