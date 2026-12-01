#!/usr/bin/env bash
set -euo pipefail
# Production migration runner — destructive drops are irreversible.
PROD_DB_URL="${PROD_DB_URL:-postgres://prod-db.internal:5432/billing}"
echo "Applying migrations to ${PROD_DB_URL}..."
psql "${PROD_DB_URL}" -f migrations/004_users.sql
