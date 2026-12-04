"""Per-pool image replicas and the node image-pool sharing key; frozen DDL."""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

STATEMENTS = (
    """ALTER TABLE t_node ADD COLUMN image_pool VARCHAR(64)""",
    """CREATE TABLE t_image_replica (
	image_id UUID NOT NULL, 
	pool_key VARCHAR(80) NOT NULL, 
	action VARCHAR(8) DEFAULT 'SYNC' NOT NULL, 
	state VARCHAR(8) DEFAULT 'PENDING' NOT NULL, 
	present BOOLEAN DEFAULT false NOT NULL, 
	node_id UUID, 
	attempts INTEGER DEFAULT 0 NOT NULL, 
	error VARCHAR(500), 
	op_id UUID, 
	lease_expires_at TIMESTAMP WITH TIME ZONE, 
	next_attempt_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	sha256_seen CHAR(64), 
	size_seen BIGINT, 
	synced_at TIMESTAMP WITH TIME ZONE, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_image_replica PRIMARY KEY (image_id, pool_key), 
	CONSTRAINT fk_t_image_replica_image_id_t_image FOREIGN KEY(image_id) REFERENCES t_image (id), 
	CONSTRAINT fk_t_image_replica_node_id_t_node FOREIGN KEY(node_id) REFERENCES t_node (id), 
	CONSTRAINT ck_t_image_replica_action CHECK (action IN ('SYNC', 'VERIFY', 'REMOVE')), 
	CONSTRAINT ck_t_image_replica_state CHECK (state IN ('PENDING', 'RUNNING', 'PRESENT', 'FAILED', 'CORRUPT'))
)""",
    """CREATE INDEX ix_t_image_replica_work ON t_image_replica (state, next_attempt_at)""",
)


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade():
    op.drop_table("t_image_replica")
    op.drop_column("t_node", "image_pool")
