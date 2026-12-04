#!/usr/bin/env bash
# Disposable PostgreSQL 18 gate on the registered Linux test host.
# No existing database, role, service or application directory is changed.
set -euo pipefail
cd "$(dirname "$0")/.."
TASK_ID="kvm_p1_$(date +%Y%m%d%H%M%S)_${RANDOM}"
SSH=(ssh -o ControlMaster=no -o ControlPath=none -o BatchMode=yes -o ConnectTimeout=10)
HOST="${KVM_DB_TEST_HOST:-test-host.example.com}"
REMOTE_DIR="/tmp/${TASK_ID}"
KVM_REAL_DOMAIN="${KVM_REAL_DOMAIN:-}"
KVM_LIBVIRT_URI="${KVM_LIBVIRT_URI:-qemu:///system}"
KVM_GO_AGENT="${KVM_GO_AGENT:-/opt/kvmconsole/agent/kvm-agent}"
cleanup() {
  "${SSH[@]}" "$HOST" "runuser -u postgres -- dropdb --if-exists --force '$TASK_ID'; runuser -u postgres -- dropuser --if-exists '${TASK_ID}_app'; runuser -u postgres -- dropuser --if-exists '${TASK_ID}_identity'; runuser -u postgres -- dropuser --if-exists '${TASK_ID}_system'; rm -rf '$REMOTE_DIR'" >/dev/null
}
trap cleanup EXIT
"${SSH[@]}" "$HOST" "mkdir -m 700 '$REMOTE_DIR'"
COPYFILE_DISABLE=1 tar --no-xattrs --no-fflags -czf - app alembic alembic.ini pyproject.toml requirements-dev.txt tests scripts Makefile guardrails.json openapi.json pyrightconfig.json | "${SSH[@]}" "$HOST" "tar -xzf - -C '$REMOTE_DIR'"
"${SSH[@]}" "$HOST" env KVM_REAL_DOMAIN="$KVM_REAL_DOMAIN" KVM_LIBVIRT_URI="$KVM_LIBVIRT_URI" KVM_GO_AGENT="$KVM_GO_AGENT" bash -s -- "$TASK_ID" "$REMOTE_DIR" <<'REMOTE'
set -euo pipefail
TASK_ID="$1"
cd "$2"
REAL_DOMAIN="$KVM_REAL_DOMAIN"
LIBVIRT_URI="$KVM_LIBVIRT_URI"
GO_AGENT="$KVM_GO_AGENT"
runuser -u postgres -- createdb "$TASK_ID"
# Peer-authenticated temporary superuser DB connections run as postgres.
# Runtime uses a separate NOLOGIN, NOSUPERUSER, NOBYPASSRLS role via SET ROLE
# through libpq's startup options (no role or credential shared with production).
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d "$TASK_ID" -c "CREATE ROLE ${TASK_ID}_app NOLOGIN NOSUPERUSER NOBYPASSRLS; CREATE ROLE ${TASK_ID}_identity NOLOGIN NOSUPERUSER NOBYPASSRLS; CREATE ROLE ${TASK_ID}_system NOLOGIN NOSUPERUSER NOBYPASSRLS"
/opt/kvmconsole/.venv/bin/python -m venv .venv
.venv/bin/pip -q install -r requirements-dev.txt
chmod -R a+rX .
chown postgres .
export KVM_MIGRATION_DATABASE_URL="postgresql+psycopg:///$TASK_ID"
export KVM_SYSTEM_TEST_ROLE="${TASK_ID}_system"
export KVM_SYSTEM_TEST_URL="postgresql+psycopg:///$TASK_ID?options=-c%20role%3D${TASK_ID}_system"
export KVM_NODE_IDENTITY_TEST_ROLE="${TASK_ID}_identity"
export KVM_NODE_IDENTITY_TEST_URL="postgresql+psycopg:///$TASK_ID?options=-c%20role%3D${TASK_ID}_identity"
export KVM_TEST_DATABASE_URL="postgresql+psycopg:///$TASK_ID?options=-c%20role%3D${TASK_ID}_app"
runuser -u postgres -- env KVM_MIGRATION_DATABASE_URL="$KVM_MIGRATION_DATABASE_URL" .venv/bin/python -m alembic upgrade head
runuser -u postgres -- env KVM_MIGRATION_DATABASE_URL="$KVM_MIGRATION_DATABASE_URL" .venv/bin/python -m alembic upgrade head
runuser -u postgres -- env KVM_MIGRATION_DATABASE_URL="$KVM_MIGRATION_DATABASE_URL" .venv/bin/python -m scripts.seed_foundation
runuser -u postgres -- env KVM_MIGRATION_DATABASE_URL="$KVM_MIGRATION_DATABASE_URL" .venv/bin/python -m scripts.seed_foundation
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d "$TASK_ID" -c "GRANT USAGE ON SCHEMA public TO ${TASK_ID}_app; GRANT SELECT,INSERT,UPDATE ON t_tenant,t_project TO ${TASK_ID}_app; GRANT SELECT,INSERT,UPDATE,DELETE ON t_instance,t_instance_spec,t_instance_status,t_operation,t_operation_fence,t_idempotency_request,t_audit_event,t_user_account,t_project_membership,t_user_session TO ${TASK_ID}_app; GRANT SELECT ON t_region,t_site,t_node TO ${TASK_ID}_app"
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d "$TASK_ID" -c "GRANT USAGE ON SCHEMA public TO ${TASK_ID}_identity; GRANT SELECT,UPDATE ON t_node TO ${TASK_ID}_identity; GRANT SELECT,INSERT,UPDATE ON t_node_enrollment,t_node_certificate TO ${TASK_ID}_identity; GRANT SELECT,INSERT ON t_system_audit_event,t_node_identity_event TO ${TASK_ID}_identity"
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d "$TASK_ID" -c "GRANT USAGE ON SCHEMA public TO ${TASK_ID}_system; GRANT kvm_system TO ${TASK_ID}_system; GRANT SELECT ON t_instance,t_instance_spec,t_instance_placement,t_instance_status,t_operation,t_node,t_node_certificate TO kvm_system; GRANT UPDATE (observed_generation,observed_state,conditions) ON t_instance_status TO kvm_system; GRANT SELECT,UPDATE ON t_image TO kvm_system; GRANT SELECT,INSERT,UPDATE,DELETE ON t_image_replica TO kvm_system; GRANT SELECT ON t_system_setting TO kvm_system"
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d "$TASK_ID" -c "GRANT SELECT,INSERT,UPDATE,DELETE ON t_instance_placement TO ${TASK_ID}_app; GRANT SELECT,INSERT,UPDATE ON t_node_allocation,t_image_use TO ${TASK_ID}_app; GRANT SELECT,INSERT,UPDATE,DELETE ON t_image, t_system_setting, t_image_replica TO ${TASK_ID}_app; GRANT UPDATE (image_pool) ON t_node TO ${TASK_ID}_app"
# Test fixtures expect a clean tenant ledger; seed repeatability checked above.
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d "$TASK_ID" -c 'DELETE FROM t_project; DELETE FROM t_tenant'
runuser -u postgres -- env KVM_SYSTEM_TEST_ROLE="$KVM_SYSTEM_TEST_ROLE" KVM_SYSTEM_TEST_URL="$KVM_SYSTEM_TEST_URL" KVM_NODE_IDENTITY_TEST_ROLE="$KVM_NODE_IDENTITY_TEST_ROLE" KVM_NODE_IDENTITY_TEST_URL="$KVM_NODE_IDENTITY_TEST_URL" KVM_REAL_DOMAIN="$REAL_DOMAIN" KVM_LIBVIRT_URI="$LIBVIRT_URI" KVM_GO_AGENT="$GO_AGENT" PYTHONDONTWRITEBYTECODE=1 KVM_TEST_DATABASE_URL="$KVM_TEST_DATABASE_URL" KVM_MIGRATION_DATABASE_URL="$KVM_MIGRATION_DATABASE_URL" PYTEST_ADDOPTS="-p no:cacheprovider --cov=app --cov-report=term --cov-fail-under=0" make check-db
runuser -u postgres -- env KVM_MIGRATION_DATABASE_URL="$KVM_MIGRATION_DATABASE_URL" .venv/bin/python -m alembic downgrade base
runuser -u postgres -- env KVM_MIGRATION_DATABASE_URL="$KVM_MIGRATION_DATABASE_URL" .venv/bin/python -m alembic upgrade head
REMOTE

if [ -n "${KVM_DB_COVERAGE_FILE:-}" ]; then
  "${SSH[@]}" "$HOST" "cat '$REMOTE_DIR/.coverage'" > "${KVM_DB_COVERAGE_FILE}.incoming"
  mv "${KVM_DB_COVERAGE_FILE}.incoming" "$KVM_DB_COVERAGE_FILE"
fi
