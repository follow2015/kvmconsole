"""P1 topology and tenant baseline. Later domains arrive in separate revisions."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CHAR,
    ForeignKeyConstraint,
    Index,
    CheckConstraint,
    DateTime,
    ForeignKey,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


class Identity:
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Tenant(Identity, Base):
    __tablename__ = "t_tenant"
    __table_args__ = (CheckConstraint("status IN ('ACTIVE', 'SUSPENDED')", name="status"),)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    status: Mapped[str] = mapped_column(String(20), server_default="ACTIVE")
    quota: Mapped[dict] = mapped_column(JSONB, server_default="{}")


class Project(Identity, Base):
    __tablename__ = "t_project"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name"),
        UniqueConstraint("tenant_id", "id"),
        CheckConstraint("status IN ('ACTIVE', 'SUSPENDED')", name="status"),
    )
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("t_tenant.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), server_default="ACTIVE")
    quota: Mapped[dict] = mapped_column(JSONB, server_default="{}")


class Region(Identity, Base):
    __tablename__ = "t_region"
    __table_args__ = (CheckConstraint("status IN ('ACTIVE', 'DISABLED')", name="status"),)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), server_default="ACTIVE")
    quota_default: Mapped[dict] = mapped_column(JSONB, server_default="{}")


class Site(Identity, Base):
    __tablename__ = "t_site"
    __table_args__ = (
        UniqueConstraint("region_id", "code"),
        CheckConstraint("status IN ('ACTIVE', 'DISABLED')", name="status"),
        CheckConstraint("rtt_baseline_ms >= 0", name="rtt_nonnegative"),
    )
    region_id: Mapped[UUID] = mapped_column(ForeignKey("t_region.id"), index=True)
    code: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), server_default="ACTIVE")
    rtt_baseline_ms: Mapped[int | None]


class Node(Identity, Base):
    __tablename__ = "t_node"
    __table_args__ = (
        UniqueConstraint("site_id", "agent_endpoint"),
        CheckConstraint(
            "status IN ('ENROLLING', 'ONLINE', 'OFFLINE', 'DRAINING', 'QUARANTINED')", name="status"
        ),
    )
    site_id: Mapped[UUID] = mapped_column(ForeignKey("t_site.id"), index=True)
    agent_endpoint: Mapped[str] = mapped_column(String(512))
    endpoint_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    status: Mapped[str] = mapped_column(String(20), server_default="ENROLLING")
    capabilities: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    capacity: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    image_pool: Mapped[str | None] = mapped_column(String(64))


class Instance(Identity, Base):
    __tablename__ = "t_instance"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "project_id"], ["t_project.tenant_id", "t_project.id"]),
        UniqueConstraint("tenant_id", "id"),
        CheckConstraint("runtime_type = 'KVM'", name="runtime"),
        CheckConstraint("generation > 0 AND resource_version > 0", name="versions"),
        CheckConstraint(
            "lifecycle IN ('PENDING', 'ACTIVE', 'DELETING', 'DELETED')", name="lifecycle"
        ),
    )
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("t_tenant.id"), index=True)
    project_id: Mapped[UUID]
    resource_ref: Mapped[UUID] = mapped_column(unique=True, default=uuid4)
    runtime_type: Mapped[str] = mapped_column(String(20), server_default="KVM")
    provider: Mapped[str] = mapped_column(String(64), server_default="kvm")
    generation: Mapped[int] = mapped_column(BigInteger, server_default="1")
    resource_version: Mapped[int] = mapped_column(BigInteger, server_default="1")
    lifecycle: Mapped[str] = mapped_column(String(16), server_default="ACTIVE")


class InstanceSpec(Base):
    __tablename__ = "t_instance_spec"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "instance_id"], ["t_instance.tenant_id", "t_instance.id"]
        ),
        CheckConstraint("generation > 0 AND spec_version > 0", name="versions"),
    )
    instance_id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(index=True)
    generation: Mapped[int] = mapped_column(BigInteger, server_default="1")
    spec_version: Mapped[int] = mapped_column(server_default="1")
    payload: Mapped[dict] = mapped_column(JSONB)


class InstanceStatus(Base):
    __tablename__ = "t_instance_status"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "instance_id"], ["t_instance.tenant_id", "t_instance.id"]
        ),
        CheckConstraint("observed_generation >= 0", name="generation"),
        CheckConstraint(
            "observed_state IN ('UNKNOWN', 'RUNNING', 'STOPPED', 'ABSENT')", name="state"
        ),
    )
    instance_id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(index=True)
    observed_generation: Mapped[int] = mapped_column(BigInteger, server_default="0")
    observed_state: Mapped[str] = mapped_column(String(20), server_default="UNKNOWN")
    conditions: Mapped[list] = mapped_column(JSONB, server_default="[]")


class Operation(Identity, Base):
    __tablename__ = "t_operation"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        CheckConstraint(
            "state IN ('ACCEPTED', 'RUNNING', 'RETRY_WAIT', 'SUCCEEDED', 'FAILED', 'REVOKED', 'UNKNOWN', 'NEEDS_RECONCILE')",
            name="state",
        ),
        CheckConstraint(
            "recovery_policy IN ('REPLAYABLE', 'CONFIRM_ONLY', 'MANUAL')", name="recovery_policy"
        ),
        CheckConstraint("attempt >= 0 AND lease_epoch >= 0 AND max_attempts > 0", name="counters"),
        CheckConstraint(
            "state != 'RUNNING' OR (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_epoch > 0)",
            name="lease",
        ),
        Index("ix_t_operation_due", "tenant_id", "state", "next_attempt_at"),
        Index(
            "ix_t_operation_global_state",
            "state",
            "next_attempt_at",
            "lease_expires_at",
        ),
    )
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("t_tenant.id"))
    type: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(24), server_default="ACCEPTED")
    request_hash: Mapped[str] = mapped_column(String(64))
    recovery_policy: Mapped[str] = mapped_column(String(20))
    contract_version: Mapped[int]
    probe: Mapped[str] = mapped_column(String(128))
    payload: Mapped[dict] = mapped_column(JSONB)
    result: Mapped[dict | None] = mapped_column(JSONB)
    error_class: Mapped[str | None] = mapped_column(String(32))
    lease_owner: Mapped[UUID | None]
    lease_epoch: Mapped[int] = mapped_column(BigInteger, server_default="0")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(server_default="0")
    max_attempts: Mapped[int] = mapped_column(server_default="3")
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    state_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class OperationFence(Base):
    __tablename__ = "t_operation_fence"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "operation_id"], ["t_operation.tenant_id", "t_operation.id"]
        ),
        ForeignKeyConstraint(
            ["tenant_id", "resource_id"], ["t_instance.tenant_id", "t_instance.id"]
        ),
        CheckConstraint("resource_kind = 'INSTANCE'", name="resource_kind"),
        CheckConstraint("epoch >= 0", name="epoch"),
        Index("ix_t_operation_fence_operation_id", "operation_id"),
    )
    resource_kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    resource_id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    operation_id: Mapped[UUID]
    epoch: Mapped[int] = mapped_column(BigInteger, server_default="0")


class IdempotencyRequest(Base):
    __tablename__ = "t_idempotency_request"
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("t_tenant.id"), primary_key=True)
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    response: Mapped[dict | None] = mapped_column(JSONB)


class AuditEvent(Identity, Base):
    __tablename__ = "t_audit_event"
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("t_tenant.id"), index=True)
    actor: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(64))
    trace_id: Mapped[UUID]
    resource_id: Mapped[UUID]
    detail: Mapped[dict] = mapped_column(JSONB)


class UserAccount(Identity, Base):
    __tablename__ = "t_user_account"
    __table_args__ = (
        UniqueConstraint("tenant_id", "username"),
        UniqueConstraint("tenant_id", "id"),
    )
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("t_tenant.id"), index=True)
    username: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(512))
    active: Mapped[bool] = mapped_column(server_default="true")
    platform_admin: Mapped[bool] = mapped_column(server_default="false")


class ProjectMembership(Base):
    __tablename__ = "t_project_membership"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "user_id"], ["t_user_account.tenant_id", "t_user_account.id"]
        ),
        ForeignKeyConstraint(["tenant_id", "project_id"], ["t_project.tenant_id", "t_project.id"]),
        CheckConstraint("role IN ('VIEWER', 'OPERATOR')", name="role"),
    )
    tenant_id: Mapped[UUID]
    user_id: Mapped[UUID] = mapped_column(primary_key=True)
    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    role: Mapped[str] = mapped_column(String(20))


class UserSession(Identity, Base):
    __tablename__ = "t_user_session"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "user_id"], ["t_user_account.tenant_id", "t_user_account.id"]
        ),
        CheckConstraint("refresh_generation >= 0", name="generation"),
    )
    tenant_id: Mapped[UUID] = mapped_column(index=True)
    user_id: Mapped[UUID]
    refresh_hash: Mapped[str] = mapped_column(String(64))
    refresh_generation: Mapped[int] = mapped_column(server_default="0")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NodeEnrollment(Identity, Base):
    __tablename__ = "t_node_enrollment"
    node_id: Mapped[UUID] = mapped_column(ForeignKey("t_node.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NodeCertificate(Identity, Base):
    __tablename__ = "t_node_certificate"
    __table_args__ = (
        CheckConstraint("purpose IN ('CLIENT', 'SERVER')", name="purpose"),
        CheckConstraint("not_after > not_before", name="validity"),
    )
    node_id: Mapped[UUID] = mapped_column(ForeignKey("t_node.id"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    serial: Mapped[str] = mapped_column(String(64))
    purpose: Mapped[str] = mapped_column(String(12))
    certificate_pem: Mapped[str]
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    not_after: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retire_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SystemAuditEvent(Identity, Base):
    __tablename__ = "t_system_audit_event"
    actor: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(64))
    trace_id: Mapped[UUID]
    node_id: Mapped[UUID] = mapped_column(ForeignKey("t_node.id"), index=True)
    detail: Mapped[dict] = mapped_column(JSONB)


class NodeIdentityEvent(Identity, Base):
    __tablename__ = "t_node_identity_event"
    node_id: Mapped[UUID] = mapped_column(ForeignKey("t_node.id"), index=True)
    action: Mapped[str] = mapped_column(String(32))
    fingerprint: Mapped[str | None] = mapped_column(String(64))


class InstancePlacement(Base):
    __tablename__ = "t_instance_placement"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "instance_id"], ["t_instance.tenant_id", "t_instance.id"]
        ),
    )
    instance_id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(index=True)
    node_id: Mapped[UUID] = mapped_column(ForeignKey("t_node.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    reserved: Mapped[dict] = mapped_column(JSONB, server_default="{}")


class NodeAllocation(Base):

    __tablename__ = "t_node_allocation"
    __table_args__ = (
        CheckConstraint(
            "vcpu_used >= 0 AND memory_mb_used >= 0 AND disk_gb_used >= 0", name="nonnegative"
        ),
    )
    node_id: Mapped[UUID] = mapped_column(ForeignKey("t_node.id"), primary_key=True)
    vcpu_used: Mapped[int] = mapped_column(server_default="0")
    memory_mb_used: Mapped[int] = mapped_column(BigInteger, server_default="0")
    disk_gb_used: Mapped[int] = mapped_column(BigInteger, server_default="0")


class Image(Base):

    __tablename__ = "t_image"
    __table_args__ = (
        UniqueConstraint("name"),
        CheckConstraint(
            "status IN ('UPLOADING', 'FETCHING', 'READY', 'FAILED', 'CORRUPT')", name="status"
        ),
        CheckConstraint(
            "hash_source IS NULL OR hash_source IN ('EXPECTED', 'COMPUTED')", name="hash_source"
        ),
        CheckConstraint(
            "status NOT IN ('READY', 'CORRUPT') OR (sha256 IS NOT NULL AND size_bytes IS NOT NULL)",
            name="ready_has_hash",
        ),
        Index("ix_t_image_fetch", "status", "lease_expires_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(String(500), server_default="")
    status: Mapped[str] = mapped_column(String(16))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(CHAR(64))
    hash_source: Mapped[str | None] = mapped_column(String(16))
    source_url: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(String(500))
    progress_bytes: Mapped[int] = mapped_column(BigInteger, server_default="0")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ImageUse(Base):

    __tablename__ = "t_image_use"
    __table_args__ = (CheckConstraint("use_count >= 0", name="nonnegative"),)
    image_name: Mapped[str] = mapped_column(String(200), primary_key=True)
    use_count: Mapped[int] = mapped_column(server_default="0")


class SystemSetting(Base):
    __tablename__ = "t_system_setting"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ImageReplica(Base):

    __tablename__ = "t_image_replica"
    __table_args__ = (
        CheckConstraint("action IN ('SYNC', 'VERIFY', 'REMOVE')", name="action"),
        CheckConstraint(
            "state IN ('PENDING', 'RUNNING', 'PRESENT', 'FAILED', 'CORRUPT')", name="state"
        ),
        Index("ix_t_image_replica_work", "state", "next_attempt_at"),
    )
    image_id: Mapped[UUID] = mapped_column(ForeignKey("t_image.id"), primary_key=True)
    pool_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    action: Mapped[str] = mapped_column(String(8), server_default="SYNC")
    state: Mapped[str] = mapped_column(String(8), server_default="PENDING")
    present: Mapped[bool] = mapped_column(server_default="false")
    node_id: Mapped[UUID | None] = mapped_column(ForeignKey("t_node.id"))
    attempts: Mapped[int] = mapped_column(server_default="0")
    error: Mapped[str | None] = mapped_column(String(500))
    op_id: Mapped[UUID | None] = mapped_column()
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    sha256_seen: Mapped[str | None] = mapped_column(CHAR(64))
    size_seen: Mapped[int | None] = mapped_column(BigInteger)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
