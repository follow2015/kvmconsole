"""Node enrollment, certificates and immutable system audit; frozen DDL."""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

STATEMENTS = (
    """CREATE TABLE t_node_certificate (
	node_id UUID NOT NULL, 
	fingerprint VARCHAR(64) NOT NULL, 
	serial VARCHAR(64) NOT NULL, 
	purpose VARCHAR(12) NOT NULL, 
	certificate_pem VARCHAR NOT NULL, 
	not_before TIMESTAMP WITH TIME ZONE NOT NULL, 
	not_after TIMESTAMP WITH TIME ZONE NOT NULL, 
	revoked_at TIMESTAMP WITH TIME ZONE, 
	retire_at TIMESTAMP WITH TIME ZONE, 
	id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_node_certificate PRIMARY KEY (id), 
	CONSTRAINT ck_t_node_certificate_purpose CHECK (purpose IN ('CLIENT', 'SERVER')), 
	CONSTRAINT ck_t_node_certificate_validity CHECK (not_after > not_before), 
	CONSTRAINT fk_t_node_certificate_node_id_t_node FOREIGN KEY(node_id) REFERENCES t_node (id), 
	CONSTRAINT uq_t_node_certificate_fingerprint UNIQUE (fingerprint)
)""",
    """CREATE INDEX ix_t_node_certificate_node_id ON t_node_certificate (node_id)""",
    """CREATE TABLE t_node_enrollment (
	node_id UUID NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	consumed_at TIMESTAMP WITH TIME ZONE, 
	id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_node_enrollment PRIMARY KEY (id), 
	CONSTRAINT fk_t_node_enrollment_node_id_t_node FOREIGN KEY(node_id) REFERENCES t_node (id), 
	CONSTRAINT uq_t_node_enrollment_token_hash UNIQUE (token_hash)
)""",
    """CREATE INDEX ix_t_node_enrollment_node_id ON t_node_enrollment (node_id)""",
    """CREATE TABLE t_node_identity_event (
	node_id UUID NOT NULL, 
	action VARCHAR(32) NOT NULL, 
	fingerprint VARCHAR(64), 
	id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_node_identity_event PRIMARY KEY (id), 
	CONSTRAINT fk_t_node_identity_event_node_id_t_node FOREIGN KEY(node_id) REFERENCES t_node (id)
)""",
    """CREATE INDEX ix_t_node_identity_event_node_id ON t_node_identity_event (node_id)""",
    """CREATE TABLE t_system_audit_event (
	actor VARCHAR(200) NOT NULL, 
	action VARCHAR(64) NOT NULL, 
	trace_id UUID NOT NULL, 
	node_id UUID NOT NULL, 
	detail JSONB NOT NULL, 
	id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_system_audit_event PRIMARY KEY (id), 
	CONSTRAINT fk_t_system_audit_event_node_id_t_node FOREIGN KEY(node_id) REFERENCES t_node (id)
)""",
    """CREATE INDEX ix_t_system_audit_event_node_id ON t_system_audit_event (node_id)""",
    """CREATE TRIGGER immutable_system_audit BEFORE UPDATE OR DELETE ON t_system_audit_event FOR EACH ROW EXECUTE FUNCTION kvm_immutable_audit()""",
)


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade():
    op.drop_table("t_system_audit_event")
    op.drop_table("t_node_identity_event")
    op.drop_table("t_node_enrollment")
    op.drop_table("t_node_certificate")
