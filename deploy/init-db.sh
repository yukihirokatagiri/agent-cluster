#!/bin/sh
set -eu
export AC_APP_PASSWORD="$(cat /run/secrets/db-password)"
psql -X -qAt -v ON_ERROR_STOP=1 --username postgres --dbname agentcluster <<'SQL'
\getenv app_password AC_APP_PASSWORD
BEGIN;
SELECT pg_advisory_xact_lock(510029813);
SELECT format('CREATE ROLE agentcluster LOGIN PASSWORD %L', :'app_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'agentcluster') \gexec
GRANT CONNECT ON DATABASE agentcluster TO agentcluster;
GRANT USAGE, CREATE ON SCHEMA public TO agentcluster;
COMMIT;
SQL
