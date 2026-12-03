#!/usr/bin/env bash
# Disposable database gate against any PostgreSQL reachable through the standard PG* variables.
# The connecting role must be able to create databases and roles; nothing pre-existing is touched.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${PGHOST:?PGHOST required}" "${PGPORT:?PGPORT required}" "${PGUSER:?PGUSER required}"
PYTHON="${PYTHON:-.venv/bin/python}"
TASK_ID="kvm_local_$(date +%Y%m%d%H%M%S)_${RANDOM}"
ROLES=("${TASK_ID}_app" "${TASK_ID}_identity" "${TASK_ID}_system")

cleanup() {
  psql -d postgres -qX -c "DROP DATABASE IF EXISTS ${TASK_ID} WITH (FORCE)" >/dev/null 2>&1 || true
  for role in "${ROLES[@]}"; do
    psql -d postgres -qX -c "DROP ROLE IF EXISTS ${role}" >/dev/null 2>&1 || true
  done
}
trap cleanup EXIT

psql -d postgres -qX -v ON_ERROR_STOP=1 -c "CREATE DATABASE ${TASK_ID} ENCODING 'UTF8' TEMPLATE template0"
for role in "${ROLES[@]}"; do
  psql -d postgres -qX -v ON_ERROR_STOP=1 -c "CREATE ROLE ${role} NOLOGIN NOSUPERUSER NOBYPASSRLS"
done

BASE="postgresql+psycopg://${PGUSER}@${PGHOST}:${PGPORT}/${TASK_ID}"
export KVM_MIGRATION_DATABASE_URL="${BASE}"
export KVM_TEST_DATABASE_URL="${BASE}?options=-c%20role%3D${TASK_ID}_app"
export KVM_NODE_IDENTITY_TEST_ROLE="${TASK_ID}_identity"
export KVM_SYSTEM_TEST_ROLE="${TASK_ID}_system"
export KVM_SYSTEM_TEST_URL="${BASE}?options=-c%20role%3D${TASK_ID}_system"
export KVM_NODE_IDENTITY_TEST_URL="${BASE}?options=-c%20role%3D${TASK_ID}_identity"

"${PYTHON}" -m alembic upgrade head
"${PYTHON}" -m alembic upgrade head
"${PYTHON}" -m scripts.seed_foundation
"${PYTHON}" -m scripts.seed_foundation
psql -d "${TASK_ID}" -qX -v ON_ERROR_STOP=1 \
  -v app="${TASK_ID}_app" -v identity="${TASK_ID}_identity" \
  -v system="${TASK_ID}_system" -f scripts/db_grants.sql
# Fixtures expect an empty tenant ledger; seed repeatability was checked above.
psql -d "${TASK_ID}" -qX -v ON_ERROR_STOP=1 -c 'DELETE FROM t_project; DELETE FROM t_tenant'

PYTEST_ADDOPTS="-p no:cacheprovider ${PYTEST_ADDOPTS:-}" make check-db
"${PYTHON}" -m alembic downgrade base
"${PYTHON}" -m alembic upgrade head
