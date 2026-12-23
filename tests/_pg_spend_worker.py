"""One independent OS process for the live PostgreSQL spend-lock tests.

Started by ``tests/test_radio_pg_live.py`` as ``python -m
tests._pg_spend_worker '<json>'``. Each process opens its OWN
``PostgresStorage`` (own connection, own in-process ``LEDGER_LOCK``), so the
only thing serialising the processes is the PostgreSQL advisory lock taken by
``discovery.spend.ledger_guard``.

The process writes ``ready_<tag>`` into ``barrier_dir`` and waits for the
parent's ``go`` file so all workers race together, then makes ``attempts`` reserve-and-record attempts. It prints one
JSON line (the last line of stdout) with each attempt's outcome and the
wall-clock interval it spent inside the guard.

Never contacts SerpAPI: importing ``tests`` installs the offline Account API
fetcher and blanks production DSNs and provider keys. Refuses any DSN that is
a known production or hosted database.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone


def main() -> int:
    args = json.loads(sys.argv[1])
    import tests  # noqa: F401  (isolates production DSNs, offline Account API)
    from tests._db_safety import is_hosted_dsn, known_production_dsns
    dsn = args["dsn"]
    if is_hosted_dsn(dsn) or dsn in known_production_dsns():
        print(json.dumps({"refused": "not a disposable database"}))
        return 3
    os.environ.update({k: str(v) for k, v in (args.get("env") or {}).items()})

    from database.pg_store import PostgresStorage
    from discovery import spend

    if args.get("control_without_pg_lock"):
        # Negative control only (never used by the suite's assertions): with
        # the advisory lock removed, nothing serialises the processes.
        PostgresStorage.spend_ledger_lock = None
    storage = PostgresStorage(dsn=dsn)
    ready_at = time.time()
    try:
        gap = float(args.get("gap", 0))
        # Barrier: announce readiness, then wait for the parent's "go" file,
        # so every process starts racing at the same moment however long
        # interpreter start-up took.
        barrier = args["barrier_dir"]
        with open(os.path.join(barrier, f"ready_{args['tag']}"), "w") as fh:
            fh.write(str(os.getpid()))
        go = os.path.join(barrier, "go")
        deadline = time.time() + 300
        while not os.path.exists(go):
            if time.time() > deadline:
                raise SystemExit("barrier timeout")
            time.sleep(0.002)
        released_at = time.time()
        results = []
        for i in range(int(args["attempts"])):
            if i and gap:
                time.sleep(gap)   # let the other processes' polls win sometimes
            entry = {"i": i}
            try:
                with spend.ledger_guard(storage,
                                        timeout=float(args.get("timeout", 30))):
                    entered = time.time()
                    budget = spend.reserve_budget(
                        storage, category=args.get("category", "radio"),
                        want=args.get("want"))
                    time.sleep(float(args.get("hold", 0)))
                    run_id = "job_" + uuid.uuid4().hex[:24]
                    storage.record_discovery_job({
                        "run_id": run_id,
                        "organization_type": args.get("category", "radio"),
                        "config": {"worker": args.get("tag"), "attempt": i},
                        "provider": None, "status": "queued",
                        "queries_run": budget, "candidates_found": 0,
                        "records_ingested": 0, "duplicates": 0,
                        "failures": 0, "error": None,
                        "started_at": datetime.now(timezone.utc).isoformat(),
                        "completed_at": None})
                    left = time.time()
                entry.update(ok=True, budget=budget, run_id=run_id,
                             enter=entered, exit=left)
            except spend.SpendCapExceeded as exc:
                entry.update(ok=False, error=type(exc).__name__)
            results.append(entry)
    finally:
        storage.close()
    print(json.dumps({"pid": os.getpid(), "tag": args.get("tag"),
                      "ready_at": ready_at, "released_at": released_at,
                      "results": results}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
