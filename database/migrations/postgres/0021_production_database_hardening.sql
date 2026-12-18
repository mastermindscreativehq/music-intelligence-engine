-- 0021: lock the application schema away from Supabase's API roles.
--
-- On Supabase, the API roles anon, authenticated and service_role can be
-- granted every privilege on application tables, and Supabase's default
-- privileges grant the same to every table the backend creates later.
-- The application never uses the Data API (it connects directly, as the
-- role that owns these tables), so none of those grants is needed.
--
-- What this migration does, in the schema the migrations run in
-- (current_schema(): `public` in production, an isolated schema in tests):
--
-- 1. ENABLE ROW LEVEL SECURITY on every table the running role owns.
--    Not FORCE, and no policies are added or removed. The running role IS
--    the backend role (PostgresStorage applies migrations at startup on
--    its own connection), and a table's owner is exempt from non-forced
--    RLS, so the backend's own access cannot change. A table it does not
--    own cannot be altered by it anyway; such a table is skipped with a
--    WARNING instead of failing the migration.
-- 2. REVOKE every privilege (SELECT, INSERT, UPDATE, DELETE, TRUNCATE,
--    REFERENCES, TRIGGER, ...) on every table, view, sequence and function
--    the running role owns in the schema, from anon, authenticated,
--    service_role and PUBLIC (functions: from the API roles only), and
--    CREATE on the schema from the API roles when the running role owns
--    the schema. Objects it does not own are skipped with a WARNING:
--    PostgreSQL rejects a REVOKE on an object the caller holds no
--    privilege on, and a schema-wide REVOKE would fail the whole migration
--    (and the backend's startup) because of one foreign object.
--    USAGE on the schema is kept: it only resolves names and grants no
--    access to any object; Supabase components expect it.
--    service_role is included because nothing in the application uses it
--    and it bypasses RLS, so its grants were the only barrier.
-- 3. ALTER DEFAULT PRIVILEGES for the running role (the role that creates
--    every future application table) so new tables, sequences and functions
--    no longer start out granted to the API roles. Default privileges
--    belong to the role that creates objects: entries held by other roles
--    (e.g. supabase_admin) are not changed, and do not apply to tables the
--    backend creates.
--
-- No data is read, changed or deleted; no table, column or policy is
-- dropped. The runner applies the file in one transaction, so it applies
-- completely or not at all. Every statement is idempotent: re-running the
-- file is a no-op. Roles that do not exist (plain PostgreSQL) are skipped.

DO $$
DECLARE
    target_schema text := current_schema();
    schema_oid    oid;
    api_roles     text[];
    grantee       text;
    obj           record;
    secured       integer := 0;
    revoked       integer := 0;
    skipped       integer := 0;
BEGIN
    IF target_schema IS NULL THEN
        RAISE EXCEPTION '0021: no current schema; refusing to guess the target';
    END IF;
    SELECT n.oid INTO schema_oid FROM pg_catalog.pg_namespace n WHERE n.nspname = target_schema;

    SELECT coalesce(array_agg(r.rolname ORDER BY r.rolname), ARRAY[]::text[]) INTO api_roles
    FROM pg_catalog.pg_roles r
    WHERE r.rolname IN ('anon', 'authenticated', 'service_role');

    -- 1 + 2. Tables, views and sequences.
    FOR obj IN
        SELECT c.oid::regclass AS name, c.relkind,
               pg_has_role(current_user, c.relowner, 'USAGE') AS owned
        FROM pg_catalog.pg_class c
        WHERE c.relnamespace = schema_oid
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
        ORDER BY c.relkind, c.relname
    LOOP
        IF NOT obj.owned THEN
            skipped := skipped + 1;
            RAISE WARNING '0021: % is not owned by %; left unchanged', obj.name, current_user;
            CONTINUE;
        END IF;
        IF obj.relkind IN ('r', 'p') THEN
            EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', obj.name);
            secured := secured + 1;
        END IF;
        FOREACH grantee IN ARRAY array_append(api_roles, 'PUBLIC') LOOP
            EXECUTE format('REVOKE ALL ON %s %s FROM %s',
                           CASE WHEN obj.relkind = 'S' THEN 'SEQUENCE' ELSE 'TABLE' END,
                           obj.name,
                           CASE WHEN grantee = 'PUBLIC' THEN 'PUBLIC'
                                ELSE quote_ident(grantee) END);
        END LOOP;
        revoked := revoked + 1;
    END LOOP;

    -- 2. Functions (EXECUTE): from the API roles only.
    FOR obj IN
        SELECT p.oid::regprocedure AS name, p.prokind,
               pg_has_role(current_user, p.proowner, 'USAGE') AS owned
        FROM pg_catalog.pg_proc p
        WHERE p.pronamespace = schema_oid
    LOOP
        IF NOT obj.owned THEN
            skipped := skipped + 1;
            RAISE WARNING '0021: function % is not owned by %; left unchanged', obj.name, current_user;
            CONTINUE;
        END IF;
        FOREACH grantee IN ARRAY api_roles LOOP
            EXECUTE format('REVOKE ALL ON %s %s FROM %I',
                           CASE WHEN obj.prokind = 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END,
                           obj.name, grantee);
        END LOOP;
        revoked := revoked + 1;
    END LOOP;

    -- 2. Schema CREATE, when this role owns the schema.
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n
               WHERE n.oid = schema_oid AND pg_has_role(current_user, n.nspowner, 'USAGE')) THEN
        FOREACH grantee IN ARRAY api_roles LOOP
            EXECUTE format('REVOKE CREATE ON SCHEMA %I FROM %I', target_schema, grantee);
        END LOOP;
    ELSE
        RAISE WARNING '0021: schema % is not owned by %; schema privileges left unchanged',
            target_schema, current_user;
    END IF;

    -- 3. Future objects created by this role start with no API grants.
    FOREACH grantee IN ARRAY api_roles LOOP
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'REVOKE ALL ON TABLES FROM %I', target_schema, grantee);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'REVOKE ALL ON SEQUENCES FROM %I', target_schema, grantee);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I '
                       'REVOKE ALL ON FUNCTIONS FROM %I', target_schema, grantee);
    END LOOP;

    RAISE NOTICE '0021: schema %, role %: RLS enabled on % table(s); privileges revoked on % object(s); % skipped',
        target_schema, current_user, secured, revoked, skipped;
    IF secured = 0 THEN
        RAISE WARNING '0021: % owns no table in schema %; nothing was secured',
            current_user, target_schema;
    END IF;
END
$$;
