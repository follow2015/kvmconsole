#!/usr/bin/env bash
# Regenerate the Python stubs from ../proto; OUT overrides the destination (used by the drift test).
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-.venv/bin/python}"
OUT="${OUT:-app/agent}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
"$PYTHON" -m grpc_tools.protoc -I ../proto --python_out="$WORK" --grpc_python_out="$WORK" \
  --pyi_out="$WORK" ../proto/agent/v1/agent.proto
mkdir -p "$OUT"
for f in agent_pb2.py agent_pb2.pyi agent_pb2_grpc.py; do
  sed 's/^from agent\.v1 import agent_pb2 as/from app.agent import agent_pb2 as/' "$WORK/agent/v1/$f" > "$OUT/$f"
done
