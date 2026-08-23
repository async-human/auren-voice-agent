"""Declarative workflow definitions.

The engine, not the language model, owns procedure. A workflow is an ordered
list of `StepDefinition`s declared in code; the model contributes only facts it
extracted, language it composed, and branch choices drawn from a closed set.
That split is what makes a run reproducible: replaying the same state through
the same definition produces the same sequence of side effects, and a step that
already succeeded is never re-executed after a resume.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.tables import WorkflowRun, WorkflowStepRun

StepStatus = Literal[
    "pending",
    "running",
    "awaiting_approval",
    "awaiting_external",
    "completed",
    "skipped",
    "failed",
    "compensated",
]


@dataclass
class StepContext:
    """Everything a step handler is allowed to see.

    `state` is a read-only snapshot of the run's accumulated context. Handlers
    return updates rather than mutating it, so every state change is attributable
    to the step that produced it.
    """

    user_id: str
    settings: Settings
    http: httpx.AsyncClient
    session: AsyncSession
    run: WorkflowRun
    step: WorkflowStepRun
    state: dict[str, Any]

    def get(self, key: str, default: Any = None) -> Any:
        return self.state.get(key, default)

    def require(self, key: str) -> Any:
        if key not in self.state:
            raise StepFailure(f"Workflow state is missing required key '{key}'.")
        return self.state[key]


class StepFailure(Exception):
    """A step failed in a way the engine should record and possibly retry."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class StepOutcome:
    """The result a step handler hands back to the engine.

    `awaiting_approval` and `awaiting_external` are pauses, not failures: the
    engine persists them and returns, leaving the run resumable by whichever
    caller observes the awaited event.
    """

    status: StepStatus = "completed"
    summary: str = ""
    state_updates: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)
    pending_action_id: str | None = None
    resume_at: datetime | None = None
    awaiting_reason: str | None = None
    # Jump target for declared branches. Must name a step in the same definition.
    goto: str | None = None

    @classmethod
    def ok(
        cls,
        summary: str = "",
        /,
        **state_updates: Any,
    ) -> StepOutcome:
        return cls(status="completed", summary=summary, state_updates=state_updates)


StepHandler = Callable[[StepContext], Awaitable[StepOutcome]]
# Verifiers re-read the world and answer "did that actually land?". Returning
# False is a step failure, which is the point: a 200 response is not evidence.
StepVerifier = Callable[[StepContext], Awaitable[bool]]
StepPredicate = Callable[[dict[str, Any]], bool]


@dataclass(frozen=True)
class StepDefinition:
    key: str
    title: str
    run: StepHandler
    # Checked after `run` succeeds. A false result fails the step and follows the
    # same retry policy, because an unverified write is worse than a loud failure.
    verify: StepVerifier | None = None
    requires: tuple[str, ...] = ()
    max_attempts: int = 3
    retry_backoff_seconds: int = 30
    # fail_run stops the workflow; continue records the failure and moves on;
    # compensate runs the compensating handler, then stops.
    on_failure: Literal["fail_run", "continue", "compensate"] = "fail_run"
    compensate: StepHandler | None = None
    skip_if: StepPredicate | None = None
    # Narration the voice agent may speak while this step runs.
    speak: str | None = None


@dataclass(frozen=True)
class WorkflowDefinition:
    key: str
    version: int
    title: str
    description: str
    steps: tuple[StepDefinition, ...]

    def __post_init__(self) -> None:
        keys = [step.key for step in self.steps]
        duplicates = {key for key in keys if keys.count(key) > 1}
        if duplicates:
            raise ValueError(
                f"Workflow '{self.key}' has duplicate step keys: {sorted(duplicates)}"
            )
        for step in self.steps:
            if step.on_failure == "compensate" and step.compensate is None:
                raise ValueError(
                    f"Step '{step.key}' declares on_failure=compensate "
                    "but provides no compensate handler."
                )

    def has_step(self, step_key: str) -> bool:
        return any(step.key == step_key for step in self.steps)

    def index_of(self, step_key: str) -> int:
        for index, step in enumerate(self.steps):
            if step.key == step_key:
                return index
        raise KeyError(f"Workflow '{self.key}' has no step '{step_key}'.")

    def step(self, step_key: str) -> StepDefinition:
        return self.steps[self.index_of(step_key)]


_REGISTRY: dict[str, WorkflowDefinition] = {}


def register(definition: WorkflowDefinition) -> WorkflowDefinition:
    existing = _REGISTRY.get(definition.key)
    if existing is not None and existing.version != definition.version:
        raise ValueError(
            f"Workflow '{definition.key}' is already registered at version "
            f"{existing.version}."
        )
    _REGISTRY[definition.key] = definition
    return definition


def get_definition(key: str) -> WorkflowDefinition:
    try:
        return _REGISTRY[key]
    except KeyError as error:
        raise KeyError(f"No workflow definition registered for '{key}'.") from error


def available_definitions() -> tuple[WorkflowDefinition, ...]:
    return tuple(_REGISTRY.values())
