"""Enforce enrollment/mastery uniqueness without rewriting historical events."""

from alembic import op
import sqlalchemy as sa

revision = "d87a9c2f61e4"
down_revision = "bd4e72f19a31"
branch_labels = None
depends_on = None

CONSTRAINTS = (
    ("enrollments", "uq_enrollment_student_course", ("student_id", "course_id")),
    ("student_knowledge_mastery", "uq_mastery_student_knowledge", ("student_id", "knowledge_unit_id")),
)


def upgrade():
    db = op.get_bind()
    # PostgreSQL transactional DDL protects the audit and constraint creation
    # against new duplicates. Never merge counts or average historical EMA.
    if db.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
        op.execute("LOCK TABLE enrollments, student_knowledge_mastery IN ACCESS EXCLUSIVE MODE")
    for table, _, columns in CONSTRAINTS:
        keys = ", ".join(columns)
        if db.dialect.name == "postgresql":
            # Emit the guard itself in --sql mode too: the deployment DB, not
            # the machine generating SQL, must audit the locked historical rows.
            op.execute(f"""DO $$
DECLARE duplicate_groups bigint;
BEGIN
    SELECT COUNT(*) INTO duplicate_groups FROM (
        SELECT {keys} FROM {table} GROUP BY {keys} HAVING COUNT(*) > 1
    ) duplicates;
    IF duplicate_groups > 0 THEN
        RAISE EXCEPTION USING MESSAGE = 'Cannot enforce {table} uniqueness: '
            || duplicate_groups || ' duplicate group(s). Preserve and audit existing rows before retrying.';
    END IF;
END $$;""")
            continue
        groups = db.scalar(
            sa.text(f"SELECT COUNT(*) FROM (SELECT {keys} FROM {table} GROUP BY {keys} HAVING COUNT(*) > 1) duplicates")
        )
        if groups:
            raise RuntimeError(
                f"Cannot enforce {table} uniqueness: {groups} duplicate group(s). Preserve and audit existing rows before retrying."
            )
    for table, name, columns in CONSTRAINTS:
        if db.dialect.name == "sqlite":
            with op.batch_alter_table(table) as batch:
                batch.create_unique_constraint(name, list(columns))
        else:
            op.create_unique_constraint(name, table, list(columns))


def downgrade():
    for table, name, _ in reversed(CONSTRAINTS):
        if op.get_bind().dialect.name == "sqlite":
            with op.batch_alter_table(table) as batch:
                batch.drop_constraint(name, type_="unique")
        else:
            op.drop_constraint(name, table, type_="unique")
