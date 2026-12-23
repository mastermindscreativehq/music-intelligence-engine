# Radio Station Intelligence release checklist (`feat/radio-intelligence`)

**Prepared, NOT executed.** Nothing in this file has been run against
production. Follow the steps in order; do not start a step until the one
before it is complete. Each blank (`______`) is filled in by the operator.

Scope: migrations 0022 (radio intelligence) and 0023 (reservation
settlements), the rolling 168-hour SerpAPI budget, stale-reservation
settlement, radio rotation, and the station n8n workflow.

## Order at a glance

| Step | Action | Changes production? |
| --- | --- | --- |
| 1 | Stranded-job inventory, first run | No (read-only) |
| 2 | Fresh database backup, restore-tested | No |
| 3 | Verify Railway, Vercel and n8n settings; export the old n8n workflow | Only if a value must be corrected |
| 4 | Verify the live SerpAPI key | Only if the key must be replaced |
| 5 | Create the release commit, push the feature branch, CI green | No (confirm in step 3) |
| 6 | Stranded-job inventory, second run, then immediately deploy Railway from that exact commit | **Yes: backend and migrations** |
| 7 | Verify the backend through the API | No |
| 8 | Merge to `main`, verify Vercel | **Yes: frontend** |
| 9 | Settle eligible stranded reservations | **Yes: permanent records** |
| 10 | Replace and test the n8n station workflow | **Yes: uses real searches** |
| 11 | Final verification and release record | No |

Rules for the whole release:

- **Everything before step 1 and in steps 1 to 5 is a prerequisite.** Do not
  deploy (step 6) while any of those boxes is empty.
- **Do not merge to `main` before step 7 has passed.** The new admin screens
  call routes that return 404 on the old backend.
- Never paste keys, tokens, database URLs or session tokens into this file,
  chat, tickets or logs.
- "Expected" values below come from project records, not from a live check.
  They count as verified only when the operator confirms them in the relevant
  dashboard and ticks the box.
- If a rollback trigger occurs (see Rollback), stop and roll back. Do not
  continue to the next step.

## Before step 1: people, rollback evidence and admin access

### People

- [ ] Release operator: ______
- [ ] Designated production owner, the only person who can authorize a
      database restore: ______

### Accept the limited rollback evidence

A rollback puts the old backend (`442fa36`) on a database at schema version 23.
**Only two things were tested in that combination, on a disposable database:
the old storage code starts, and it reads jobs, including settled ones.**
Sign-in, station and DJ pages, outreach, admin actions, running discovery and
every other write were NOT tested on schema 23 with the old backend.

- [ ] The production owner accepts this limited evidence for the release. Name,
      date and time (UTC): ______
- [ ] If it is not accepted, stop: test the missing areas on a disposable
      database before continuing.

### Safe admin access (used in steps 7, 10 and 11)

The API checks need an administrator session. Use the session already held by
the signed-in browser, so the token is never displayed, copied or stored
anywhere else.

- [ ] An administrator can sign in to the production console and open the
      Admin Chamber.
- [ ] The operator has read the rules and the snippet below.

Rules:

- Never print, paste, commit or log a session token. Do not put it in a
  terminal, a file, an API client, this checklist, chat or a ticket.
- Do not share screenshots, recordings or HAR exports of the browser's Network
  or Application/Storage tabs: they contain the token.
- Use a private computer and a browser profile without untrusted extensions.
- Paste only this reviewed snippet into the browser console, never code from
  another source.

How to run the check: sign in to the production console as an administrator,
open the browser developer tools on that page, and run this in the Console tab.
It only reads. It sends the token only to the backend the console already uses,
and prints only status codes, counts and budget numbers.

```js
(async () => {
  const { API_BASE_URL } = await import("/js/config.js");
  const get = async (path) => {
    const r = await fetch(API_BASE_URL + path, {
      headers: { Authorization: "Bearer " + localStorage.getItem("mie_auth_token") },
    });
    const body = await r.json().catch(() => null);
    console.log(r.status, path);
    return (body && body.data) || {};
  };
  const b = (await get("/api/v1/admin/serpapi/usage")).budget || {};
  const show = ["daily_cap", "weekly_allowance", "cycle_allowance", "cycle_start",
    "used_today", "used_rolling_168h", "used_cycle", "weekly_room_now",
    "available", "limiting_factor", "unsettled_requests", "blocked_until_settled"];
  console.log(JSON.stringify(Object.fromEntries(show.map((k) => [k, b[k]])), null, 2));
  const res = await get("/api/v1/admin/discovery/reservations");
  console.log("unsettled jobs:", (res.unsettled || []).length,
    "searches counted:", res.unsettled_requests);
  for (const path of ["/api/v1/admin/stations/queue", "/api/v1/admin/vault",
    "/api/v1/admin/audit", "/api/v1/admin/discovery/jobs"]) await get(path);
})();
```

