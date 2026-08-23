"""Engine-driven workflow state.

Adds per-step durable state so a run can be resumed by any caller, plus the
definition pointer that tells the engine which step list drives a run.

Revision ID: 0010
Revises: 0009
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())

    if "workflow_step_runs" not in existing:
        op.create_table(
            "workflow_step_runs",
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("workflow_run_id", sa.String(length=32), nullable=False),
            sa.Column("user_id", sa.String(length=128), nullable=False),
            sa.Column("step_key", sa.String(length=64), nullable=False),
            sa.Column("step_index", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("output", sa.JSON(), nullable=True),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("pending_action_id", sa.String(length=32), nullable=True),
            sa.Column("resume_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("verified", sa.Boolean(), nullable=False),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_workflow_step_runs_workflow_run_id",
            "workflow_step_runs",
            ["workflow_run_id"],
        )
        op.create_index(
            "ix_workflow_step_runs_user_id", "workflow_step_runs", ["user_id"]
        )
        op.create_index(
            "ix_workflow_step_runs_run_key",
            "workflow_step_runs",
            ["workflow_run_id", "step_key"],
            unique=True,
        )
        op.create_index(
            "ix_workflow_step_runs_run_status",
            "workflow_step_runs",
            ["workflow_run_id", "status"],
        )

    columns = {column["name"] for column in inspector.get_columns("workflow_runs")}
    with op.batch_alter_table("workflow_runs") as batch:
        if "definition_key" not in columns:
            batch.add_column(
                sa.Column("definition_key", sa.String(length=64), nullable=True)
            )
        if "definition_version" not in columns:
            batch.add_column(sa.Column("definition_version", sa.Integer(), nullable=True))
        if "awaiting_reason" not in columns:
            batch.add_column(sa.Column("awaiting_reason", sa.Text(), nullable=True))

    indexes = {index["name"] for index in inspector.get_indexes("workflow_runs")}
    if "ix_workflow_runs_definition_key" not in indexes:
        op.create_index(
            "ix_workflow_runs_definition_key", "workflow_runs", ["definition_key"]
        )


def downgrade() -> None:
    op.drop_index("ix_workflow_runs_definition_key", table_name="workflow_runs")
    with op.batch_alter_table("workflow_runs") as batch:
        batch.drop_column("awaiting_reason")
        batch.drop_column("definition_version")
        batch.drop_column("definition_key")
    op.drop_index("ix_workflow_step_runs_run_status", table_name="workflow_step_runs")
    op.drop_index("ix_workflow_step_runs_run_key", table_name="workflow_step_runs")
    op.drop_index("ix_workflow_step_runs_user_id", table_name="workflow_step_runs")
    op.drop_index(
        "ix_workflow_step_runs_workflow_run_id", table_name="workflow_step_runs"
    )
    op.drop_table("workflow_step_runs")
