"""Instance lifecycle, placement reservations and a per-node allocation ledger; frozen DDL."""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

STATEMENTS = (
    """ALTER TABLE t_instance ADD COLUMN lifecycle VARCHAR(16) DEFAULT 'ACTIVE' NOT NULL""",
    """ALTER TABLE t_instance ADD CONSTRAINT ck_t_instance_lifecycle CHECK (lifecycle IN ('PENDING', 'ACTIVE', 'DELETING', 'DELETED'))""",
    """ALTER TABLE t_instance_placement ADD COLUMN reserved JSONB DEFAULT '{}' NOT NULL""",
    """CREATE TABLE t_node_allocation (
	node_id UUID NOT NULL, 
	vcpu_used INTEGER DEFAULT 0 NOT NULL, 
	memory_mb_used BIGINT DEFAULT 0 NOT NULL, 
	disk_gb_used BIGINT DEFAULT 0 NOT NULL, 
	CONSTRAINT pk_t_node_allocation PRIMARY KEY (node_id), 
	CONSTRAINT fk_t_node_allocation_node_id_t_node FOREIGN KEY(node_id) REFERENCES t_node (id), 
	CONSTRAINT ck_t_node_allocation_nonnegative CHECK (vcpu_used >= 0 AND memory_mb_used >= 0 AND disk_gb_used >= 0)
)""",
)


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade():
    op.drop_table("t_node_allocation")
    op.drop_column("t_instance_placement", "reserved")
    op.execute("ALTER TABLE t_instance DROP CONSTRAINT ck_t_instance_lifecycle")
    op.drop_column("t_instance", "lifecycle")