When the release is finished, sign out in the console. Signing out revokes the
session on the server. If a token may have been exposed, sign out immediately
and report it to the production owner.

## 1. Stranded-job inventory: first run (before any production change)

After this release, EVERY SerpAPI ledger row without a finish time counts in
full in the rolling 168-hour budget until an administrator settles it. Old
stranded rows can therefore block searches right after the deploy.

The inventory is run **twice**: now, before any production setting changes,
and again in step 6, after CI has passed and immediately before the deployment.

Run this in the Supabase SQL editor or `psql`. It is read-only: the
transaction refuses writes, and it ends with `ROLLBACK`.

```sql
-- Unfinished (stranded) discovery jobs. READ ONLY: changes nothing.
-- Unfinished = completed_at IS NULL or ''.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL statement_timeout = '30s';

-- 1. Every unfinished job, oldest first.
SELECT
    j.run_id                                             AS job_id,
    j.organization_type                                  AS job_type,
    j.status,
    j.provider,
    j.queries_run                                        AS reserved_searches,
    (j.provider IS NULL OR j.provider = 'serpapi_google') AS counted_in_serpapi_budget,
    j.started_at,
    date_trunc('second', now() - s.started_ts)           AS age,
    round((extract(epoch FROM now() - s.started_ts) / 3600)::numeric, 1) AS age_hours,
    coalesce(now() - s.started_ts >= interval '6 hours', false)
                                                         AS six_hour_threshold_reached
FROM discovery_jobs AS j
CROSS JOIN LATERAL (
    SELECT CASE WHEN j.started_at ~ '^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}'
                THEN j.started_at::timestamptz END       AS started_ts
) AS s
WHERE j.completed_at IS NULL OR j.completed_at = ''
ORDER BY s.started_ts ASC NULLS FIRST, j.run_id;

-- 2. Totals by job type and status, plus one GRAND TOTAL row.
SELECT
    CASE WHEN grouping(j.organization_type) = 1 THEN 'GRAND TOTAL'
         ELSE j.organization_type END                    AS job_type,
    CASE WHEN grouping(j.status) = 1 THEN 'ALL'
         ELSE j.status END                               AS status,
    count(*)                                             AS unfinished_jobs,
    coalesce(sum(j.queries_run), 0)                      AS reserved_searches,
    coalesce(sum(j.queries_run) FILTER (
        WHERE j.provider IS NULL OR j.provider = 'serpapi_google'), 0)
                                                         AS reserved_counted_in_serpapi_budget,
    count(*) FILTER (WHERE now() - s.started_ts >= interval '6 hours')
                                                         AS jobs_past_six_hours,
    min(s.started_ts)                                    AS oldest_started_at
FROM discovery_jobs AS j
CROSS JOIN LATERAL (
    SELECT CASE WHEN j.started_at ~ '^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}'
                THEN j.started_at::timestamptz END       AS started_ts
) AS s
WHERE j.completed_at IS NULL OR j.completed_at = ''
GROUP BY GROUPING SETS ((j.organization_type, j.status), ())
ORDER BY grouping(j.organization_type), 1, 2;

ROLLBACK;
```

Notes:

- Some SQL editors show only the last result. If so, run query 1 and query 2
  separately, each between the same opening lines (`BEGIN` and both
  `SET LOCAL`) and `ROLLBACK`.
- The `GRAND TOTAL` row holds the combined reserved searches. Only
  `reserved_counted_in_serpapi_budget` counts against the limit of 56. A row
  with no provider counts as SerpAPI, as it does in the application.
- A row with an unreadable start time is listed first with an empty age and
  is never shown as past six hours.
- **`six_hour_threshold_reached` does not mean "settle this job".** It only
  means the application would accept a settlement. See step 9.
- Settle nothing in this step.

Record the first run:

