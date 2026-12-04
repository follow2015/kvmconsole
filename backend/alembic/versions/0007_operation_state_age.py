"""Time-in-state for operations plus system visibility of NEEDS_RECONCILE; frozen DDL."""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

STATEMENTS = (
    """ALTER TABLE t_operation ADD COLUMN state_changed_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL""",
    """CREATE FUNCTION kvm_touch_operation_state() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN NEW.state_changed_at = clock_timestamp(); RETURN NEW; END $$""",
    """CREATE TRIGGER touch_operation_state BEFORE UPDATE ON t_operation FOR EACH ROW WHEN (OLD.state IS DISTINCT FROM NEW.state) EXECUTE FUNCTION kvm_touch_operation_state()""",
    """CREATE POLICY system_stuck ON t_operation FOR SELECT TO kvm_system USING (state = 'NEEDS_RECONCILE')""",
)


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade():
    op.execute("DROP POLICY system_stuck ON t_operation")
    op.execute("DROP TRIGGER touch_operation_state ON t_operation")
    op.execute("DROP FUNCTION kvm_touch_operation_state()")
    op.drop_column("t_operation", "state_changed_at")
