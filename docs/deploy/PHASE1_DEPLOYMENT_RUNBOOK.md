# Phase 1 production deployment runbook

Status: prepared, NOT executed. Every step that touches production needs the
owner's explicit approval. Nothing here re-enables the Supabase Data API.

Scope: migrations 0019 (admin audit log), 0020 (audit log RLS) and 0021
(production database hardening), session-token digests, admin operations,
and CI. Migrations run automatically when the backend starts, each in its
own transaction, on the backend's own connection.

## 0. Decision on record

Migration 0021 revokes every privilege on backend objects in `public` from
`anon`, `authenticated` and `service_role`, and is kept unchanged. The
backend uses direct PostgreSQL connections and the Data API is disabled.
Any future integration gets narrowly scoped grants in a new migration,
never broad privileges.

## 1. `service_role` dependency check

| Check | Result | How |
|---|---|---|
| Application code uses a Supabase client, REST, GraphQL or Edge Function URL | None found | Repository search (`supabase-js`, `@supabase/`, `createClient(`, `/rest/v1`, `/functions/v1`, `service_role`) |
| Supabase API keys configured for the app | None | `.env.example` lists `SUPABASE_URL`, `SUPABASE_ANON_KEY` and `SUPABASE_SERVICE_ROLE_KEY` empty with "leave empty"; local `.env` defines none (checked set/empty only) |
| Edge Functions in the repository | None | No `supabase/` or `functions/` directory |
| Database-scheduled jobs (`pg_cron`) | None possible | Extension not installed (read-only audit, 2026-12-18) |
| Database webhooks (`pg_net`) | None possible | Extension not installed (same audit) |
| Scheduled jobs in the repository | None | Only workflow is `ci.yml` (push/PR, no schedule); `vercel.json` has no crons; no Procfile or railway config |
| `service_role` activity in the database | None recorded | `pg_stat_statements` since 2026-08-24: no statements as `service_role`; `service_role` cannot log in (NOLOGIN) |
| Supabase Auth or Storage in use | No | 0 Auth users; both use their own admin roles and schemas, which 0021 does not touch |

Limits of this evidence:
- `pg_stat_statements` evicted entries 11 times, so very rare statements
  could have been dropped.
- Edge Functions, Supabase Cron and external integrations configured in
  dashboards are not visible from the repository or the database.

**Owner must confirm before deploy (dashboard only, read-only):**
1. Supabase → Edge Functions: no functions deployed, or none reads tables
   in `public`.
2. Supabase → Integrations / Cron and Database → Webhooks: nothing
   configured.
3. Supabase → Project Settings → API keys: note whether the service_role
   key was ever handed to a third-party tool (Zapier, Make, Retool,
   n8n, analytics). If so, that tool loses access to `public` after 0021.
   Rotate the key if its use is unknown.
4. Railway → project: no cron service or second service besides the
   backend that reads this database.

Even if a dependency exists, with the Data API disabled any HTTP client
using the service_role key is already failing, and a direct connection
logs in as `postgres`, not `service_role`.

## 2. Pre-deploy checklist

1. Railway backend `MIE_PG_DSN` (or `DATABASE_URL`) user is
   `postgres.<project-ref>`, the owner of every table in `public`. With
   another user, 0021 secures nothing and logs WARNINGs.
2. Railway deploys from `main`. `main` is an ancestor of
   `reconcile/main-into-repair-clean`, so the merge is a fast-forward.
3. `MIE_ADMIN_EMAILS` set on Railway (comma-separated). Without it the
   built-in fallback admin address applies and a warning is logged.
4. `MIE_CORS_ORIGINS` includes the Vercel production origin if it differs
   from the built-in default.
5. Supabase backup taken, or point-in-time-recovery restore point noted.
6. CI green on the pull request.

## 3. Deployment sequence

1. Commit on the branch and push it; open a PR into `main`; wait for CI.
2. Fast-forward `main`. Railway builds and starts the backend.
3. On startup the backend applies 0019, 0020 and 0021. Expected log line:
   `0021: schema public, role postgres: RLS enabled on 30 table(s);
   privileges revoked on N object(s); 0 skipped`. Any `WARNING ... not
   owned` line means a table was left unsecured: stop and investigate.
4. `GET /api/v1/health` returns `schema_version: 21`.
5. Run the verification SQL in section 4 (read-only).
6. Deploy the frontend on Vercel (build `node scripts/inject-config.mjs`,
   output `dist`). Sign in and open: dashboard, stations, DJs, industry
   targets, plans, outreach, profile, and Admin Chamber as an admin.