- [ ] Date and time (UTC): ______
- [ ] Unfinished jobs: ______
- [ ] Reserved searches, all providers: ______
- [ ] Reserved searches counted in the SerpAPI budget: ______
- [ ] If the counted number is close to or above 56, expect new searches to be
      refused after the deploy until step 9 is done. That is the intended safe
      behavior, not a fault.

## 2. Fresh production database backup

A fresh backup must exist before the production migrations run (step 6).
**Do not use the 19 December 2026 backup as the release backup**: it was taken
before migrations 0019–0021 were applied.

Any method is acceptable if every box below can be ticked. A `pg_dump` file
can be restore-tested locally:

```
pg_dump --format=custom --schema=public --no-owner --no-privileges --file=mie-prod-<UTC timestamp>.dump
pg_restore --list mie-prod-<UTC timestamp>.dump
pg_restore --clean --if-exists --exit-on-error --no-owner --no-privileges --dbname=<disposable LOCAL database> mie-prod-<UTC timestamp>.dump
```

- Use `pg_dump` version 17 or later, over a direct or session-mode connection
  (not the transaction pooler).
- Supply the connection through `PGHOST`, `PGUSER`, `PGDATABASE` and a
  password file, never on the command line.
- `--clean` deletes existing objects in the target. Run the restore test ONLY
  against an empty, disposable local database, never against production.
- `--no-owner --no-privileges` leaves out ownership and grants. The hardening
  from 0021 (revoked API-role privileges) would have to be re-applied after a
  real restore.
- The file contains user data and stored tokens. Keep it outside every Git
  repository, in a private location.

Confirm all of these:

- [ ] The backup finished without errors. Method: ______
      Finished at (UTC): ______
