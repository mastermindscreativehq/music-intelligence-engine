# Radio Station Intelligence release checklist (`feat/radio-intelligence`)

**Prepared; the release itself is NOT executed.** Its backend, migrations and
frontend are not in production. Two production changes were made ahead of it: the
old station workflow was unpublished (23 December 2026), and the SerpAPI key and
the daily limit changed (see "Production state before the release"). Follow the
steps in order; do not start a step until the one before it is complete. Each blank (`______`) is filled in by the operator.

Scope: migrations 0022 (radio intelligence), 0023 (reservation settlements)
and 0024 (SerpAPI key cutovers), the rolling 168-hour SerpAPI budget,
stale-reservation settlement, the SerpAPI key cutover, radio rotation, and the
station n8n workflow.

**Scheduled runs, from the production request log and job records of 20 to 23
December 2026: DJ at 05:00 UTC, stations at 06:00 UTC.** The workflow
files in this repository say 06:00 and 07:00, so the n8n server's timezone is
probably one hour ahead of UTC. That setting itself has not been seen.

**Since 23 December 2026 the old station workflow is unpublished (inactive)**, so
the 06:00 UTC station run no longer takes place. It stays off until the
replacement is ready in step 10. The DJ workflow is still published and runs as
before.

## Production state before the release

The production state changed unexpectedly on 23 December 2026. All times are UTC.

| When | What happened |
| --- | --- |
| 2026-12-23 17:21:52 | **The new SerpAPI key became live** (fingerprint `8b7d2591031e`). A staged Railway change was applied, and Railway built `4915ee5`, not its pinned commit `442fa36`. The daily limit was still `50`. |
| 2026-12-24 05:00 | The scheduled DJ run used **8 searches** with the new key. |
| 2026-12-24 07:25:07 | **Containment deployment.** `MIE_SERPAPI_DAILY_REQUEST_BUDGET` was changed from `50` to `8` and saved with Railway's skip-deploys option. The existing backend was then redeployed by its exact full SHA. |

The backend now in production, which is also the rollback target:

- Commit: `4915ee568b71d5e9800e3362b834b61ff601f2ea`
- Deployment ID: `697584f0-9f46-45cd-84e1-ec3e92b3a882`
- Verified on 24 December 2026: status SUCCESS, one healthy replica, HTTP 200,
  database schema 21, daily budget 8, key fingerprint unchanged, and no other
  environment variable changed.

The backend code of `4915ee5` and `442fa36` is identical: they differ only in
`frontend/` files and one test.

## Order at a glance

| Step | Action | Changes production? |
| --- | --- | --- |
| 1 | Stranded-job inventory, first run | No (read-only) |
| 2 | Fresh database backup, restore-tested | No |
| 3 | Verify Railway, Vercel and n8n settings; confirm the old station workflow is exported and inactive; confirm SerpAPI's terms | No |
| 4 | Verify the new SerpAPI key, live since 23 December 2026 | No |
| 5 | Verify the release commit (commit 5), push the feature branch, CI green on that exact commit | No (confirm in step 3) |
| 6 | Stranded-job inventory, second run, then save the remaining settings with deploys skipped and immediately deploy the exact full SHA of commit 5 | **Yes: backend, migrations and settings** |
| 7 | Verify the backend through the API, then record the key cutover (7a) | **Yes: one permanent record (7a)** |
| 8 | Merge to `main`, verify Vercel | **Yes: frontend** |
| 9 | Settle eligible stranded reservations | **Yes: permanent records** |
| 10 | Import and test the replacement n8n station workflow | **Yes: uses real searches** |
| 11 | Final verification and release record | No |

Rules for the whole release:

- **Everything before step 1 and in steps 1 to 5 is a prerequisite.** Do not
  deploy (step 6) while any of those boxes is empty.
- **The remaining four budget settings, the three category-share settings and the
  new backend go live in ONE deployment (step 6).** The new SerpAPI key and the
  daily limit of 8 are already live; do not change either.
- **Railway: save every variable with deploys skipped, then deploy the exact full
  commit SHA.** Never rely on Railway's pinned commit or branch, and never use the
  generic Deploy button: on 23 December 2026 it built a different commit from the
  pinned one. Verify the running SHA after every deployment.
- **Before any rollback to the old backend, the live value of
  `MIE_SERPAPI_DAILY_REQUEST_BUDGET` must be `8`.** See Rollback.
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

