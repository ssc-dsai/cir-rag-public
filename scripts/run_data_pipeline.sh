#!/bin/bash
# Run the full data processing pipeline locally
# Uses .env for database and OpenAI credentials
#
# Usage:
#   ./scripts/run_data_pipeline.sh                      # all steps
#   ./scripts/run_data_pipeline.sh --steps entities --limit 10  # test run
#   ./scripts/run_data_pipeline.sh --steps clustering labeling

set -e

# Disable --user install which conflicts with virtualenv
export PIP_USER=false

. ./scripts/load_python_env.sh

echo "=== Data Processing Pipeline (Local) ==="
echo ""

.venv/bin/python ./scripts/run_data_pipeline.py "$@"
