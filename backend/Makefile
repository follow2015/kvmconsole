PYTHON := .venv/bin/python
export KVM_TEST_ENTRY ?= make
export KVM_GATE_SCOPE ?= full
.PHONY: test test-fast test-one check-contract check-docs check-secrets lint lint-fix fmt check-fmt check-types check-coverage check-all gen-api gen-proto
test:
	$(PYTHON) -m pytest tests/ -q
test-fast:
	$(PYTHON) -m pytest -m smoke -q
test-one:
	$(PYTHON) -m pytest -q $(F)
check-contract:
	$(PYTHON) scripts/check_openapi.py
check-docs:
	$(PYTHON) scripts/check_doc_refs.py
check-secrets:
	$(PYTHON) scripts/scan_secrets.py --self-test
	$(PYTHON) scripts/scan_secrets.py
lint:
	$(PYTHON) -m ruff check .
lint-fix:
	$(PYTHON) -m ruff check . --fix
fmt:
	$(PYTHON) -m ruff format .
check-fmt:
	$(PYTHON) -m ruff format --check .
check-types:
	$(PYTHON) -m pyright
check-coverage:
	$(PYTHON) -m pytest tests/ -q --cov=app --cov-report=term --cov-fail-under=0
	@if [ -n "$(KVM_DB_COVERAGE_FILE)" ]; then cp .coverage .coverage.local; $(PYTHON) -m coverage combine --keep .coverage.local "$(KVM_DB_COVERAGE_FILE)"; fi
	$(PYTHON) -m coverage report --fail-under=70
check-all:
	$(MAKE) test check-contract check-docs check-secrets lint check-fmt check-types check-coverage
gen-api:
	$(PYTHON) scripts/export_openapi.py

.PHONY: migrate seed check-db
migrate:
	$(PYTHON) -m alembic upgrade head
seed:
	$(PYTHON) -m scripts.seed_foundation
check-db:
	KVM_REQUIRE_DB_TESTS=1 $(PYTHON) -m pytest tests/test_database.py tests/test_operations.py tests/test_auth.py tests/test_node_identity.py tests/test_report_listener.py tests/test_enrollment_listener.py tests/test_node_sync.py tests/test_worker_e2e.py tests/test_reconcile_tool.py tests/test_worker_faults.py tests/test_instance_lifecycle.py tests/test_images.py tests/test_image_sync.py tests/test_image_gating.py tests/test_go_agent_wire.py tests/test_go_agent_real_domain.py -q

gen-proto:
	scripts/gen_proto.sh
