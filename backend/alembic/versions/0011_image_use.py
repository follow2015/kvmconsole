"""Aggregate per-image-name usage counter that serialises instance create against image delete; frozen DDL."""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

BACKFILL_SQL = """
INSERT INTO t_image_use (image_name, use_count)
SELECT spec.payload->>'image', COUNT(*)
FROM t_instance_spec AS spec
JOIN t_instance AS instance
  ON instance.tenant_id = spec.tenant_id AND instance.id = spec.instance_id
WHERE instance.lifecycle <> 'DELETED'
  AND spec.payload ? 'image'
  AND spec.payload->>'image' IS NOT NULL
GROUP BY spec.payload->>'image'
ON CONFLICT (image_name) DO UPDATE SET use_count = EXCLUDED.use_count
"""

STATEMENTS = (
    """CREATE TABLE t_image_use (
	image_name VARCHAR(200) NOT NULL,
	use_count INTEGER DEFAULT 0 NOT NULL,
	CONSTRAINT pk_t_image_use PRIMARY KEY (image_name),
	CONSTRAINT ck_t_image_use_nonnegative CHECK (use_count >= 0)
)""",
    BACKFILL_SQL,
)


def upgrade():
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade():
    op.drop_table("t_image_use")
