"""Instance state, durable requests, operations and immutable audit; frozen PostgreSQL DDL."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

STATEMENTS = (
    """CREATE TABLE t_audit_event (
	tenant_id UUID NOT NULL, 
	actor VARCHAR(200) NOT NULL, 
	action VARCHAR(64) NOT NULL, 
	trace_id UUID NOT NULL, 
	resource_id UUID NOT NULL, 
	detail JSONB NOT NULL, 
	id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_audit_event PRIMARY KEY (id), 
	CONSTRAINT fk_t_audit_event_tenant_id_t_tenant FOREIGN KEY(tenant_id) REFERENCES t_tenant (id)
)""",
    """CREATE INDEX ix_t_audit_event_tenant_id ON t_audit_event (tenant_id)""",
    """ALTER TABLE t_audit_event ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_audit_event FORCE ROW LEVEL SECURITY""",
    """CREATE POLICY tenant_isolation ON t_audit_event USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)""",
    """CREATE TABLE t_idempotency_request (
	tenant_id UUID NOT NULL, 
	key VARCHAR(200) NOT NULL, 
	request_hash VARCHAR(64) NOT NULL, 
	response JSONB, 
	CONSTRAINT pk_t_idempotency_request PRIMARY KEY (tenant_id, key), 
	CONSTRAINT fk_t_idempotency_request_tenant_id_t_tenant FOREIGN KEY(tenant_id) REFERENCES t_tenant (id)
)""",
    """ALTER TABLE t_idempotency_request ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_idempotency_request FORCE ROW LEVEL SECURITY""",
    """CREATE POLICY tenant_isolation ON t_idempotency_request USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)""",
    """CREATE TABLE t_operation (
	tenant_id UUID NOT NULL, 
	type VARCHAR(64) NOT NULL, 
	state VARCHAR(24) DEFAULT 'ACCEPTED' NOT NULL, 
	request_hash VARCHAR(64) NOT NULL, 
	recovery_policy VARCHAR(20) NOT NULL, 
	contract_version INTEGER NOT NULL, 
	probe VARCHAR(128) NOT NULL, 
	payload JSONB NOT NULL, 
	result JSONB, 
	error_class VARCHAR(32), 
	lease_owner UUID, 
	lease_epoch BIGINT DEFAULT '0' NOT NULL, 
	lease_expires_at TIMESTAMP WITH TIME ZONE, 
	attempt INTEGER DEFAULT '0' NOT NULL, 
	max_attempts INTEGER DEFAULT '3' NOT NULL, 
	next_attempt_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_operation PRIMARY KEY (id), 
	CONSTRAINT uq_t_operation_tenant_id_id UNIQUE (tenant_id, id), 
	CONSTRAINT ck_t_operation_state CHECK (state IN ('ACCEPTED', 'RUNNING', 'RETRY_WAIT', 'SUCCEEDED', 'FAILED', 'REVOKED', 'UNKNOWN', 'NEEDS_RECONCILE')), 
	CONSTRAINT ck_t_operation_recovery_policy CHECK (recovery_policy IN ('REPLAYABLE', 'CONFIRM_ONLY', 'MANUAL')), 
	CONSTRAINT ck_t_operation_counters CHECK (attempt >= 0 AND lease_epoch >= 0 AND max_attempts > 0), 
	CONSTRAINT ck_t_operation_lease CHECK (state != 'RUNNING' OR (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_epoch > 0)), 
	CONSTRAINT fk_t_operation_tenant_id_t_tenant FOREIGN KEY(tenant_id) REFERENCES t_tenant (id)
)""",
    """CREATE INDEX ix_t_operation_due ON t_operation (tenant_id, state, next_attempt_at)""",
    """CREATE INDEX ix_t_operation_global_state ON t_operation (state, next_attempt_at, lease_expires_at)""",
    """ALTER TABLE t_operation ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_operation FORCE ROW LEVEL SECURITY""",
    """CREATE POLICY tenant_isolation ON t_operation USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)""",
    """CREATE TABLE t_instance (
	tenant_id UUID NOT NULL, 
	project_id UUID NOT NULL, 
	resource_ref UUID NOT NULL, 
	runtime_type VARCHAR(20) DEFAULT 'KVM' NOT NULL, 
	provider VARCHAR(64) DEFAULT 'kvm' NOT NULL, 
	generation BIGINT DEFAULT '1' NOT NULL, 
	resource_version BIGINT DEFAULT '1' NOT NULL, 
	id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_instance PRIMARY KEY (id), 
	CONSTRAINT fk_t_instance_tenant_id_t_project FOREIGN KEY(tenant_id, project_id) REFERENCES t_project (tenant_id, id), 
	CONSTRAINT uq_t_instance_tenant_id_id UNIQUE (tenant_id, id), 
	CONSTRAINT ck_t_instance_runtime CHECK (runtime_type = 'KVM'), 
	CONSTRAINT ck_t_instance_versions CHECK (generation > 0 AND resource_version > 0), 
	CONSTRAINT fk_t_instance_tenant_id_t_tenant FOREIGN KEY(tenant_id) REFERENCES t_tenant (id), 
	CONSTRAINT uq_t_instance_resource_ref UNIQUE (resource_ref)
)""",
    """CREATE INDEX ix_t_instance_tenant_id ON t_instance (tenant_id)""",
    """ALTER TABLE t_instance ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_instance FORCE ROW LEVEL SECURITY""",
    """CREATE POLICY tenant_isolation ON t_instance USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)""",
    """CREATE TABLE t_instance_spec (
	instance_id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	generation BIGINT DEFAULT '1' NOT NULL, 
	spec_version INTEGER DEFAULT '1' NOT NULL, 
	payload JSONB NOT NULL, 
	CONSTRAINT pk_t_instance_spec PRIMARY KEY (instance_id), 
	CONSTRAINT fk_t_instance_spec_tenant_id_t_instance FOREIGN KEY(tenant_id, instance_id) REFERENCES t_instance (tenant_id, id), 
	CONSTRAINT ck_t_instance_spec_versions CHECK (generation > 0 AND spec_version > 0)
)""",
    """CREATE INDEX ix_t_instance_spec_tenant_id ON t_instance_spec (tenant_id)""",
    """ALTER TABLE t_instance_spec ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_instance_spec FORCE ROW LEVEL SECURITY""",
    """CREATE POLICY tenant_isolation ON t_instance_spec USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)""",
    """CREATE TABLE t_instance_status (
	instance_id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	observed_generation BIGINT DEFAULT '0' NOT NULL, 
	observed_state VARCHAR(20) DEFAULT 'UNKNOWN' NOT NULL, 
	conditions JSONB DEFAULT '[]' NOT NULL, 
	CONSTRAINT pk_t_instance_status PRIMARY KEY (instance_id), 
	CONSTRAINT fk_t_instance_status_tenant_id_t_instance FOREIGN KEY(tenant_id, instance_id) REFERENCES t_instance (tenant_id, id), 
	CONSTRAINT ck_t_instance_status_generation CHECK (observed_generation >= 0), 
	CONSTRAINT ck_t_instance_status_state CHECK (observed_state IN ('UNKNOWN', 'RUNNING', 'STOPPED', 'ABSENT'))
)""",
    """CREATE INDEX ix_t_instance_status_tenant_id ON t_instance_status (tenant_id)""",
    """ALTER TABLE t_instance_status ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_instance_status FORCE ROW LEVEL SECURITY""",
    """CREATE POLICY tenant_isolation ON t_instance_status USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)""",
    """CREATE TABLE t_operation_fence (
	resource_kind VARCHAR(32) NOT NULL, 
	resource_id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	operation_id UUID NOT NULL, 
	epoch BIGINT DEFAULT '0' NOT NULL, 
	CONSTRAINT pk_t_operation_fence PRIMARY KEY (resource_kind, resource_id), 
	CONSTRAINT fk_t_operation_fence_tenant_id_t_operation FOREIGN KEY(tenant_id, operation_id) REFERENCES t_operation (tenant_id, id), 
	CONSTRAINT fk_t_operation_fence_tenant_id_t_instance FOREIGN KEY(tenant_id, resource_id) REFERENCES t_instance (tenant_id, id), 
	CONSTRAINT ck_t_operation_fence_resource_kind CHECK (resource_kind = 'INSTANCE'), 
	CONSTRAINT ck_t_operation_fence_epoch CHECK (epoch >= 0)
)""",
    """CREATE INDEX ix_t_operation_fence_operation_id ON t_operation_fence (operation_id)""",
    """ALTER TABLE t_operation_fence ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_operation_fence FORCE ROW LEVEL SECURITY""",
    """CREATE POLICY tenant_isolation ON t_operation_fence USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)""",
    """CREATE FUNCTION kvm_immutable_audit() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'audit events are immutable' USING ERRCODE = '23514'; END $$""",
    """CREATE TRIGGER immutable_audit BEFORE UPDATE OR DELETE ON t_audit_event FOR EACH ROW EXECUTE FUNCTION kvm_immutable_audit()""",
    """CREATE FUNCTION kvm_operation_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF OLD.state IN ('SUCCEEDED','FAILED','REVOKED') AND NEW IS DISTINCT FROM OLD THEN
   RAISE EXCEPTION 'terminal operation is immutable' USING ERRCODE = '23514';
 END IF;
 IF NEW.state <> OLD.state AND NOT (
   (OLD.state = 'ACCEPTED' AND NEW.state IN ('RUNNING','REVOKED')) OR
   (OLD.state = 'RETRY_WAIT' AND NEW.state IN ('RUNNING','REVOKED')) OR
   (OLD.state = 'RUNNING' AND NEW.state IN ('SUCCEEDED','FAILED','RETRY_WAIT','UNKNOWN','NEEDS_RECONCILE')) OR
   (OLD.state = 'UNKNOWN' AND NEW.state IN ('SUCCEEDED','RETRY_WAIT','NEEDS_RECONCILE')) OR
   (OLD.state = 'NEEDS_RECONCILE' AND NEW.state IN ('SUCCEEDED','FAILED'))
 ) THEN RAISE EXCEPTION 'invalid operation transition' USING ERRCODE = '23514'; END IF;
 RETURN NEW;
END $$""",
    """CREATE TRIGGER operation_transition BEFORE UPDATE ON t_operation FOR EACH ROW EXECUTE FUNCTION kvm_operation_transition()""",
)


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade():
    op.drop_table("t_operation_fence")
    op.drop_table("t_instance_status")
    op.drop_table("t_instance_spec")
    op.drop_table("t_instance")
    op.drop_table("t_operation")
    op.drop_table("t_idempotency_request")
    op.drop_table("t_audit_event")
    op.execute("DROP FUNCTION kvm_immutable_audit()")
    op.execute("DROP FUNCTION kvm_operation_transition()")
