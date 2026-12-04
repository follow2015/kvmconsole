"""Global image registry (no tenant isolation), system settings and the platform-admin flag; frozen DDL."""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

STATEMENTS = (
    """ALTER TABLE t_user_account ADD COLUMN platform_admin BOOLEAN DEFAULT false NOT NULL""",
    """CREATE TABLE t_image (
	id UUID NOT NULL, 
	name VARCHAR(128) NOT NULL, 
	description VARCHAR(500) DEFAULT '' NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	size_bytes BIGINT, 
	sha256 CHAR(64), 
	hash_source VARCHAR(16), 
	source_url TEXT, 
	error VARCHAR(500), 
	progress_bytes BIGINT DEFAULT 0 NOT NULL, 
	lease_expires_at TIMESTAMP WITH TIME ZONE, 
	created_by UUID, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	last_verified_at TIMESTAMP WITH TIME ZONE, 
	CONSTRAINT pk_t_image PRIMARY KEY (id), 
	CONSTRAINT uq_t_image_name UNIQUE (name), 
	CONSTRAINT ck_t_image_status CHECK (status IN ('UPLOADING', 'FETCHING', 'READY', 'FAILED', 'CORRUPT')), 
	CONSTRAINT ck_t_image_hash_source CHECK (hash_source IS NULL OR hash_source IN ('EXPECTED', 'COMPUTED')), 
	CONSTRAINT ck_t_image_ready_has_hash CHECK (status NOT IN ('READY', 'CORRUPT') OR (sha256 IS NOT NULL AND size_bytes IS NOT NULL))
)""",
    """CREATE INDEX ix_t_image_fetch ON t_image (status, lease_expires_at)""",
    """CREATE TABLE t_system_setting (
	key VARCHAR(64) NOT NULL, 
	value JSONB NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_system_setting PRIMARY KEY (key)
)""",
)


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade():
    op.drop_table("t_system_setting")
    op.drop_table("t_image")
    op.drop_column("t_user_account", "platform_admin")