A rollback puts the old backend (`4915ee5`) on a database at schema version 24.
The test below used `442fa36`, whose backend code is identical.
**Only two things were tested in that combination, on a disposable database:
the old storage code starts, and it reads jobs.** (Reading settled jobs was
tested at version 23; 0024 does not change the jobs table.) Sign-in, station and
DJ pages, outreach, admin actions, running discovery and every other write were
NOT tested on schema 24 with the old backend.

- [ ] The production owner accepts this limited evidence for the release. Name,
      date and time (UTC): ______ (An acceptance given on 23 December 2026 was
      for version 23; confirm that it also covers version 24.)
- [ ] If it is not accepted, stop: test the missing areas on a disposable
      database before continuing.

### Safe admin access (used in steps 7, 7a, 10 and 11)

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
- Paste only the reviewed snippets in this checklist (below and in step 7a) into
  the browser console, never code from another source.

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
    "available", "limiting_factor", "unsettled_requests", "blocked_until_settled",
    "key_cutover", "weights", "allocation", "pooled", "release_hour"];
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

Look only. **Make no Railway change in this step.** The new SerpAPI key and the
daily limit of 8 are already live. The remaining settings are saved in step 6, with
deploys skipped.

### SerpAPI terms (prerequisite)

The new key gives a fresh allowance of 250 searches after the previous key ran
out. **Whether SerpAPI's terms allow this has NOT been verified**, in particular
if the two keys belong to separate accounts.

