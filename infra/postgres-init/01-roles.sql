-- Runtime role creation for the PostgreSQL containers (MVP-006, plan 4.2).
--
-- Mounted read-only at /docker-entrypoint-initdb.d in compose.yaml and compose.test.yaml.
-- The official entrypoint runs it once, on an empty data directory, as the superuser POSTGRES_USER
-- (dkms) against POSTGRES_DB (dkms). `make migrate` re-applies it to an existing dev volume.
-- It is idempotent: it creates or re-sets the role.
--
-- The password is read from the environment variable DKMS_RUNTIME_DB_PASSWORD (psql \getenv).
-- Dev/test values are placeholders only (see docs/environment.md).
--
-- Roles: dkms (migrator, schema owner) owns all objects. dkms_runtime is the API/worker role:
-- LOGIN, no superuser, no CREATEDB, no CREATEROLE, no replication, no RLS bypass. Its table
-- privileges are granted by migration 0001 (column-level where mutation is allowed).
-- It is granted no CREATE on schema public: PostgreSQL 15+ already withholds it, and the
-- REVOKE below makes that explicit for databases created from older templates.

\getenv dkms_runtime_pw DKMS_RUNTIME_DB_PASSWORD

-- Create or reset the runtime role. \gexec runs the statement chosen by the CASE expression.
SELECT CASE
         WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dkms_runtime')
         THEN format('ALTER ROLE dkms_runtime WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L', :'dkms_runtime_pw')
         ELSE format('CREATE ROLE dkms_runtime WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L', :'dkms_runtime_pw')
       END
\gexec

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO dkms_runtime;
