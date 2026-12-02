"""Instance placement and narrow cross-tenant access for the system group role; frozen DDL."""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

TENANT = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"

STATEMENTS = (
    """CREATE TABLE t_instance_placement (
	instance_id UUID NOT NULL, 
	tenant_id UUID NOT NULL, 
	node_id UUID NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	CONSTRAINT pk_t_instance_placement PRIMARY KEY (instance_id), 
	CONSTRAINT fk_t_instance_placement_tenant_id_t_instance FOREIGN KEY(tenant_id, instance_id) REFERENCES t_instance (tenant_id, id), 
	CONSTRAINT fk_t_instance_placement_node_id_t_node FOREIGN KEY(node_id) REFERENCES t_node (id)
)""",
    """CREATE INDEX ix_t_instance_placement_tenant_id ON t_instance_placement (tenant_id)""",
    """CREATE INDEX ix_t_instance_placement_node_id ON t_instance_placement (node_id)""",
    """ALTER TABLE t_instance_placement ENABLE ROW LEVEL SECURITY""",
    """ALTER TABLE t_instance_placement FORCE ROW LEVEL SECURITY""",
    f"""CREATE POLICY tenant_isolation ON t_instance_placement USING ({TENANT}) WITH CHECK ({TENANT})""",
    """CREATE FUNCTION kvm_immutable_placement() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'instance placement is immutable' USING ERRCODE = '23514'; END $$""",
    """CREATE TRIGGER immutable_placement BEFORE UPDATE OR DELETE ON t_instance_placement FOR EACH ROW EXECUTE FUNCTION kvm_immutable_placement()""",
    """DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'kvm_system') THEN
        CREATE ROLE kvm_system NOLOGIN NOSUPERUSER NOBYPASSRLS;
    END IF;
END $$""",
    """CREATE POLICY system_read ON t_instance FOR SELECT TO kvm_system USING (true)""",
    """CREATE POLICY system_read ON t_instance_spec FOR SELECT TO kvm_system USING (true)""",
    """CREATE POLICY system_read ON t_instance_placement FOR SELECT TO kvm_system USING (true)""",
    """CREATE POLICY system_read ON t_instance_status FOR SELECT TO kvm_system USING (true)""",
    """CREATE POLICY system_observe ON t_instance_status FOR UPDATE TO kvm_system USING (true) WITH CHECK (true)""",
    """CREATE POLICY system_discover ON t_operation FOR SELECT TO kvm_system USING (state IN ('ACCEPTED', 'RETRY_WAIT', 'UNKNOWN') OR (state = 'RUNNING' AND lease_expires_at <= clock_timestamp()))""",
)


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade():
    for table, policy in (
        ("t_operation", "system_discover"),
        ("t_instance_status", "system_observe"),
        ("t_instance_status", "system_read"),
        ("t_instance_placement", "system_read"),
        ("t_instance_spec", "system_read"),
        ("t_instance", "system_read"),
    ):
        op.execute(f"DROP POLICY {policy} ON {table}")
    op.drop_table("t_instance_placement")
    op.execute("DROP FUNCTION kvm_immutable_placement()")
