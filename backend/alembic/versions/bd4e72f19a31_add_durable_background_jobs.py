"""Add durable job intents, notification reservations, and fenced leases."""

from alembic import op
import sqlalchemy as sa

revision = "bd4e72f19a31"
down_revision = "9c4f6e2a1b7d"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "background_jobs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("course_id", sa.Integer(), nullable=True),
        sa.Column("target_id", sa.Integer(), nullable=True),
        sa.Column("state", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("object_key", sa.String(1024), nullable=True),
        sa.Column("bucket", sa.String(200), nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("notify_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("run_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("notification_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("lease_token", sa.String(36), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retry_of", sa.String(36), nullable=True),
        sa.Column("last_error_code", sa.String(80), nullable=True),
        sa.Column("last_notify_error_code", sa.String(80), nullable=True),
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "state IN ('queued','running','succeeded','failed','cancelled')", name="ck_background_job_state"
        ),
        sa.CheckConstraint(
            "kind IN ('submission_grade','resource_embedding','object_delete')", name="ck_background_job_kind"
        ),
        sa.CheckConstraint(
            "run_attempts BETWEEN 0 AND max_attempts AND notification_attempts >= 0 AND max_attempts BETWEEN 1 AND 10",
            name="ck_background_job_attempts",
        ),
        sa.CheckConstraint(
            "(kind = 'object_delete' AND target_id IS NULL AND bucket IS NOT NULL AND object_key IS NOT NULL) OR (kind <> 'object_delete' AND course_id IS NOT NULL AND target_id IS NOT NULL)",
            name="ck_background_job_target",
        ),
        sa.CheckConstraint(
            "(state = 'running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'running' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_background_job_lease",
        ),
    )
    op.create_index(
        "uq_background_job_active_target",
        "background_jobs",
        ["kind", "target_id"],
        unique=True,
        postgresql_where=sa.text("state IN ('queued','running') AND target_id IS NOT NULL"),
        sqlite_where=sa.text("state IN ('queued','running') AND target_id IS NOT NULL"),
    )
    op.create_index(
        "uq_background_job_active_object",
        "background_jobs",
        ["bucket", "object_key"],
        unique=True,
        postgresql_where=sa.text("kind = 'object_delete' AND state IN ('queued','running')"),
        sqlite_where=sa.text("kind = 'object_delete' AND state IN ('queued','running')"),
    )
    op.create_index("ix_background_job_dispatch", "background_jobs", ["state", "notify_after", "available_at"])
    op.create_index("ix_background_job_lease", "background_jobs", ["state", "lease_until"])


def downgrade():
    op.drop_table("background_jobs")
