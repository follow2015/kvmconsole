"""Tenant users, project membership and revocable refresh sessions; frozen DDL."""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

STATEMENTS = (
    """CREATE TABLE t_user_account (
	tenant_id UUID NOT NULL, 
	username VARCHAR(200) NOT NULL, 
	password_hash VARCHAR(512) NOT NULL, 
	active BOOLEAN DEFAULT 'true' NOT NULL, 
	id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_user_account PRIMARY KEY (id), 
	CONSTRAINT uq_t_user_account_tenant_id_username UNIQUE (tenant_id, username), 
	CONSTRAINT uq_t_user_account_tenant_id_id UNIQUE (tenant_id, id), 
	CONSTRAINT fk_t_user_account_tenant_id_t_tenant FOREIGN KEY(tenant_id) REFERENCES t_tenant (id)
)""",
    """CREATE INDEX ix_t_user_account_tenant_id ON t_user_account (tenant_id)""",
    """ALTER TABLE t_user_account ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_user_account FORCE ROW LEVEL SECURITY""",
    """CREATE POLICY tenant_isolation ON t_user_account USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)""",
    """CREATE TABLE t_project_membership (
	tenant_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	project_id UUID NOT NULL, 
	role VARCHAR(20) NOT NULL, 
	CONSTRAINT pk_t_project_membership PRIMARY KEY (user_id, project_id), 
	CONSTRAINT fk_t_project_membership_tenant_id_t_user_account FOREIGN KEY(tenant_id, user_id) REFERENCES t_user_account (tenant_id, id), 
	CONSTRAINT fk_t_project_membership_tenant_id_t_project FOREIGN KEY(tenant_id, project_id) REFERENCES t_project (tenant_id, id), 
	CONSTRAINT ck_t_project_membership_role CHECK (role IN ('VIEWER', 'OPERATOR'))
)""",
    """ALTER TABLE t_project_membership ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_project_membership FORCE ROW LEVEL SECURITY""",
    """CREATE POLICY tenant_isolation ON t_project_membership USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)""",
    """CREATE TABLE t_user_session (
	tenant_id UUID NOT NULL, 
	user_id UUID NOT NULL, 
	refresh_hash VARCHAR(64) NOT NULL, 
	refresh_generation INTEGER DEFAULT '0' NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	revoked_at TIMESTAMP WITH TIME ZONE, 
	id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_user_session PRIMARY KEY (id), 
	CONSTRAINT fk_t_user_session_tenant_id_t_user_account FOREIGN KEY(tenant_id, user_id) REFERENCES t_user_account (tenant_id, id), 
	CONSTRAINT ck_t_user_session_generation CHECK (refresh_generation >= 0)
)""",
    """CREATE INDEX ix_t_user_session_tenant_id ON t_user_session (tenant_id)""",
    """ALTER TABLE t_user_session ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_user_session FORCE ROW LEVEL SECURITY""",
    """CREATE POLICY tenant_isolation ON t_user_session USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)""",
)


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade():
    op.drop_table("t_user_session")
    op.drop_table("t_project_membership")
    op.drop_table("t_user_account")
