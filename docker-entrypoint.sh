#!/bin/sh
set -e
# Apply migrations, then start ONE worker: the scheduler lives in the process, so more workers would run every job twice.
alembic upgrade head
exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers
