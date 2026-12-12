# Multi-expert backtest: test platform UI (plan)

Date: 2026-12-12. Owner go 2026-12-12: launch form AND results view, on `feat/multi-expert-backtest`
(ships with the same push, at the goal2027 boundary). Builds on the v1 CLI
(`ba2-test multi-expert run --spec --out`, `app/services/backtest/multi_expert.py`, user doc
`docs/MULTI-EXPERT-BACKTEST.md`). Pattern to mirror: walk-forward (`WalkForwardRun` model,
`app/api/walk_forward.py`, the dedicated walk-forward queue, pages `WalkForward*.tsx`).

## Constraints

- GA path untouched: nothing here is imported by the trial builder, the engine or a worker. The
  single-expert golden guard (`tests/backtest/test_single_expert_golden_guard.py`) stays green.
- A run executes in a CHILD PROCESS, never a thread of the serve master: `run_multi_expert` turns
  INFO logging off process-wide (`_quiet_info_logging`) and builds in-memory trade DBs; inside the
  master it would silence GA job logs. One run at a time (a single-worker queue).
- The report is the one `assemble_report` returns, stored as JSON on the row, unchanged. The CLI
  and the UI produce the same report for the same spec.
- No silent failure: a spec refusal (`MultiExpertRefused`) is HTTP 400 with its message before
  anything is queued; a run failure stores the error text and shows it on the detail page.
- Live trade DBs are read through the existing read-only snapshot path; the listing endpoint
  never writes and never returns credential settings.

## Task 1: backend

- Model `MultiExpertRun` (+ migration, next number): id, name, spec (JSON), status
  (pending/running/completed/failed/cancelled), report (JSON, nullable), error (text), task id,
  created/started/finished timestamps.
- Task type `multi_expert` on its own single-worker queue in subprocess mode; the handler loads
  the row, runs `run_multi_expert(spec, db=...)`, stores the report or the error.
- Router `/api/multi-expert`: `POST /runs` (parse_spec first -> 400 on refusal; create + queue),
  `GET /runs` (list without report blob: headline figures only), `GET /runs/{id}` (with report),
  `POST /runs/{id}/cancel`, `DELETE /runs/{id}`, `GET /live-instances?db=<path>` (instances of a
  live trade DB: id, alias, class, enabled, account, share, reserve, priority as live has them),
  `GET /live-dbs` (known trade DB files: the configured candidates that exist).
- Tests: refusal is 400 and queues nothing; create -> handler -> completed row with the report
  (stub `run_multi_expert`); failure stores the error; list omits the report; live-instances on
  a fixture trade DB returns the instances and no credentials.

## Task 2: results pages

- Sidebar entry "Multi-expert", routes `/multi-expert`, `/multi-expert/:id`, `/multi-expert/new`.
- List page: name, status, window, members, total share (oversubscribed flag), CAR, max DD,
  profit, gap vs standalone sum; link to detail.
- Detail page: headline cards; combined equity curve with the standalone-sum curve overlaid,
  drawdown; member table (share/reserve/priority, P&L, trades, average/peak capital in use);
  standalone table + gap; conflict log (filter by member and reason); shared symbols; margin
  events; P&L reconciliation; notes; the spec (download as JSON, reusable with the CLI).
  Status/error/cancel while running.

## Task 3: launch form

- Window, initial cash, the run block fields the spec requires (`RUN_REQUIRED_KEYS`), name.
- Members: "Add live instance" (pick a known DB or type a path -> load instances -> tick
  instances; share/reserve/priority prefilled from live, editable) and "Add stored backtest"
  (by id, shows name/expert). Per member: label, share, reserve, priority, remove.
- Live total share with an over-subscription warning; submit shows the server's refusal text
  verbatim; on success go to the detail page. "Import spec JSON" / "Export spec JSON".
