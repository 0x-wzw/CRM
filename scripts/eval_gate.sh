#!/bin/sh
# CI gate: extraction eval must pass before prompt/pipeline changes land.
set -e
cd "$(dirname "$0")/.."
PYTHONPATH=src .venv/bin/python -m crm_mcp.eval_harness --replay --gate