- [ ] The production owner has confirmed that this use is allowed. Evidence (link
      to the term, or SerpAPI's reply): ______  Name and date: ______
- [ ] If it is not confirmed, stop: do not deploy the release. The key is already
      live and the DJ workflow uses it every day, so the production owner must also
      decide at once whether it may stay in use. Decision: ______

### Railway variables

State on 24 December 2026: daily `8`, live; weekly, monthly, cycle day and reserve
not set. Those four are saved in step 6, together with the three category-share
variables, which are new in this release: **seven variables in total**.

| Variable | Required value | Note |
| --- | --- | --- |
| `MIE_SERPAPI_DAILY_REQUEST_BUDGET` | `8` | **Already live** since 24 December 2026. Was `50`; never use that value again |
| `MIE_SERPAPI_WEEKLY_REQUEST_BUDGET` | `56` | Any rolling 168 hours |
| `MIE_SERPAPI_MONTHLY_REQUEST_BUDGET` | `250` | Per billing cycle; no code default |
| `MIE_SERPAPI_BILLING_CYCLE_DAY` | `16` | No code default |
| `MIE_SERPAPI_RESERVE` | `5` | Also the code default |
| `MIE_SERPAPI_SHARE_DJ` | `3` | Category share; code default 1 |
| `MIE_SERPAPI_SHARE_INDUSTRY` | `2` | Category share; code default 1 |
| `MIE_SERPAPI_SHARE_RADIO` | `3` | Category share; code default 1 |
| `MIE_SERPAPI_POOL_RELEASE_HOUR` | **leave unset** | The code default, 18:00 UTC, is intended. Do not set `24`: unused searches would never be released |
| `MIE_RADIO_ASSESSMENT_ENFORCE` | **leave unset** | Turning it on changes "verified" badges and which records are released |
| `MIE_AUTOMATION_TOKEN` | unchanged | Must equal the n8n value |
| `MIE_ADMIN_EMAILS` | set | Settlement and every admin route need an admin |

- [ ] The live daily limit is still `8`.
- [ ] The other four budget values and the three category shares are ready for step
      6, and none of them has been saved in Railway yet.
- [ ] `MIE_SERPAPI_POOL_RELEASE_HOUR` is not present.
- [ ] `MIE_ADMIN_EMAILS` and `MIE_AUTOMATION_TOKEN` confirmed.
- [ ] `MIE_RADIO_ASSESSMENT_ENFORCE` is not present.
- [ ] The automation token is the same in Railway and n8n, compared without
      printing, pasting or logging it.

### How the search budget is divided

Checked in the release code and on a simulated ledger on 23 December 2026
(`allocate` and `compute_state` in `discovery/serpapi_budget.py`).

- **The daily limit of 8 is one total for all categories**, divided by the
  category shares. With shares 3, 2 and 3, a full day gives DJ 3, industry 2 and
  radio 3 searches. The shares are weights, not fixed numbers: if another limit
  leaves fewer than 8 for the day, the smaller total is divided the same way
  (for example, 4 gives DJ 2, industry 1, radio 1).
- **Before 18:00 UTC a category can use only its own share.** The DJ run at 05:00
  UTC therefore cannot use the searches meant for the stations at 06:00 UTC.
- **From 18:00 UTC unused searches are pooled** until the day ends at 00:00 UTC.
  Any category can then use whatever is left, first come, first served, so a
  single run can take all of it.
- **The 168-hour limit of 56 and the billing-cycle limit of 250 stay shared.**
  They have no category shares. When either is used up, every category stops.
- The old backend ignores the category shares. With the daily limit of 8 now live,
  its DJ run alone can use the whole day until step 6.

### n8n and the existing station workflow

- [ ] n8n has `MIE_BASE_URL` set to the backend URL, without a trailing slash.
- [x] **Existing station workflow exported**, for rollback (prerequisite: do not
      deploy without it). Done on 23 December 2026, before it was unpublished.
      Workflow: MIE Daily Station Discovery, ID `ljncRAJTf5APOOPH`
      Location: `C:\Users\user\mie-backups\MIE Daily Station Discovery.json`
      SHA-256:
      `36deece811a0fa7d6d304981188c9808e343b606b01a5998337111a025514635`
- [x] The exported file is valid, contains the station workflow (15 nodes),
      matches the version that was published, and contains no token: it reads the
      token from the n8n environment. Keep the export private and out of Git.
- [x] The existing station workflow is **unpublished (inactive)** since 23 December
      2026. This was done before the deployment on purpose, so that its daily run
      cannot use up the new SerpAPI key.
- [ ] It is still inactive immediately before step 6. **It must stay inactive until
      the replacement is ready in step 10.** Do not publish, run, edit or delete
      it.
- [ ] MIE Daily DJ Discovery is still published and unchanged. **Do not modify the
      DJ workflow** at any point in this release.

### Railway deployment behavior

Read from Railway on 24 December 2026: branch `main`, no staged changes, one
replica, running deployment `697584f0-9f46-45cd-84e1-ec3e92b3a882` on commit
`4915ee568b71d5e9800e3362b834b61ff601f2ea`.

**The source setting still shows the pinned commit `442fa36`. That is not the commit
that is running, and it cannot be relied on to decide what is deployed next.** On 23 December
2026, applying a staged variable change built `4915ee5`, then the newest commit on
`main`. No explanation was found in Railway's documentation.
Confirm:

- [ ] Settings → Source: connected branch ______, pinned commit ______ (for the
      record only), automatic deployment on or off ______
- [ ] There are no staged changes. If there are, stop and find out what they are.
- [ ] Previous backend release, for rollback: commit
      `4915ee568b71d5e9800e3362b834b61ff601f2ea`, deployment ID
      `697584f0-9f46-45cd-84e1-ec3e92b3a882`. It is still the running deployment.
- [ ] Replica count is 1 (the migration runner takes no lock across
      processes).
- [ ] Pushing `feat/radio-intelligence` (step 5) will not deploy the backend by
      itself. If it would, turn that off before step 5.
- [ ] Merging to `main` will not deploy the backend by itself, or the operator
      has accepted that step 8 will redeploy it.

### Vercel deployment behavior

Read from Vercel on 23 December 2026: production branch `main`, automatic
deployment on, production deployment `dpl_kDMz2n3az93Dq4uDwfgyqCAjgiD8` (commit
`4915ee5`). Vercel's documentation describes Settings → Git → Connected Git
Repository → Disconnect to stop deployments, and "Instant Rollback" on the
Production Deployment tile. Confirm in the dashboard:

- [ ] Settings → Git: production branch ______, automatic deployment on or
      off ______
- [ ] **Current production deployment ID, for rollback: ______**
      Commit: ______
- [ ] How to pause deployments from `main` was looked up in the dashboard, and
      the exact setting is written here: ______
- [ ] How to return to the previous deployment was looked up in the dashboard,
      and is written here: ______

## 4. Verify the new SerpAPI key (never print or record any part of it)

The new key is held in the local `.env` (never committed) and has been **live in
Railway since 2026-12-23 17:21:52 UTC**. The key in the local `.env` and the live key
must have the same fingerprint.

A key is identified by its fingerprint: the first 12 characters of its SHA-256.
The fingerprint cannot be turned back into the key.

- [ ] Fingerprint of the key in the local `.env` (run from the project root;
      prints only the fingerprint):
      ```
      python -I -c "import hashlib;q=chr(34)+chr(39);k=[l.split('=',1)[1].strip().strip(q) for l in open('.env',encoding='utf-8') if l.startswith('SERPAPI_API_KEY=')][-1];print(hashlib.sha256(k.encode()).hexdigest()[:12])"
      ```
      Result: ______ (expected `8b7d2591031e`)
- [ ] The live Railway value of `SERPAPI_API_KEY` has the same fingerprint, compared
      without printing the key (on 24 December 2026: `8b7d2591031e`). If it differs,
      stop and find out who changed it.

This check makes no SerpAPI request.

## 5. Verify the release commit, push the feature branch, pass CI

**Do not merge to `main`, and do not deploy, in this step.**

Release commit:

The release is five commits on `feat/radio-intelligence`, in this order. The first
four are final and pushed: do not amend, squash or rebase them. Do not add a sixth.

| # | Commit | Contents |
|---|---|---|
| 1 | `790dfd75f1f4e12c0a423b3530d7d77f39627b65` | Radio intelligence, budget limits, reservation settlement (59 files) |
| 2 | `0ce3ec04a1603f25cb89cd44175da3eb456f0fa7` | SerpAPI key cutover, migration 0024 (13 files) |
| 3 | `64400caac995c9fba2c48a890995d93ca61f68eb` | CI database fix and an earlier version of this checklist (2 files) |
| 4 | `730e480208b6315181ca241c5179ac5d2b480576` | Earlier version of this checklist (1 file) |
| 5 | The commit that contains this version of the checklist | Production-state corrections to this checklist (1 file) |

**Commit 5 is the production release commit: the only one to deploy.** A commit cannot contain its
own SHA, so read the full SHA from Git and record it below. Once it is pushed, do
not amend it either: any change gives it a new SHA and needs a new CI run.

Commit 2 was pushed on 23 December 2026 and **failed CI**: the test database role
could not create databases. Commit 3 fixed that and passed CI, and so did commit 4.
Commits 3, 4 and 5 change no application code. Commit 4's checklist is out of date:
it describes the key as staged and would record the wrong cutover time. Deploy
commit 5 only.

- [ ] `git log --oneline origin/main..HEAD` lists exactly these five commits, and
      the newest is commit 5.
- [ ] `git rev-parse HEAD^` prints the full SHA of commit 4:
      `730e480208b6315181ca241c5179ac5d2b480576`.
- [ ] `git diff --name-only HEAD^ HEAD` lists only
      `docs/deploy/RADIO_INTELLIGENCE_RELEASE_CHECKLIST.md`: no `.env`,
      `docs/audit/` or `requalify-*.json`.
- [ ] `git status --short` prints nothing, or only this checklist if you fill it in
      here. Do not commit the filled-in copy before step 11 is complete: that would
      change the release commit. If anything ever has to be added, add it **by
      name**. Do not use `git add -A` or `git add .`.
- [ ] Release commit, full SHA of commit 5 from `git rev-parse HEAD`: ______
- [ ] `git ls-tree --name-only HEAD database/migrations/postgres/` lists 0021,
      0022, 0023 and 0024.
- [ ] The full test suite and the live PostgreSQL 17 tests passed for this
      code. (The live tests need a disposable server with the `anon`,
      `authenticated` and `service_role` roles, never production.)

CI test database (`.github/workflows/ci.yml`). It exists only inside each GitHub
Actions run and is discarded afterwards. No production credentials are used, and
**none of these settings may be applied to Supabase or Railway**:

- PostgreSQL 17, the same major version as production.
- The tests connect as `mie_app`, a restricted role: not a superuser, and it
  cannot bypass row security or create roles. It may create databases, because
  some tests need one each (the SerpAPI spend lock covers a whole database).
- Autovacuum is off on this server only. `mie_app` may not stop an autovacuum
  worker, so one connected to a test's database would make deleting that database
  fail at random.

Push and CI:

- [ ] Push only `feat/radio-intelligence`. Never use `git push --all`: a local
      backup branch contains a private document.
- [ ] GitHub CI passed on the **exact full SHA of commit 5**. A pass on commit 3 or 4
      does not count. There are **four** expected skips:
      - `tests/test_station_exclusion.py`, two tests: the private audited report
        is not in Git. (They run on a computer that has the report.)
      - `tests/test_phase6_database_api.py`, one test: it needs the PostgreSQL
        driver to be missing.
      - `tests/test_production_db_isolation.py`, one test: it runs only without a
        test database.

      A fifth is expected only between 23:00 and 24:00 UTC:
      `test_final_weekly_searches_on_the_168_hour_boundary`.

      Any other skip must be explained before continuing. Skipped live
      PostgreSQL tests mean CI did not test the database.
- [ ] Verified release commit: the full SHA that CI passed on equals the full SHA of
      commit 5 recorded above, and
      `git ls-remote origin refs/heads/feat/radio-intelligence` prints the same
      SHA: ______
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
- [ ] No scheduled run (**05:00 UTC DJ**) will start during the deployment, and the
      old station workflow (formerly 06:00 UTC) is still inactive. Do not deploy
      between 04:30 and 07:00 UTC.
- [ ] Settle nothing yet.

### Deploy immediately afterwards: save the settings, then deploy the exact SHA

The new `SERPAPI_API_KEY` and the daily limit of `8` are already live. Do not change
them. If the deployment is delayed or a job may have started since, run the
inventory again first.

**1. Before saving anything**

- [ ] The step 3 prerequisites are complete: old station workflow exported and
      inactive, and SerpAPI's terms confirmed.
- [ ] Railway shows no staged changes, and the running deployment is still the one
      recorded in step 3.

**2. Save the settings with deploys skipped**

- [ ] Save exactly these seven variables with Railway's **skip-deploys** option:
      `MIE_SERPAPI_WEEKLY_REQUEST_BUDGET` = `56`,
      `MIE_SERPAPI_MONTHLY_REQUEST_BUDGET` = `250`,
      `MIE_SERPAPI_BILLING_CYCLE_DAY` = `16`, `MIE_SERPAPI_RESERVE` = `5`,
      `MIE_SERPAPI_SHARE_DJ` = `3`, `MIE_SERPAPI_SHARE_INDUSTRY` = `2`,
      `MIE_SERPAPI_SHARE_RADIO` = `3`.
- [ ] No deployment started, there are still no staged changes, and no other
      variable changed. If a deployment did start, stop and check which commit it
      is running before doing anything else.

**3. Deploy the exact full SHA**

- [ ] Deploy with Railway's redeploy action for a specific commit, giving the
      **full 40-character SHA** of commit 5 recorded in step 5. This is the method
      used on 24 December 2026. It builds that commit with the saved settings and
      does not change the pin.
- [ ] **Not used:** the generic Deploy button, "Deploy Latest Commit", a branch
      name, a short SHA, the pinned commit, a restart, or a plain redeploy of the
      previous deployment. If the exact SHA cannot be deployed, stop.

**4. Verify what is running**

- [ ] The new deployment is SUCCESS and is the active one, with one healthy replica.
      New deployment ID: ______
- [ ] **The commit SHA in that deployment's record equals the full SHA of commit 5.**
      Read it from the deployment, not from the source setting, which may still show
      `442fa36`. Running SHA: ______
      If it differs, stop: do not continue to step 7.
- [ ] The startup log shows `APPLYING` then `SUCCESS` for
      `0022_radio_intelligence.sql`,
      `0023_discovery_reservation_settlements.sql` and
      `0024_serpapi_key_cutovers.sql`.
- [ ] The live values of all five budget variables are correct (`8`, `56`, `250`,
      `16`, `5`), and the key fingerprint is still `8b7d2591031e`.
- [ ] The live values of the three category-share variables are correct (`3`, `2`,
      `3`), and `MIE_SERPAPI_POOL_RELEASE_HOUR` is still not present.

Migrations run automatically at startup, each in its own transaction. If one
fails, it is rolled back and startup fails: this is a rollback trigger. Do not
edit the database by hand.

## 7. Verify the backend (API only)

The new admin screens are not deployed yet, so use the API, not the console.

- [ ] `GET /api/v1/health` returns 200 with `schema_version` 24.
- [ ] Without signing in, each new route returns **401**. A **404** means the
      old backend is still running. These requests start no search:
      - `GET /api/v1/admin/serpapi/usage`
      - `GET /api/v1/admin/serpapi/key-cutovers`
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
      - The category shares are right: `weights` is dj 3, industry 2, radio 3, and
        `release_hour` is 18. `allocation` divides today's total, so it shows
        3, 2 and 3 only when all 8 searches are allowed that day. It can be lower,
        even 0, before the key cutover in step 7a.
      - The unsettled jobs agree with the second inventory in step 6, apart
        from jobs stranded by the restart.
      - Do not add `?account=true` to the usage route; it calls the SerpAPI
        Account API.
- [ ] Budget enforcement verified as described below.
- [ ] Read-only database check:
      ```sql
      BEGIN TRANSACTION READ ONLY;
      SELECT max(version) AS max_version FROM schema_migrations;   -- expect 24
      SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class
      WHERE relname IN ('serpapi_usage','serpapi_query_cache',
                        'discovery_reservation_settlements',
                        'serpapi_key_cutovers','serpapi_key_first_seen'); -- t, f
      SELECT tgrelid::regclass, count(*) FROM pg_trigger
      WHERE tgrelid IN ('discovery_reservation_settlements'::regclass,
                        'serpapi_key_cutovers'::regclass,
                        'serpapi_key_first_seen'::regclass)
        AND NOT tgisinternal GROUP BY 1;                      -- 2 triggers each
      SELECT count(*) FROM serpapi_key_first_seen;             -- expect 1
      SELECT count(*) FROM serpapi_key_cutovers;               -- 0 until step 7a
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
  used its daily share; it is normal. The same applies to DJ and industry.
- `blocked_until_settled: true` means only step 9 can free room in the
  168-hour window. It is the intended safe behavior.

## 7a. Record the SerpAPI key cutover

Until this is done, all usage made with the old key still counts, so new
searches are refused. **That is expected and safe.** On the figures of 23
December 2026 they would stay refused until 16 January 2027.

What it does: usage that finished before the cutover stops counting against the
new key. Nothing is deleted or changed. Unfinished jobs still count until they
finish or are settled, and SerpAPI's own remaining count, minus the reserve of 5,
stays a separate limit.

- **It is permanent, and each key can have only one.** It cannot be edited,
  repeated or used to reset usage again.
- **The cutover time is `2026-12-23T17:21:52Z`, when the new key really went live.**
  Do not use `active_key_first_seen_at`: only the new backend records that value, so
  it will show the step 6 deployment, which is later. Using it would discard every
  search made with the new key before the release.
- **The 8 searches used on 24 December 2026, and every later search up to step 6, stay
  counted.** They finished after the cutover time. Do not reset, delete or settle
  them away.
- The backend accepts this time because it is earlier than the first-seen time. No
  `late_reason` is needed; if one is asked for, the time is wrong: stop.
- It makes one request to SerpAPI's free Account API and no search. If SerpAPI
  cannot confirm that searches are left, nothing is recorded.

- [ ] Every box in step 7 is ticked.
- [ ] The person recording it is an administrator authorized by the production
      owner. Name: ______
- [ ] Look first. In the browser console, under the rules of "Safe admin access",
      this only reads:
      ```js
      (async () => {
        const { API_BASE_URL } = await import("/js/config.js");
        const r = await fetch(API_BASE_URL + "/api/v1/admin/serpapi/key-cutovers", {
          headers: { Authorization: "Bearer " + localStorage.getItem("mie_auth_token") },
        });
        const d = (await r.json()).data || {};
        console.log(r.status, d.active_key_fingerprint, d.active_key_first_seen_at,
          "recorded cutovers:", (d.cutovers || []).length);
      })();
      ```
- [ ] The fingerprint equals the one from step 4. If not, the new key is not live:
      stop.
- [ ] `active_key_first_seen_at` is the time of the step 6 deployment: ______
      It is recorded for comparison only and is **not** the cutover time. If it is
      empty, or earlier than 2026-12-23 17:21:52 UTC, stop and find out why.
- [ ] Recorded cutovers: 0.
- [ ] Record it. Replace the `FILL IN` value first; never put a key in the
      reason. Do not change the time or the fingerprint:
      ```js
      (async () => {
        const expected = "8b7d2591031e";
        const cutoverAt = "2026-12-23T17:21:52Z";   // when the key went live
        const reason = "FILL IN: why the key was rotated and who authorized it";
        const { API_BASE_URL } = await import("/js/config.js");
        const url = API_BASE_URL + "/api/v1/admin/serpapi/key-cutovers";
        const headers = {
          Authorization: "Bearer " + localStorage.getItem("mie_auth_token"),
          "Content-Type": "application/json",
        };
        const now = (await (await fetch(url, { headers })).json()).data || {};
        if (reason.startsWith("FILL IN") || now.active_key_fingerprint !== expected
            || !now.active_key_first_seen_at || (now.cutovers || []).length
            || new Date(now.active_key_first_seen_at) < new Date(cutoverAt)) {
          console.log("STOPPED: nothing was recorded"); return;
        }
        const r = await fetch(url, { method: "POST", headers, body: JSON.stringify({
          cutover_at: cutoverAt,
          key_fingerprint: expected, reason }) });
        console.log(r.status, JSON.stringify(await r.json(), null, 2));
      })();
      ```
- [ ] The result is 200. Cutover ID: ______  Cutover time: ______ (must be
      2026-12-23 17:21:52 UTC)
      Searches left, confirmed by SerpAPI: ______
- [ ] If it is refused, nothing was recorded. Read the message and fix the cause;
      do not retry with a different time.
- [ ] Run the "Safe admin access" snippet again: `key_cutover.applied` is true,
      `used_cycle` contains only usage finished since the cutover plus unfinished
      jobs, and the limits are still 8, 56 and 250.
- [ ] Before 16 January 2027, `used_cycle` is **at least 8**: it includes the 8 searches
      of 24 December 2026 and all later ones. If it is lower, stop: usage of the new
      key is missing. (From 16 January a new billing cycle starts and the count begins
      again.)

## 8. Merge to `main` and verify Vercel

Only after every box in steps 7 and 7a is ticked.

- [ ] Merge `feat/radio-intelligence` into `main`. Merge commit: ______
- [ ] The merged files equal the deployed backend commit:
      `git diff --stat <full SHA of commit 5> origin/main` prints nothing. If it
      prints anything, stop and review it.
- [ ] Do not delete the feature branch until step 11 is complete and Railway
      is confirmed not to depend on it.
- [ ] Railway is still running commit 5 from step 6, or a deployment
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
searches. With the settings from step 3:

- Before 18:00 UTC, radio is limited to its share of the day, 3 of 8: enough for
  one full job. Further jobs in the same run are refused, which is normal. While
  the station schedule is off, only other radio runs that day can have used the
  share already; a run may then be refused or do very little.
- From 18:00 UTC, unused searches of all categories are pooled. This is the
  most useful time to test, but one run can use everything left that day.
- Test only when `available.radio` is at least 3, enough for one full job. If it
  is lower, wait for a later time or day. If `blocked_until_settled` is true,
  finish step 9 first. If the remaining jobs cannot be verified, leave the new
  workflow inactive; do not settle them just to make room.

- [ ] The export from step 3 still exists and its SHA-256 is unchanged. If the old
      workflow was changed since, export it again.
- [ ] The old workflow (`ljncRAJTf5APOOPH`) is **still inactive**. It was
      unpublished on 23 December 2026; if it is active again, stop, unpublish it
      and find out why. The old and new workflows must never both run.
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
- [ ] Activate the schedule. It must run at 06:00 UTC, one hour after the DJ
      workflow (05:00 UTC). The file says `0 7 * * *`, which is 06:00 UTC only
      while the n8n server's clock is one hour ahead of UTC: check n8n's timezone
      setting and the next run time it shows. Next run (UTC): ______

## 11. Final verification and release record

- [ ] `GET /api/v1/health` still returns 200 with `schema_version` 24.
- [ ] Budget: compare the usage with the starting point recorded in step 7.
      Every search started since the deployment was within the room available
      at that moment, and none started while `available` was 0. Totals above a
      limit because of earlier usage or unsettled reservations are not a fault.
- [ ] If a budget was exhausted when a scheduled run started, that run was
      refused and the usage did not rise. Write "not exhausted" if this did
      not happen: ______
- [ ] No unexpected new row appears under "Unsettled reservations".
- [ ] Exactly one key cutover is on record, and it is still applied.
- [ ] `MIE_RADIO_ASSESSMENT_ENFORCE` is still unset.
- [ ] The first scheduled station run finished as `completed` or was cleanly
      blocked by the budget. Date and time (UTC): ______
- [ ] Signed out of the administrator session used for the checks.

| Record | Value |
| --- | --- |
| Release commit (backend): full SHA of commit 5 | ______ |
| Merge commit on `main` | ______ |
| Railway deployment ID, new / previous | ______ / `697584f0-9f46-45cd-84e1-ec3e92b3a882` |
| Railway running commit, new (must equal the full SHA of commit 5) / previous | ______ / `4915ee568b71d5e9800e3362b834b61ff601f2ea` |
| Key cutover ID, time (UTC), authorized by | ______ / 2026-12-23 17:21:52 / ______ |
| Vercel deployment ID, new / previous | ______ / ______ |
| n8n station workflow ID, new / old | ______ / `ljncRAJTf5APOOPH` (inactive; export recorded in step 3) |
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

### Before any rollback: the daily budget must be 8

**The old backend enforces only the daily limit.** It ignores the 168-hour limit,
the billing-cycle limit, the reserve, the category shares and the key cutover, and
it would use the NEW key. With the former value of `50` it could use up that key
in about five days.

- [ ] The live value of `MIE_SERPAPI_DAILY_REQUEST_BUDGET` is `8`, checked now and
      not from memory. If it is not, save it as `8` with deploys skipped
      **before** starting the old backend.
- [ ] **Never restore the deployments `2f14ac13` or `5a7ce930`.** Both ran with a daily
      limit of `50`, and `5a7ce930` also ran with the old key. Restoring a deployment
      can bring back its own saved variables.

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
3. **Roll back Railway** to the previous backend release: commit
   `4915ee568b71d5e9800e3362b834b61ff601f2ea` (previously deployment
   `697584f0-9f46-45cd-84e1-ec3e92b3a882`). Deploy that exact full SHA with the
   current variables, as in step 6. Do not use the generic Deploy button, a branch
   name or the pinned commit: after step 8, `main` contains the new backend.
   - [ ] The daily budget is confirmed to be `8` (see above).
   - [ ] Run the stranded-job inventory first; this restart can strand jobs
         too.
   - [ ] `GET /api/v1/health` returns 200. `schema_version` stays 24; that is
         expected.
   - [ ] The running deployment's commit equals that full SHA. New deployment
         ID: ______
   - [ ] The live daily budget is still `8` after the rollback, and the key
         fingerprint is still `8b7d2591031e`.

Afterwards:

- [ ] **Keep `MIE_SERPAPI_DAILY_REQUEST_BUDGET` at `8`. Never restore `50`.**
      The old backend enforces only the daily limit; it has no rolling
      168-hour or billing-cycle limit. The other variables can stay set.
- [ ] **Leave the old station workflow unpublished. A rollback never republishes
      it automatically**, although it was active before the release. Each run
      submits 21 jobs, and the old backend has no category shares, so it could use
      all searches left that day.
- [ ] Only if the station schedule is still needed, and only after the old backend
      is confirmed healthy, the daily budget is confirmed to be `8` and the new
      station workflow is confirmed inactive, may the production owner decide to
      publish it again. Decision, name, date and time (UTC): ______
      It is still in n8n (`ljncRAJTf5APOOPH`), so it does not have to be imported.
      Use the export from step 3 only if it was changed or deleted; check the
      SHA-256 first, and make sure the imported copy is inactive.
- [ ] MIE Daily DJ Discovery was not modified during the rollback.
- [ ] Record what was rolled back, when, why and by whom: ______

### The database stays as it is

A normal application rollback does **not** need a database rollback. 0022, 0023
and 0024 only add columns, tables, indexes, functions and triggers. The storage
code of the old backend (tested as `442fa36`, identical in `4915ee5`) was tested
against a disposable database at schema version 24: it started and read jobs
normally. (Settled jobs were tested at version 23.)
That test covered startup and reading jobs, not every feature; the production
owner accepted this limit before step 1. After a rollback, check sign-in, the
dashboard, a station and the admin pages by hand. Settlements made
in step 9 and the key cutover from step 7a remain valid: they apply again when the
new backend returns with the same key. Do not remove the new tables or edit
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
