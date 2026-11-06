-- Revision 0004: serialize the publication pointer checks of 0003 on the version (MVP-008 follow-up).
--
-- 0003 checks (a) active generation is READY, (b) search pointer names a version whose active
-- generation is READY, and (c) a searched version keeps its READY active generation. Each one
-- reads related rows without a lock. Under READ COMMITTED, a transaction that sets
-- documents.search_version_id = V and a transaction that sets V.active_index_generation_id = NULL
-- can each pass its check before the other commits, so both commit (write skew).
--
-- Fix: each function takes the same transaction-scoped advisory lock first, keyed on the version:
--   'dkms_pub:' || tenant_id || ':' || version_id
-- The lock is exclusive and is released at COMMIT or ROLLBACK. Each function reads its state after
-- taking the lock, so the second checker sees the first checker's committed work (READ COMMITTED
-- takes a new snapshot for each statement). The triggers are unchanged: CREATE OR REPLACE keeps the
-- function names and the trigger definitions from 0003.
--
-- Limits: this only protects these three checks. Application code must not rely on it for other
-- invariants. Transactions that lock several versions can deadlock; PostgreSQL detects that and
-- aborts one of them.

-- (a) Same body as 0003, plus the lock on the version being checked.
CREATE OR REPLACE FUNCTION dkms_check_version_active_generation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  current_active uuid;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtextextended('dkms_pub:' || NEW.tenant_id::text || ':' || NEW.id::text, 0));
  SELECT v.active_index_generation_id INTO current_active
  FROM document_versions v
  WHERE v.tenant_id = NEW.tenant_id AND v.id = NEW.id;
  IF current_active IS NOT NULL AND NOT EXISTS (
    SELECT 1
    FROM index_generations g
    WHERE g.tenant_id = NEW.tenant_id
      AND g.document_id = NEW.document_id
      AND g.document_version_id = NEW.id
      AND g.id = current_active
      AND g.status = 'READY'
  ) THEN
    RAISE EXCEPTION USING
      MESSAGE = 'active_index_generation_id must reference a READY generation of the same version',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END;
$$;

-- (b) The version is the one the pointer names at check time. That value is the NEW pointer unless
-- the transaction changed the pointer again; the documents row is locked by this transaction, so
-- it cannot change under the check. The lock is taken before the version's state is read.
CREATE OR REPLACE FUNCTION dkms_check_document_search_version()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  current_search uuid;
  version_active uuid;
  version_status text;
BEGIN
  SELECT d.search_version_id INTO current_search
  FROM documents d
  WHERE d.tenant_id = NEW.tenant_id AND d.id = NEW.id;
  IF current_search IS NULL THEN
    RETURN NULL;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('dkms_pub:' || NEW.tenant_id::text || ':' || current_search::text, 0));
  SELECT v.active_index_generation_id, g.status INTO version_active, version_status
  FROM document_versions v
  LEFT JOIN index_generations g
    ON g.tenant_id = v.tenant_id
   AND g.document_id = v.document_id
   AND g.document_version_id = v.id
   AND g.id = v.active_index_generation_id
  WHERE v.tenant_id = NEW.tenant_id
    AND v.document_id = NEW.id
    AND v.id = current_search;
  IF NOT FOUND THEN
    RETURN NULL;
  END IF;
  IF version_active IS NULL OR version_status IS DISTINCT FROM 'READY' THEN
    RAISE EXCEPTION USING
      MESSAGE = 'search_version_id must reference a version whose active index generation is READY',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END;
$$;

-- (c, reverse) Same body as 0003, with the lock taken before the search pointers are read.
CREATE OR REPLACE FUNCTION dkms_check_unpublish_searched_version()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  current_active uuid;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtextextended('dkms_pub:' || NEW.tenant_id::text || ':' || NEW.id::text, 0));
  IF EXISTS (
    SELECT 1
    FROM documents d
    WHERE d.tenant_id = NEW.tenant_id AND d.search_version_id = NEW.id
  ) THEN
    SELECT v.active_index_generation_id INTO current_active
    FROM document_versions v
    WHERE v.tenant_id = NEW.tenant_id AND v.id = NEW.id;
    IF current_active IS NULL OR NOT EXISTS (
      SELECT 1
      FROM index_generations g
      WHERE g.tenant_id = NEW.tenant_id
        AND g.document_id = NEW.document_id
        AND g.document_version_id = NEW.id
        AND g.id = current_active
        AND g.status = 'READY'
    ) THEN
      RAISE EXCEPTION USING
        MESSAGE = 'cannot unpublish a version that is the search version of its document',
        ERRCODE = 'integrity_constraint_violation';
    END IF;
  END IF;
  RETURN NULL;
END;
$$;
