# Decisions

Ambiguities in the spec are resolved the simpler way and logged here.

| # | Decision | Reason |
|---|----------|--------|
| D1 | Package is `nightwatch`, product is NightWatch. | One consistent name end to end. |
| D2 | Postgres is the only stateful dependency (state, queue via `FOR UPDATE SKIP LOCKED`, per-org advisory locks, tool cache, effect ledger). No Redis/Celery. | One dependency, transactional state. |
| D3 | asyncpg for the event loop, psycopg (sync) only for the heartbeat thread. | The heartbeat must not share the event loop it is supposed to vouch for. |
| D4 | Dev/test Postgres is a private cluster in `.pgdata` on port 54329 (`nightwatch/devdb.py`), unless `DATABASE_URL` is set. | Tests are self-contained and never touch other databases on the machine. |
| D5 | Run journal is protected by a trigger that rejects UPDATE/DELETE. | "Append-only" is enforced by the database, not by convention. |
| D6 | Single org (`default`) for the MVP; every table carries `org` so the lock/budget logic is already per-org. | No auth/billing scope. |
| D7 | Findings bodies are stored in a `blobs` table (`db://…` uri) instead of object storage. | Keeps deploy to one container + Postgres. |
| D8 | Proven public libraries are preferred over bespoke code wherever one fits (secret rules, shell parsing, retries). Each is credited in docs/THIRD_PARTY.md. | Less code to trust, faster to ship. |
| D9 | Demo mode uses a scripted model and is always labelled as such; benchmark numbers come only from real runs and are reported as measured, including failures. | A number nobody can reproduce is worth nothing, and a fabricated one destroys trust in all the others. |
| D10 | One mutating fixture tool (`restart_service`) exists on purpose to prove investigators can never reach mutating tools. | Test target for the P7 guard. |
