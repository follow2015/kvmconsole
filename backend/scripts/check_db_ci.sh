#!/usr/bin/env bash
# CI runner must provide native PostgreSQL 18 and an isolated disposable database.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${KVM_MIGRATION_DATABASE_URL:?required}"
: "${KVM_TEST_DATABASE_URL:?required}"
make migrate seed
make migrate seed
KVM_REQUIRE_DB_TESTS=1 make check-all
make check-db
.venv/bin/python -m alembic downgrade base
make migrate