7. Optional, with approval: convert remaining raw session tokens.
   `python scripts/hash_legacy_sessions.py --dsn "$MIE_PG_DSN"` (dry run,
   counts only), then the same with `--apply`. It refuses to run while
   migrations are pending. Not required: sessions convert on first use.

## 4. Post-deploy verification SQL (read-only)

Run as the backend's database user. Tested on a disposable PostgreSQL 16
database migrated to version 21.

```sql
-- MIE post-deploy verification for migration 0021. READ ONLY.
BEGIN READ ONLY;

-- 1. Migration state: expect max_version 21, has_audit_log true.
SELECT max(version) AS max_version,
       to_regclass('public.admin_audit_log') IS NOT NULL AS has_audit_log
FROM schema_migrations;

-- 2. RLS coverage in public: expect rls_off = 0, forced = 0.
SELECT count(*) AS tables,
       count(*) FILTER (WHERE c.relrowsecurity)     AS rls_on,
       count(*) FILTER (WHERE NOT c.relrowsecurity) AS rls_off,
       count(*) FILTER (WHERE c.relforcerowsecurity) AS forced
FROM pg_class c
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p');

-- 3. Tables still without RLS (expect no rows) and their owners.
SELECT c.relname, pg_get_userbyid(c.relowner) AS owner
FROM pg_class c
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
  AND NOT c.relrowsecurity
ORDER BY 1;

-- 4. Any privilege held by the API roles or PUBLIC on public tables,
--    views or sequences (expect no rows).
SELECT c.relname, c.relkind, a.grantee, a.privilege_type
FROM pg_class c
CROSS JOIN LATERAL aclexplode(c.relacl) AS x
CROSS JOIN LATERAL (SELECT CASE WHEN x.grantee = 0 THEN 'PUBLIC'
                                ELSE pg_get_userbyid(x.grantee) END AS grantee,
                           x.privilege_type) AS a
WHERE c.relnamespace = 'public'::regnamespace
  AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
  AND a.grantee IN ('anon', 'authenticated', 'service_role', 'PUBLIC')
ORDER BY 1, 3, 4;

-- 5. Default privileges in public that still grant the API roles.
--    Expect rows only for supabase_admin (outside 0021's reach), none for
--    the backend's table owner.
SELECT pg_get_userbyid(d.defaclrole) AS creator, d.defaclobjtype AS objtype,
       pg_get_userbyid(x.grantee) AS grantee, x.privilege_type
FROM pg_default_acl d
CROSS JOIN LATERAL aclexplode(d.defaclacl) AS x
WHERE d.defaclnamespace = 'public'::regnamespace
  AND x.grantee <> 0
  AND pg_get_userbyid(x.grantee) IN ('anon', 'authenticated', 'service_role')
ORDER BY 1, 2, 3, 4;

-- 6. Schema privileges: expect usage true, create false for each role.
SELECT r.rolname,
       has_schema_privilege(r.oid, 'public', 'USAGE')  AS usage,
       has_schema_privilege(r.oid, 'public', 'CREATE') AS "create"
FROM pg_roles r
WHERE r.rolname IN ('anon', 'authenticated', 'service_role')
ORDER BY 1;

-- 7. Sessions: counts only. raw_sessions falls as users return.
SELECT count(*) FILTER (WHERE session_token LIKE 'sha256:%')     AS digest_sessions,
       count(*) FILTER (WHERE session_token NOT LIKE 'sha256:%') AS raw_sessions
FROM user_sessions;

ROLLBACK;
```

Expected: version 21 and audit log present; `rls_off = 0`, `forced = 0`;
queries 3 and 4 return no rows; query 5 returns no rows for the backend
owner (rows for `supabase_admin` may remain); USAGE true and CREATE false
for every API role.

## 5. Rollback

- Application: redeploy the previous Railway deployment. Sessions already
  converted to digests are not recognised by the old code, so those users
  sign in again. No data is lost.
- Database: 0019–0021 only add a table, policies, RLS flags and revokes.
  The old code runs against the hardened schema as the table owner, so
  rolling back the database is not needed. Do not re-grant broad privileges
  to the API roles.

## 6. Gmail token remediation (manual, owner only)

1. The affected user opens Google Account → Security → Third-party apps
   with account access, selects MIE, and removes access.
2. In MIE, disconnect Google on the profile page. This deletes the stored
   tokens for that user.
3. If exposure of the OAuth client is suspected, rotate the client secret
   in Google Cloud Console → Credentials, then update
   `GOOGLE_CLIENT_SECRET` on Railway and redeploy.
4. Never copy, print or paste token values while doing this.