- [ ] Location, size and SHA-256 (or the provider's backup ID): ______
- [ ] It is restorable: a restore into a disposable local database finished
      without errors. If the method cannot be tested this way, the production
      owner accepts that in writing here: ______
- [ ] It covers the current schema, including 0019, 0020 and 0021. In the
      restored copy:
      ```sql
      SELECT version, filename FROM schema_migrations
      WHERE version >= 19 ORDER BY version;          -- expect 19, 20, 21
      ```
      Production is expected to be at 21 before this release. If production
      shows anything else, stop and find out why.
- [ ] It covers the current data: row counts of `organizations`,
      `discovery_jobs` and `admin_audit_log` in the restored copy are
      consistent with production at the time of the backup.
- [ ] If the deployment is postponed, or data worth protecting changed in the
      meantime, take a new backup before the deployment in step 6.

**Restoring this backup is not part of a normal rollback.** It is only for
data corruption or an unrecoverable database failure, and only the designated
production owner can authorize it. See "Database restoration" below.

## 3. Verify production settings

Look first; change only what is wrong. Changing a Railway variable may
restart or redeploy the backend, and a restart can strand running jobs. Make
corrections when no discovery job is running, and avoid the scheduled runs at
06:00 UTC (DJ) and 07:00 UTC (stations).

### Railway variables

| Variable | Required value | Note |
| --- | --- | --- |
| `MIE_SERPAPI_DAILY_REQUEST_BUDGET` | `8` | Last recorded production value was `50`; never use that value again |
| `MIE_SERPAPI_WEEKLY_REQUEST_BUDGET` | `56` | Any rolling 168 hours |
| `MIE_SERPAPI_MONTHLY_REQUEST_BUDGET` | `250` | Per billing cycle; no code default |
| `MIE_SERPAPI_BILLING_CYCLE_DAY` | `16` | No code default |
| `MIE_SERPAPI_RESERVE` | `5` | Also the code default |
| `MIE_RADIO_ASSESSMENT_ENFORCE` | **leave unset** | Turning it on changes "verified" badges and which records are released |
| `MIE_AUTOMATION_TOKEN` | unchanged | Must equal the n8n value |
| `MIE_ADMIN_EMAILS` | set | Settlement and every admin route need an admin |

- [ ] Every value above confirmed in the Railway dashboard.
- [ ] `MIE_RADIO_ASSESSMENT_ENFORCE` is not present.
- [ ] The automation token is the same in Railway and n8n, compared without
      printing, pasting or logging it.

### n8n and the existing station workflow

- [ ] n8n has `MIE_BASE_URL` set to the backend URL, without a trailing slash.
- [ ] Is the existing station workflow active? Yes / No: ______
      Workflow ID: ______
- [ ] **Existing station workflow exported**, for rollback. Location: ______
- [ ] The exported file opens, contains the station workflow, and contains no
      token. (The workflows in this repository read the token from the n8n
      environment. If a token was typed into the workflow itself, keep the
      export private and out of Git.)
- [ ] Do not change, deactivate or replace the workflow yet; that is step 10.

### Railway deployment behavior

Project records (20 December 2026) describe a service pinned to commit
`442fa36` with automatic deployment off. `PHASE1_DEPLOYMENT_RUNBOOK.md` says
Railway deploys from `main`. **Neither has been verified for this release**:

- [ ] Settings → Source: connected branch ______, pinned commit ______,
      automatic deployment on or off ______
- [ ] Previous backend release, for rollback: commit ______ (expected
      `442fa36`), deployment ID ______
- [ ] Replica count is 1 (the migration runner takes no lock across
      processes).
- [ ] Pushing `feat/radio-intelligence` (step 5) will not deploy the backend by
      itself. If it would, turn that off before step 5.
- [ ] Merging to `main` will not deploy the backend by itself, or the operator
      has accepted that step 8 will redeploy it.

### Vercel deployment behavior

Project records say a push to `main` deploys the production frontend
automatically. **Not verified for this release**:

- [ ] Settings → Git: production branch ______, automatic deployment on or
      off ______
- [ ] **Current production deployment ID, for rollback: ______**
      Commit: ______
- [ ] How to pause deployments from `main` was looked up in the dashboard, and
      the exact setting is written here: ______
- [ ] How to return to the previous deployment was looked up in the dashboard,
      and is written here: ______

## 4. Verify the live SerpAPI key (never print or record any part of it)

The reference is the SerpAPI dashboard key, held in the local `.env` (which is
never committed). The live Railway value was previously seen NOT to match and
was never verified since; do not assume it is right.

- [ ] Compare the live value with the local `.env` (run from the project root;
      prints only whether they match, never any characters of the key):
      ```
      railway variables --json | python -I -c "import json,sys;q=chr(34)+chr(39);live=json.load(sys.stdin).get('SERPAPI_API_KEY','');ref=[l.split('=',1)[1].strip().strip(q) for l in open('.env',encoding='utf-8') if l.startswith('SERPAPI_API_KEY=')];print('MATCH' if live and ref and live==ref[-1] else 'NO MATCH')"
      ```
- [ ] Result is `MATCH`. If not, replace the Railway value with the dashboard
      key and run the check again. The restart warning in step 3 applies.

This check makes no SerpAPI request.

## 5. Create the release commit, push the feature branch, pass CI

**Do not merge to `main`, and do not deploy, in this step.**

Release commit:

- [ ] Add the 59 release files **by name**. Do not use `git add -A` or
      `git add .`. New files are easy to miss; they include:
      - `database/migrations/postgres/0022_radio_intelligence.sql`
      - `database/migrations/postgres/0023_discovery_reservation_settlements.sql`
      - `discovery/serpapi_budget.py`, `discovery/radio/assessment.py`,
        `discovery/radio/reassess.py`, `discovery/radio/rotation.py`
      - `frontend/js/views/adminAssessment.js`,
        `frontend/js/views/budgetSummary.js`
      - the new tests and this checklist
- [ ] Before committing, `git diff --cached --name-only` lists exactly the
      release files: no `.env`, `docs/audit/` or `requalify-*.json`.
- [ ] Create the release commit on `feat/radio-intelligence`.
- [ ] `git ls-tree --name-only HEAD database/migrations/postgres/` lists 0021,
      0022 and 0023.
- [ ] The full test suite and the live PostgreSQL 17 tests passed for this
      code. (The live tests need a disposable server with the `anon`,
      `authenticated` and `service_role` roles, never production.)

Push and CI:

- [ ] Push only `feat/radio-intelligence`. Never use `git push --all`: a local
      backup branch contains a private document.
- [ ] CI is green on the pushed commit, and its skipped tests are only the
      expected ones:
      - Three skips that also occur in a full local run: the two
        audited-allowlist tests (the private report is not in Git) and the
        missing-driver check (the PostgreSQL driver is installed).
      - One more that occurs only when a test database is configured for the
        whole run, as in CI:
        `test_every_live_postgres_class_is_gated_on_the_dedicated_dsn`.
      - Between 23:00 and 24:00 UTC only:
        `test_final_weekly_searches_on_the_168_hour_boundary`.

      Any other skip must be explained before continuing. Skipped live
      PostgreSQL tests mean CI did not test the database.
- [ ] Verified release commit (full SHA): ______
- [ ] If Vercel builds a preview of the branch, do not use or promote it. By
      default its build points at the production backend.

## 6. Second inventory, then deploy Railway from the exact commit

Start this step only when CI is green and everything above is complete, so that
nothing has to be waited for between the inventory and the deployment.

### Stranded-job inventory: second run

The deployment restarts the backend, and a restart can strand running jobs.

- [ ] Run the SQL from step 1 again. Date and time (UTC): ______
- [ ] Unfinished jobs: ______  Counted in the SerpAPI budget: ______
- [ ] Every difference from the first run is explained: ______
- [ ] No job is genuinely running. If one is, wait for it to finish and run
      the inventory again.
- [ ] No scheduled run (06:00 or 07:00 UTC) will start during the deployment.
- [ ] Settle nothing yet.

### Deploy immediately afterwards

If the deployment is delayed or a job may have started since, run the inventory
again first.

- [ ] Deploy the Railway backend from the exact commit recorded in step 5, not
      from a branch name that can move.
- [ ] The commit shown by Railway equals that SHA. New deployment
      ID: ______
- [ ] The startup log shows `APPLYING` then `SUCCESS` for
      `0022_radio_intelligence.sql` and
      `0023_discovery_reservation_settlements.sql`.

Migrations run automatically at startup, each in its own transaction. If one
fails, it is rolled back and startup fails: this is a rollback trigger. Do not
edit the database by hand.

## 7. Verify the backend (API only)

The new admin screens are not deployed yet, so use the API, not the console.

- [ ] `GET /api/v1/health` returns 200 with `schema_version` 23.
- [ ] Without signing in, each new route returns **401**. A **404** means the
      old backend is still running. These requests start no search:
      - `GET /api/v1/admin/serpapi/usage`
      - `GET /api/v1/admin/stations/queue`
      - `GET /api/v1/admin/discovery/reservations`
      - `POST /api/v1/discovery/radio/rotation` with **no** Authorization
        header. Never send the automation token here: that would start real
        searches.
- [ ] Run the snippet from "Safe admin access". Every line shows 200, and:
      - The limits are right: `daily_cap` 8, `weekly_allowance` 56,
        `cycle_allowance` 250 (lower only if the SerpAPI plan allowance is
        lower), and `cycle_start` on the 16th or the renewal date reported by
        SerpAPI.
      - The unsettled jobs agree with the second inventory in step 6, apart
        from jobs stranded by the restart.
      - Do not add `?account=true` to the usage route; it calls the SerpAPI
        Account API.
- [ ] Budget enforcement verified as described below.
- [ ] Read-only database check:
      ```sql
      BEGIN TRANSACTION READ ONLY;
      SELECT max(version) AS max_version FROM schema_migrations;   -- expect 23
      SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class
      WHERE relname IN ('serpapi_usage','serpapi_query_cache',
                        'discovery_reservation_settlements');      -- t, f
      SELECT tgname FROM pg_trigger
      WHERE tgrelid = 'discovery_reservation_settlements'::regclass
        AND NOT tgisinternal;                                       -- 2 triggers
      ROLLBACK;
      ```
- [ ] The current production frontend still works against the new backend:
      sign in, open the dashboard and a station.
- [ ] Railway verification passed. Name, date and time (UTC): ______

### Budget enforcement: what is and is not a fault

Usage from before the release and unsettled reservations are counted, so usage
can already be above a limit when the new backend starts. **That alone is not a
fault and not a reason to roll back.** Never reset, delete, edit or ignore
existing usage to bring a number down.

What matters is that no new search starts while a budget is exhausted:

- [ ] Record the starting point. Used today: ______  Rolling 168 hours: ______
      Billing cycle: ______  `available`: ______  `limiting_factor`: ______
- [ ] If the rolling usage is 56 or more, today's total is 8 or more, or the
      billing-cycle usage is 250 or more, then `available` is 0 for every
      category.
- If a budget is exhausted, the refusal itself is confirmed at the next
  scheduled run, in step 11. It does not have to be seen before step 8.
- Do not use up the budget just to see a refusal, and do not start extra runs
  for it. Refusal at each limit is covered by the automated tests.
- `available` can be 0 for radio alone before 18:00 UTC. That means radio has
  used its daily share; it is normal.
- `blocked_until_settled: true` means only step 9 can free room in the
  168-hour window. It is the intended safe behavior.

## 8. Merge to `main` and verify Vercel

Only after every box in step 7 is ticked.

- [ ] Merge `feat/radio-intelligence` into `main`. Merge commit: ______
- [ ] The merged files equal the deployed backend commit:
      `git diff --stat <release SHA> origin/main` prints nothing. If it prints
      anything, stop and review it.
- [ ] Do not delete the feature branch until step 11 is complete and Railway
      is confirmed not to depend on it.
- [ ] Railway is still running the release commit from step 6, or a deployment
      of identical files.
- [ ] Vercel deployed the merge commit to production. If it did not deploy
      automatically, deploy it from the dashboard (build
      `node scripts/inject-config.mjs`, output `dist`).
      New deployment ID: ______
- [ ] Hard-refresh the admin console. The SerpAPI budget panel, the assessment
      queue and "Unsettled reservations" all load without 404s.
- [ ] The budget panel shows the same limits as step 7.
- [ ] Station review works: open a station's assessment and check that its
      evidence and actions are displayed.

## 9. Settle eligible stranded reservations

Only if the inventory found any, and only now that the admin console has the
screen for it.

**Being older than six hours is not a reason to settle a job.** It only allows
the application to accept a settlement. Settle a job only when ALL of these
are true:

- [ ] It is confirmed not to be running.
- [ ] The actual number of searches it used was **verified** in the SerpAPI
      dashboard's search history. Never estimate it, and never enter 0 or the
      reserved number as a default.
- [ ] There is a clear audit reason (at least 10 characters) saying how the
      count was verified.

Then, for each job: admin console → Discovery → Unsettled reservations → enter
the verified count and the reason → Settle.

- Each settlement is permanent and audited. It cannot be edited or deleted.
- The count cannot exceed the reserved number. If the verified count is
  higher, stop and escalate; do not enter a lower one.
- If the count cannot be verified, leave the job unsettled. It stays counted
  in full, which is the safe outcome.
- [ ] Jobs settled: ______  Jobs left unsettled, and why: ______

## 10. n8n station workflow

Budget warning: **a manual run of this workflow uses real SerpAPI searches
from the daily budget of 8.** They cannot be refunded. Run it once. Do not run
unnecessary manual tests.

**When to test.** One run can queue up to three jobs, each reserving up to three
searches. With the default settings:

- Before 18:00 UTC, radio is limited to its share of the day, 2 of 8. The
  07:00 UTC schedule may already have used it, and a run may then be refused or
  do very little.
- From 18:00 UTC, unused searches of all categories are pooled. This is the
  most useful time to test, but one run can use everything left that day.
- Test only when `available.radio` is at least 3, enough for one full job. If it
  is lower, wait for a later time or day. If `blocked_until_settled` is true,
  finish step 9 first. If the remaining jobs cannot be verified, leave the new
  workflow inactive; do not settle them just to make room.

- [ ] The export from step 3 is still current. If the old workflow was changed
      since, export it again.
- [ ] Deactivate the old workflow, so that the old and new workflows never both
      run.
- [ ] Import `n8n/workflows/mie-daily-station-discovery.json`. It imports as
      inactive. Leave the DJ workflow untouched.
- [ ] `MIE_BASE_URL` and `MIE_AUTOMATION_TOKEN` are available to it (step 3).
- [ ] Check the remaining budget with the "Safe admin access" snippet or the
      budget panel. `available.radio` before the test: ______
- [ ] Run it manually **once**:
      - 202: "Check rotation response" emits one item per run and the poll
        loop follows them.
      - 429: ends on "Blocked: budget or rate limit (no discovery)". The
        budget worked. Do not retry to force a success.
      - Any other status (401/403/404/5xx) or a network error or timeout: the
        execution FAILS (red), with a redacted message. Investigate before
        running it again.
- [ ] Searches used by the test, from the budget panel: ______
- [ ] Activate the schedule (07:00 UTC; the DJ workflow stays at 06:00 UTC).

## 11. Final verification and release record

- [ ] `GET /api/v1/health` still returns 200 with `schema_version` 23.
- [ ] Budget: compare the usage with the starting point recorded in step 7.
      Every search started since the deployment was within the room available
      at that moment, and none started while `available` was 0. Totals above a
      limit because of earlier usage or unsettled reservations are not a fault.
- [ ] If a budget was exhausted when a scheduled run started, that run was
      refused and the usage did not rise. Write "not exhausted" if this did
      not happen: ______
- [ ] No unexpected new row appears under "Unsettled reservations".
- [ ] `MIE_RADIO_ASSESSMENT_ENFORCE` is still unset.
- [ ] The first scheduled station run finished as `completed` or was cleanly
      blocked by the budget. Date and time (UTC): ______
- [ ] Signed out of the administrator session used for the checks.

| Record | Value |
| --- | --- |
| Release commit (backend) | ______ |
| Merge commit on `main` | ______ |
| Railway deployment ID, new / previous | ______ / ______ |
| Vercel deployment ID, new / previous | ______ / ______ |
| n8n workflow ID, new / export of the old one | ______ / ______ |
| Backup location or ID | ______ |
| Released by, date and time (UTC) | ______ |

## Rollback

### When to roll back

Roll back if any of these occurs and has no immediate, understood fix:

- A migration fails.
- The backend health check fails after the deployment.
- Critical admin API routes return 404.
- Core station review is broken: the queue or an assessment does not load, or
  an approve or reject action fails.
- The budget is not being enforced: a new search starts while the applicable
  budget is exhausted, new searches are not counted, or the backend applies
  wrong limits although the Railway values are correct.

**Not a rollback trigger by itself:** usage above 8, 56 or 250 that comes from
searches made before the release or from unsettled reservations. If new searches
are refused in that state, the system is working. Do not reset or ignore the
usage; use step 9 where it applies, or wait for the usage to leave the window.

### Order

Do the steps in this order. Skip a step only if that part was never released.

1. **Disable the new n8n station workflow.** Do this first: the old backend
   does not have the station rotation route (`/api/v1/discovery/radio/rotation`),
   so the new workflow would fail against it.
   - [ ] New workflow inactive, and no execution still running.
2. **Roll back Vercel** to the previous deployment ID recorded in step 3.
   - [ ] Previous deployment is live. Also pause deployments from `main`, or
         revert the merge, so a later push does not redeploy the new frontend.
         If going back to the previous deployment is not possible, pause
         `main` deployments first, then resolve it.
3. **Roll back Railway** to the previous backend release recorded in step 3
   (expected `442fa36`).
   - [ ] Run the stranded-job inventory first; this restart can strand jobs
         too.
   - [ ] `GET /api/v1/health` returns 200. `schema_version` stays 23; that is
         expected.

Afterwards:

- [ ] **Keep `MIE_SERPAPI_DAILY_REQUEST_BUDGET` at `8`. Never restore `50`.**
      The old backend enforces only the daily limit; it has no rolling
      168-hour or billing-cycle limit. The other variables can stay set.
- [ ] Only after the old backend is confirmed healthy, re-import the old
      station workflow exported in step 3, if the station schedule is still
      needed. Activate it only if it was active before the release.
- [ ] Record what was rolled back, when, why and by whom: ______

### The database stays as it is

A normal application rollback does **not** need a database rollback. 0022 and
0023 only add columns, tables, indexes, a function and triggers. The storage
code of the old backend (`442fa36`) was tested against a disposable database at
schema version 23: it started and read jobs normally, including settled jobs.
That test covered startup and reading jobs, not every feature; the production
owner accepted this limit before step 1. After a rollback, check sign-in, the
dashboard, a station and the admin pages by hand. Settlements made
in step 9 remain valid. Do not remove the new tables or edit
`schema_migrations`.

### Database restoration (emergency only)

Restoring the backup is a separate decision and is **never** an automatic part
of an application rollback.

- Only for data corruption or a database that is otherwise unrecoverable.
- Only with explicit authorization from the designated production owner named
  at the top of this checklist.
- Everything written after the backup is lost, including new sign-ups,
  outreach records, settlements and the search ledger. A ledger that is missing
  recent searches makes the budget undercount, so keep all discovery workflows
  off until usage has been checked against the SerpAPI dashboard.

- [ ] Damage confirmed, and why it cannot be repaired in place: ______
- [ ] Authorized by, date and time (UTC): ______
- [ ] The damaged database was preserved or copied before restoring.
- [ ] After the restore: `schema_migrations`, row-level security and the
      revoked API-role privileges from 0021 were checked before traffic
      resumed.
