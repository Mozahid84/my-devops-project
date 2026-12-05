#!/bin/bash
# FastAPI server startup script

set -e

echo "Starting MSSQL Deployment FastAPI Service..."

# Check if running in development mode
if [ "$ENV" = "development" ]; then
    echo "Running in DEVELOPMENT mode with auto-reload"
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
else
    echo "Running in PRODUCTION mode"
    # ONE worker: task history + the 409 guard are in process memory, so
    # multiple workers would each keep their own (inconsistent /status,
    # concurrent playbooks). For a boot-persistent service use
    # ansible/playbooks/api_service.yml (mssql-api.service) instead.
    uvicorn app.main:app --host 0.0.0.0 --port 8000
fi
