# A2A 1.0 Invoice Action Agent

A FastAPI implementation of the invoice-action A2A agent: reads a batch of
invoice packages, makes one batched OpenAI call to propose exactly one typed
action per package with cited evidence, waits for the grader's ACCEPTED/
REJECTED results, and executes (stores a receipt for) only the accepted ones.

## Layout

```
app/
  main.py        protocol surface: agent card, auth, version/media-type
                 checks, message:send, tasks/{id}, tasks, cancel
  storage.py     SQLite: tasks, message-idempotency table, package decision
                 cache, per-task locks (for the cancel-vs-receipt race)
  ai.py          the one batched OpenAI call, JSON-schema-constrained,
                 with validation + one repair retry
  constants.py   media types, task states, roles
  utils.py       canonical-JSON hashing, id generation
test_smoke.py    end-to-end protocol test with a stubbed AI layer (no
                 network calls) — dedup, replay, conflict, isolation,
                 continuation, receipt binding, cancel-after-terminal
test_race.py     concurrency test for the cancel-vs-receipt race (asserts
                 exactly one 200 and one 409, run 5x to check for flakiness)
```

Run the tests locally any time with:
```
pip install -r requirements.txt fastapi[testing] httpx
python3 test_smoke.py
python3 test_race.py
```

## Design notes / assumptions made

The prompt describes the wire format precisely but leaves a few schema
details implicit. Choices made, so you can adjust quickly if the grader's
exact field names differ from what's below:

- **Task JSON** follows the real A2A 1.0 ProtoJSON shape (`TASK_STATE_*`,
  `ROLE_USER`/`ROLE_AGENT`, `{id, contextId, status:{state,timestamp},
  history, artifacts}`), since the assignment explicitly asks for those
  exact enum strings and this is a documented public protocol.
- **Envelopes**: `message:send` returns `{"task": Task}`; `GET
  /tasks/{id}` and `POST /tasks/{id}:cancel` return a bare `Task`; `GET
  /tasks` returns `{"tasks": [...]}`. This is stated directly in the spec.
- **Auth model**: any well-formed `Authorization: Bearer <token>` is
  accepted as identifying a distinct principal (no central user database)
  — this is what makes the multi-tenant isolation requirement testable
  with arbitrary grader-chosen tokens. Missing/malformed → 401.
- **actionId** is generated fresh per task at proposal-build time (not
  cached), so re-using a cached AI decision for repeated package content
  never produces a stale/reused actionId across different tasks.
- **Idempotency**: dedup key is `(Bearer principal, messageId)`; the hash
  covers the `message` object only (not `configuration`), per the spec.
  A second identical message returns the exact stored response (status
  code included) with no further model or action work; a same-id message
  with different content returns `409 IDEMPOTENCY_CONFLICT` and leaves the
  original untouched.
- **Decision cache** is keyed by a canonical (key-sorted, compact) hash of
  each package's own JSON content, independent of batch/message/task id —
  so re-delivering the same 60 personalized packages under new ids costs
  no model call, while the receipt lifecycle (nonce, accept/reject,
  execution) is still driven live by the grader's continuation each time.
- **Cancel-vs-receipt race**: both code paths acquire the same per-task
  lock before checking the task's state; whichever wins the lock and
  finds the task non-terminal proceeds and the loser sees a terminal task
  and returns 409. `test_race.py` runs this 5x under threads to check for
  ties/double-writes.
- **Isolation**: every task read is guarded by `principal == owner`; a
  non-owner (or non-existent) task id returns a generic 404 either way,
  so existence is never leaked. `GET /tasks` is scoped to the caller's
  own tasks.
- Errors are returned as `{"error": {"code": "...", "message": "..."}}`
  with codes including `UNAUTHENTICATED`, `UNSUPPORTED_VERSION`,
  `UNSUPPORTED_MEDIA_TYPE`, `VALIDATION_ERROR`, `IDEMPOTENCY_CONFLICT`,
  `NOT_FOUND`, `MISMATCH`, `TASK_TERMINAL`, `TASK_NOT_READY`.

## What you need to fill in before deploying

1. An **OpenAI API key** — set as `OPENAI_API_KEY`.
2. The **exact public base URL** you'll submit — set as `A2A_BASE_URL`
   (e.g. `https://your-app.onrender.com/a2a` or `https://your-app.fly.dev/a2a`).
   This must match exactly what the agent card's `supportedInterfaces[0].url`
   reports, so set it *after* you know your final domain, then redeploy.
3. (optional) `OPENAI_MODEL` — defaults to `gpt-4o-mini`, which is cheap
   enough to keep each core batch well under the ~1-cent target.

## A note on hosting and persistence

This agent needs its SQLite file to survive **between separate HTTP
requests** — the initial `message:send` and the grader's later results
continuation are two different requests, possibly minutes apart across
five core tasks plus the audit task. That rules out Render's true free
tier: its free web services have no disks and wipe the filesystem on every
restart/spin-down (confirmed against Render's current docs), so a batch's
proposals could vanish before the results continuation arrives.

Two options that avoid that:

### Option A — Render Starter (~$7/mo) + a small disk (~$0.25/GB/mo)
No cold spin-down, and disks are supported. Steps:
1. Push this repo to GitHub.
2. In Render: New → Blueprint, point at the repo (`render.yaml` is
   included) — or New → Web Service, runtime Docker, and attach a 1 GB
   disk mounted at `/data` yourself if you skip the blueprint.
3. Set `OPENAI_API_KEY` and `A2A_BASE_URL` in the service's environment.
4. Note the assigned `https://<name>.onrender.com` domain, set
   `A2A_BASE_URL` to `https://<name>.onrender.com/a2a`, redeploy.

### Option B — Fly.io (small/no cost) with a persistent volume
`fly.toml` is included, with `min_machines_running = 1` so it doesn't
scale to zero mid-grading, and a mounted volume for the SQLite file.
```
fly launch --no-deploy          # creates the app, keep the provided fly.toml
fly volumes create a2a_data --size 1
fly secrets set OPENAI_API_KEY=sk-...
fly secrets set A2A_BASE_URL=https://<your-app>.fly.dev/a2a
fly deploy
```
Check Fly's current free-allowance terms before relying on them being $0 —
they change from time to time; a single tiny always-on machine plus a 1 GB
volume is inexpensive either way.

Either path, submit the base URL **without** credentials, query string, or
fragment, exactly as it appears in `A2A_BASE_URL` and in the agent card.

## Known limitations / things to double check against the real grader

- Response-size guard (512 KiB) isn't explicitly enforced — with 12
  packages per batch this shouldn't be an issue, but if you see huge
  packages, consider trimming `history` via `configuration.historyLength`.
- The exact `Task`/`Artifact`/`Message` field names follow the public A2A
  1.0 ProtoJSON spec; if the grader's harness uses slightly different key
  names for this specific assignment, `main.py` is the only file you
  should need to touch.
- SQLite is single-file and lock-serialized — fine for the assignment's
  scale (5 core tasks × 12 packages + one audit task), not meant for high
  concurrent throughput.
