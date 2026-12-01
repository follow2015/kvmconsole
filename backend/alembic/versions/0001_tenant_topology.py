"""Tenant and topology baseline; frozen DDL independent of future ORM changes."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def identity():
    return [
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    ]


def status(values, default):
    return [
        sa.Column("status", sa.String(20), nullable=False, server_default=default),
        sa.CheckConstraint(f"status IN ({values})", name="status"),
    ]


def json_column(name):
    return sa.Column(name, pg.JSONB(), nullable=False, server_default="{}")


def upgrade():
    op.create_table(
        "t_tenant",
        *identity(),
        sa.Column("name", sa.String(200), nullable=False, unique=True),
        *status("'ACTIVE', 'SUSPENDED'", "ACTIVE"),
        json_column("quota"),
    )
    op.create_table(
        "t_project",
        *identity(),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("t_tenant.id"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        *status("'ACTIVE', 'SUSPENDED'", "ACTIVE"),
        json_column("quota"),
        sa.UniqueConstraint("tenant_id", "name"),
        sa.UniqueConstraint("tenant_id", "id"),
    )
    op.create_index("ix_t_project_tenant_id", "t_project", ["tenant_id"])
    op.create_table(
        "t_region",
        *identity(),
        sa.Column("code", sa.String(64), nullable=False, unique=True),
        sa.Column("name", sa.String(200), nullable=False),
        *status("'ACTIVE', 'DISABLED'", "ACTIVE"),
        json_column("quota_default"),
    )
    op.create_table(
        "t_site",
        *identity(),
        sa.Column("region_id", sa.Uuid(), sa.ForeignKey("t_region.id"), nullable=False),
        sa.Column("code", sa.String(64), nullable=False),
        *status("'ACTIVE', 'DISABLED'", "ACTIVE"),
        sa.Column("rtt_baseline_ms", sa.Integer()),
        sa.CheckConstraint("rtt_baseline_ms >= 0", name="rtt_nonnegative"),
        sa.UniqueConstraint("region_id", "code"),
    )
    op.create_index("ix_t_site_region_id", "t_site", ["region_id"])
    op.create_table(
        "t_node",
        *identity(),
        sa.Column("site_id", sa.Uuid(), sa.ForeignKey("t_site.id"), nullable=False),
        sa.Column("agent_endpoint", sa.String(512), nullable=False),
        sa.Column(
            "endpoint_updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        *status("'ENROLLING', 'ONLINE', 'OFFLINE', 'DRAINING', 'QUARANTINED'", "ENROLLING"),
        json_column("capabilities"),
        json_column("capacity"),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("site_id", "agent_endpoint"),
    )
    op.create_index("ix_t_node_site_id", "t_node", ["site_id"])
    for table, column in (("t_tenant", "id"), ("t_project", "tenant_id")):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        predicate = f"{column} = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} USING ({predicate}) WITH CHECK ({predicate})"
        )


def downgrade():
    for table in ("t_node", "t_site", "t_region", "t_project", "t_tenant"):
        op.drop_table(table)
