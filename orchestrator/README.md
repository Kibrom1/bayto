# orchestrator

Python (FastAPI) service for M2: sessions, the acp message mirror into Postgres, and SSE streaming.
M2.1 scaffolded the project, M2.2 added the schema, M2.3 adds the mirror watcher, M2.4 adds the
SandboxProvider seam, M2.5 adds the conversation core wrapper, M2.6 adds the FloorPolicy seam, M2.7
adds the moderator agent, M2.8 adds the REST/SSE API, M2.9 adds startup reconciliation and resume,
M2.10 adds the budget-exceeded-skips-synthesis rule and OpenTelemetry spans, M2.11 adds seed data
(six agent templates, the seven team roles, and the three discussion modes), closing out M2. M3.1
(the first task of M3, the Bayto room UI) adds four read-only query endpoints (`GET /sessions/{id}`,
`GET /tasks`, `GET /modes`, `GET /agents/templates`) for the room's UI screens. M3.2 adds
participant lifecycle (mute/unmute/remove/add mid-session), fixing two real pre-existing gaps along
the way (raise-hand mode never filtered muted participants out of floor contention; the hand-raise
scorer's personas list was a stale constructor-time snapshot). See `docs/work-plan.md` for M2.12
(brainstorm's deferred diverge/cluster phase machine, not required for M2's own "Done when" bar) and
the rest of M3.

**ZERO AUTH as of M2.8:** no bearer tokens, no caller identity, no per-session ownership checks, no
rate limiting. Anyone who can reach this service's HTTP port can create tasks/sessions and
interject/stop on any session. Do not expose this service beyond a private/internal network until
M5 (human seat/auth) lands.

## Configuration

Environment variables the orchestrator reads. The three `*_MODEL` variables have no default and are
required: until `BAYTO_SUMMARY_MODEL` and `BAYTO_SYNTHESIS_MODEL` are set, `POST /sessions/{id}/start`
answers `503 not_configured` naming the missing variable (and the server logs a warning at boot).
`BAYTO_HAND_RAISE_MODEL` is only needed for raise-hand modes.

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://bayto:bayto@localhost:5432/bayto` | Postgres connection |
| `BAYTO_MODERATOR_LOCAL_FALLBACK` | off | `1` lets the moderator's `claude -p` calls (summary, turn order, synthesis) fall back to the local Ollama model in `BAYTO_LOCAL_FALLBACK_MODEL` (needs `OLLAMA_HOST`) when Claude is out of usage or credit; Claude is retried after its reset time |
| `BAYTO_SUMMARY_MODEL` | none (required) | Model id for the moderator's rolling summary |
| `BAYTO_SYNTHESIS_MODEL` | none (required) | Model id for the final synthesis |
| `BAYTO_HAND_RAISE_MODEL` | none (raise-hand modes) | Model id for the hand-raise scorer |
| `BAYTO_LLM_BACKEND` | `api` if `ANTHROPIC_API_KEY` is set, else `cli` | `api` or `cli` (`claude -p` on your subscription) |
| `BAYTO_CLAUDE_BIN` | `claude` | Path to the `claude` binary for the `cli` backend |
| `BAYTO_FACTORY_ROOT` | `orchestrator/.sessions` | Where each session's host-mounted message directory lives |
| `BAYTO_MODES_DIR` | repo `modes/` | Directory of discussion-mode YAML files |
| `BAYTO_SBXENV` | `envs/team.sbxenv.yaml` | `sbx` environment spec used for team sandboxes |
| `BAYTO_SBX_CREATE_TIMEOUT` | `900` | Seconds to wait for `sbx env create` |
| `BAYTO_PROVISION` | `1` | `0` falls back to a bare `sbx env create` (no team tools; debugging only) |
| `BAYTO_STREAMING_TURNS` | off | `1` streams turn deltas to the room as they are produced; every turn is a fresh `claude -p`, and no long-lived seats run |
| `BAYTO_TURN_TIMEOUT_SECONDS` | `3600` | Longest one streamed turn may run before it is stopped and the session pauses; `0` for no limit |
| `BAYTO_TRACE_CONSOLE` | off | `1` prints OpenTelemetry spans to the console |

Example for a local run on your Claude subscription:

```sh
export BAYTO_SUMMARY_MODEL=claude-sonnet-5-5 BAYTO_SYNTHESIS_MODEL=claude-sonnet-5-5 \
       BAYTO_HAND_RAISE_MODEL=claude-sonnet-5-5 BAYTO_LLM_BACKEND=cli
uv run uvicorn orchestrator.app:app --port 8000
```

## Layout

- `pyproject.toml` — uv-managed project (`bayto-orchestrator`); depends on `acp` from `../agent-comms` as an
  editable path dependency (`[tool.uv.sources]`), so it's a real installed package, not copy-pasted code.
- `src/orchestrator/app.py` — FastAPI app with a `/healthz` endpoint.
- `src/orchestrator/db.py` — async SQLAlchemy engine (`postgresql+psycopg`), reads `DATABASE_URL` (defaults to
  `postgresql+psycopg://bayto:bayto@localhost:5432/bayto`).
- `src/orchestrator/models.py` — the M2.2 schema (SQLAlchemy 2 async ORM models): product tables `task`, `agent`,
  `mode`, `session`, `session_agent`, `sandbox`, `turn`, `artifact` (field lists from
  `docs/product-design.md`'s "Data model (core tables)"), plus `message`/`report` acp-mirror tables that mirror
  `agent-comms/src/acp/models.py`'s `Envelope` and `FileTransport.report()`'s dict field for field (see
  `agent-comms/schema/message.v1.json` / `report.v1.json`) — the only addition on each is a `session_id` FK,
  not a wire field, so a mirrored row can be related to the session it came from.
- `alembic.ini` / `alembic/env.py` — async Alembic setup wired to `orchestrator.db.database_url()` and
  `orchestrator.models.Base.metadata`.
- `alembic/versions/85ca6b7d547a_m2_2_initial_schema.py` — the one M2.2 migration, autogenerated against a real
  Postgres and applied/verified there (see below); creates all ten tables in one revision.
- `src/orchestrator/mirror.py` (M2.3) — `MessageMirror`: mirrors an acp `FileTransport`'s messages/reports into
  Postgres using the M2.2 models, and publishes newly-mirrored rows to a `PubSub`. See its module docstring for
  the resume/idempotency design (resumes from `MAX(seq)` per session; `INSERT ... ON CONFLICT DO NOTHING` keyed
  on the wire format's own natural keys — `message_id` for messages, `(message_id, from)` for reports — with a
  report deferred until its message is actually mirrored, since `report.message_id` is a real FK). Watches by
  polling (`run_forever`); `poll_once` is the tested unit.
- `src/orchestrator/pubsub.py` (M2.3) — a small in-process async pub/sub (`asyncio.Queue` per subscriber). Not
  the SSE HTTP endpoint (that's M2.8); this is what a future SSE handler would subscribe to.
- `src/orchestrator/sandbox/` (M2.4) — `provider.py`: the abstract `SandboxProvider` (an ABC, not a Protocol,
  per `docs/product-design.md`'s cloud-provider seam), `SandboxInfo` (a frozen dataclass mirroring the `sandbox`
  row), `SandboxDrift`, and the `SandboxProviderError`/`SandboxCommandError` exceptions. `local.py`:
  `LocalSbxSandboxProvider`, which drives the local `sbx` CLI through an injectable `SbxRunner` seam
  (`SubprocessSbxRunner` in production) — `create`/`start_team`/`wake_role`/`stop`/`remove`/`reconcile` each
  open one session per call against the single `sandbox` row for the task. See the module docstring for exactly
  which `sbx` argv shapes are quoted verbatim in the docs versus extrapolated and unverified (no real `sbx`
  binary in this dev-team sandbox — see `docs/decisions.md`, 2026-09-29). `reconcile()`'s drift detection is a
  pure function, `_diff`, tested with zero I/O.
- `src/orchestrator/conversation.py` (M2.5) — `OrchestratorConversation`: wraps `agent-comms`' `Conversation`
  (envelope validation, `SendPolicy`-based send permissions, viewer-scoped `transcript()`, stage, claims) in
  `asyncio.to_thread`, backed by a `FileTransport` against the session's host-mounted factory dir — same
  wrapper shape as `mirror.py`. `.create(conversation_id, factory_dir, mode, attempt=1)` builds the `Roster`
  and `SendPolicy` from an `acp.modes.ModeConfig`. See `docs/decisions.md`, 2026-09-29, for why this reuses
  `agent-comms` as-is instead of a second async-native engine.
- `src/orchestrator/floor/` (M2.6) — the FloorPolicy seam: who speaks next. `types.py`: `ConversationView`
  (a `recent_transcript` field was added beyond the architect's original spec — see `docs/decisions.md`),
  the `Grant`/`Parallel`/`Converged`/`AskHuman` `FloorDecision` variants, and the `FloorPolicy` Protocol
  (`next(view, raised) -> FloorDecision | None`, pure and side-effect-free — no I/O anywhere in this
  package). `round_robin.py`: `next_seat()` + `RoundRobinFloorPolicy`, recomputed fresh every call (no
  persisted cursor, so it can't drift from Turn history on replay/fork). `raise_hand.py`:
  `RaiseHandTuning` (three product-owner-confirmed defaults: `urgency_boost_multiplier=1.3`,
  `max_consecutive_grants=2`, `converge_after_quiet_rounds=2`) + `RaiseHandFloorPolicy` (addressed-first,
  `AGREE_PASS` never wins, urgency ranking with a one-per-round queue-jump cap, a speaking-time cap, and
  `Converged` after exactly K quiet rounds). `scorer.py`: `HandRaiseScorer` Protocol (genuinely async, not
  `to_thread`-wrapped — the Anthropic API has a real async client), `AnthropicHandRaiseScorer` (one
  Messages API call, a forced `tool_choice` on a tool whose schema is
  `agent-comms/schema/hand-raise.v1.json` read at runtime — see `docs/decisions.md` for why it's
  unverified against the live API), and `FakeHandRaiseScorer` (canned list). `StopRulesConfig`
  (`raise_hand.py`) merges this with `Mode.stop_rules_json`'s intent (M2.7) — see below.
- `src/orchestrator/moderator/` (M2.7) — the turn-runner loop. `runner.py`: `ModeratorRunner`, one
  instance per active Session, `run_once()`/`run()` split like `mirror.py`'s `poll_once()`/
  `run_forever()`. `run_once()` builds a `ConversationView` from real Session/Turn/SessionAgent rows,
  runs the opening pass (one uninterrupted turn per seat before the configured `FloorPolicy` takes
  over), collects hand-raises (the Haiku scorer merged with self-emitted `kind="hand-raise"`
  messages — see `docs/decisions.md` for the wire convention this needed), calls `policy.next()`,
  and dispatches the `FloorDecision`: `Grant` sends the assignment + wakes the role (M2.4's
  `SandboxProvider.wake_role`; with streamed turns it runs `run_turn` instead and wakes no one) and awaits a pubsub-pushed response with a timeout/retry/escalate
  policy, `Converged`/other stop triggers run final synthesis, `AskHuman` pauses (no synthesis —
  see `docs/decisions.md` for why this is NOT the same as the other stop triggers), `Parallel` is an
  explicit not-yet-supported stub. `summarizer.py`: `Summarizer`/`AnthropicSummarizer`/
  `FakeSummarizer` — the rolling summary persisted on `Session` (new columns, see below), folding
  `has_new_argument` into `Session.stale_argument_count` for the no-new-arguments stop condition.
  `synthesizer.py`: `Synthesizer`/`AnthropicSynthesizer`/`FakeSynthesizer` — final synthesis plus an
  optional 0-or-1 `type="minority_report"` `Artifact` (the minority-report criteria live entirely in
  the tool schema's prompt description, a content/judgment question, not in `ModeratorRunner`'s
  control flow). `turn_summary.py`: the shared `TurnSummary` projection. Several data-model/semantics
  assumptions this package had to make (round computation, budget shape, the participant↔`Agent.role`
  identity, etc.) are logged in `docs/decisions.md`, 2026-09-30. `AnthropicSummarizer`/
  `AnthropicSynthesizer` are unverified against the live API, same disclosure as
  `AnthropicHandRaiseScorer`.
- `src/orchestrator/modes_registry.py` (M2.8) — `resolve_mode(name)`: `Mode.name` → `modes/<name>.yaml`
  → a parsed `ModeConfig`. `BAYTO_MODES_DIR` overrides the default (computed relative to this file, the
  repo's own `modes/` directory). Called eagerly at `POST /sessions` (422 on failure) and again at
  `/start` (cheap re-validation — a mode file can change between the two; freezing it for
  byte-identical replay is still an open M2.5 gap).
- `src/orchestrator/api/` (M2.8) — the REST API. `tasks.py`: `POST /tasks`. `sessions.py`:
  `POST /sessions` (snapshots each `Agent.version` into `SessionAgent.agent_version` server-side,
  never client-supplied; validates task/mode/agent existence, 422 with `{"error": {"code", "field",
  "detail"}}` on failure), `POST /sessions/{id}/start` (202, fire-and-forget — see `runtime.py`),
  `POST /sessions/{id}/interject` (`conversation.send(sender="human", ...)`, never wakes anyone, so it
  can never interrupt the floor holder; for raise-hand mode also synthesizes an ADDRESSED hand-raise
  for a directed interject — see `docs/decisions.md`), `POST /sessions/{id}/stop` (`synthesize: bool
  = true`; sets `Session.status` to `"stopping"` or `"cancelling"`, both new values `ModeratorRunner`
  had to learn to handle — see `docs/decisions.md`), `GET /sessions/{id}/events` (SSE via
  `sse_starlette`; `?since_seq=N` replays mirrored `Message` rows from Postgres before switching to a
  live `pubsub` tail; message events only, per the work-plan line). `deps.py`: FastAPI
  dependency-injection seams for `SandboxProvider` and the LLM seams, reading factories off
  `app.state` so tests can override them via `app.dependency_overrides`. `runtime.py`:
  `launch_runner` — the real work behind `/start` (create the sandbox, start the team, build the
  `OrchestratorConversation` + a per-session `MessageMirror` + `ModeratorRunner`, flip
  `Session.status` to `"active"`, launch both loops), factored into one function per the M2.9
  boundary so a later app-startup reconciliation routine can call the same thing. Tracks running
  sessions in `app.state.running_sessions` (the `ModeratorRunner` task) and
  `app.state.session_runtimes` (a `SessionRuntime`: the `OrchestratorConversation` interject uses, the
  `PubSub` SSE tails) — both new in-process registries M2.8 needed since nothing before it ever
  wired a `MessageMirror` or a per-session `PubSub` into anything running. `BAYTO_FACTORY_ROOT`
  overrides the default per-session `FileTransport` directory (`orchestrator/.sessions/<id>/`,
  gitignored).
- `src/orchestrator/moderator/budget.py` (M3.1) — `session_usage(sessionmaker, session_id) ->
  SessionUsage` (`tokens_in`/`tokens_out`/`cost`), the aggregate query extracted out of
  `ModeratorRunner._budget_exceeded` (M2.7) so the budget check and `GET /sessions/{id}`'s usage
  field can never silently compute this differently. `_budget_exceeded` now calls it too, trading
  one extra DB round-trip for that guarantee — see `docs/decisions.md`.
- `src/orchestrator/api/modes.py` / `api/agents.py` (M3.1, new) — `GET /modes` reads
  `modes/<name>.yaml` live via `resolve_mode()` for every `Mode` row (never `Mode.stop_rules_json`,
  which M2.11 disclosed isn't auto-synced with the YAML), scoped to
  `{id, name, floor_policy, stop_rules}` — a mode whose file is missing or broken is skipped, not a
  500 for the whole list (same failure-isolation principle as M2.9's `reconcile_on_startup`).
  `GET /agents/templates` returns `Agent` rows filtered to `kind="native"` (the M2.11 seeded
  personas) — `model` is the raw stored value, never a synthesized "tier" label.
- `src/orchestrator/api/tasks.py` / `api/sessions.py` gained two more read-only endpoints (M3.1).
  `GET /tasks`: `status`/`last_session_id` are derived from the task's most-recently-*started*
  session (`ORDER BY started_at DESC NULLS LAST` — Postgres's actual default for bare `DESC` is
  `NULLS FIRST`, which would have silently ranked an unstarted session above real activity; see
  `docs/decisions.md`), so an unstarted session only counts as "last" when it's the task's only
  session; `output_artifact_id` joins to that session's `type="synthesis"` `Artifact` specifically,
  never `minority_report`. No pagination (flat list; current task volume is dozens, not thousands).
  `GET /sessions/{id}`: `round` is `max(Turn.round)` read back as-is (no new round concept — both
  floor policies already assign it at write time), `usage` comes from `budget.session_usage`,
  `turn_counts` is a `GROUP BY` over `Turn.speaker_id` joined to `Agent.role`. 404 uses the same
  `{"error": {"code", "field", "detail"}}` shape as every other endpoint's error responses.
  `api/sessions.py` also gained the M3.2 participant-lifecycle endpoints:
  `POST /sessions/{id}/participants/{agent_id}/{mute,unmute,remove}` and
  `POST /sessions/{id}/participants` (add) — all four gated on `Session.status` being `active` or
  `needs_human` (`_LIVE_SESSION_STATUSES`, a uniform guard the architect's spec only wrote out
  explicitly for add), 409 `session_not_active` otherwise. `remove` sets a new nullable
  `SessionAgent.removed_at` (migration) rather than hard-deleting the row, and is idempotent — a
  second remove leaves the original timestamp untouched. Re-adding a removed participant is 409
  `already_participant`, same as adding someone already present (product-owner-confirmed: no
  silent un-remove). `add` with no explicit `seat_order` appends to the end of the rotation
  (`max(seat_order) + 1`); any `Agent` row is allowed (template-only curation is a UI concern, not
  a backend constraint). See `docs/decisions.md` for the inferred `remove` endpoint shape (the
  architect's spec didn't give one) and a verified, disclosed limitation: mid-session add only
  works when the new participant's role is already permitted by the mode's `Roster` (true
  automatically for M2.11's wildcard-roster discussion modes, not for a hypothetical fixed-roster
  mode).
- `src/orchestrator/floor/raise_hand.py` — M3.2 fix: `RaiseHandFloorPolicy.next()` now filters
  `raised` by `view.muted` as its very first step, before the ADDRESSED short-circuit. This was a
  real, previously-unfiltered gap (unlike `RoundRobinFloorPolicy.next_seat()`, which already
  filtered `muted` since M2.6) — a muted participant who still got scored or self-reported a hand-
  raise, including an ADDRESSED one, could win the floor. Mute is now an absolute eligibility gate
  nothing overrides, in both floor policies. See `docs/decisions.md`.
- `src/orchestrator/moderator/runner.py` — M3.2: `ConversationView.muted` (`_build_view`) is now
  the union of `SessionAgent.muted` and `SessionAgent.removed_at IS NOT NULL` — a removed
  participant folds into the exact same floor-eligibility filter as a muted one, no new
  `FloorPolicy`-layer concept needed. `_pending_opening_participant` also excludes `view.muted`
  (previously only checked "hasn't spoken yet"). `self._personas` (a constructor-time-frozen
  snapshot of the roster at launch) is gone, replaced by `_current_personas(muted)`, queried fresh
  from `SessionAgent`/`Agent` on every `_collect_hand_raises` call — needed both to exclude a
  muted participant from the scorer and to make a mid-session "add" visible to it at all (a late
  joiner was never in the old frozen list). A participant added mid-session gets one opening-style
  grant in raise-hand mode specifically, via `_pending_opening_participant` re-invoked after
  `self._opening_done` — round-robin doesn't get this special case (being inserted into
  `seat_order` already guarantees them a turn when the rotation reaches them). See
  `docs/decisions.md`.
- `src/orchestrator/reconcile.py` (M2.9) — `reconcile_on_startup(sandbox_provider, sessionmaker,
  launch_runner)`, called once from `app.py`'s FastAPI `lifespan` before the process starts serving
  requests. Sequencing: `SandboxProvider.reconcile()` runs first (a trustworthy `Sandbox` row is
  needed before waking anyone against it), then every session in a resumable status
  (`starting`/`active`/`stopping`/`cancelling`; `needs_human` is a pause, excluded) gets relaunched
  via the `launch_runner` closure `app.py` partially applies, each attempt isolated in its own
  try/except (`ReconcileReport`: `relaunched`/`skipped_orphaned`/`failed_to_launch`). A session whose
  sandbox is confirmed gone or was never created gets `STATUS_ORPHANED` (`"orphaned"`) instead of
  being relaunched — distinct from both `"active"` and the generic failure status, so a future
  recovery flow can specifically target it. Tolerates `SandboxProvider.reconcile()` failing (treats
  it as "no drift info", never as "everything's gone") — see `docs/decisions.md` for why, and for a
  second startup-must-never-fail guard in `app.py`'s `lifespan` itself. `ModeratorRunner` (M2.7)
  gained an unconditional pending-grant check (`_pending_grant`/`_resume_pending_grant`) so a
  relaunched runner resumes an outstanding, unanswered assignment instead of computing a fresh
  decision from scratch; `POST /sessions/{id}/stop` (M2.8) now also records a durable `kind="x-stop"`
  message for `reason` (see `docs/decisions.md` for why `synthesize` didn't need the same fix).
- `src/orchestrator/telemetry.py` (M2.10) — `configure_tracing()`: a global OTel `TracerProvider`,
  `OTLPSpanExporter` if `OTEL_EXPORTER_OTLP_ENDPOINT` is set else `ConsoleSpanExporter`, always-on
  sampling. Called once from `app.py`'s `lifespan` (not at import time — see `docs/decisions.md` for
  why that ordering matters for tests). Every module gets its own tracer the standard OTel way
  (`trace.get_tracer(__name__)`), not through a constructor-injected seam. Spans, created inline at
  each real call site: `moderator.run_once` (one per loop iteration; `bayto.session_id`,
  `bayto.round`) → `moderator.grant_wait` (the wait-for-response step; `bayto.participant`,
  `timeout_s`, `outcome`) → `turn.process` (Message→Turn construction; `bayto.turn_id`,
  `bayto.participant`, `bayto.round`, plus `gen_ai.usage.input_tokens`/`output_tokens` and
  `bayto.cost_usd` only if the agent self-reported them — never estimated). `moderator.summarize`/
  `moderator.synthesize` (siblings of `grant_wait` under `run_once`, not nested in it) and
  `floor.score` live inside `AnthropicSummarizer`/`AnthropicSynthesizer`/`AnthropicHandRaiseScorer`
  themselves (real `gen_ai.request.model`/`gen_ai.usage.*` from the actual Anthropic response) —
  `Fake*` seams create no spans at all. Deliberately no session-spanning umbrella span (a session
  can outlive a process, per M2.9); every span carries `bayto.session_id` instead. `Session.stop_reason`
  (new column) is set on every terminal path; budget-exceeded is the one stop trigger that skips
  synthesis entirely (product-owner-confirmed) via a new `ModeratorRunner._end_without_synthesis`.
- `src/orchestrator/seed.py` (M2.11) — idempotent seed data, run via `python -m orchestrator.seed`
  after editing an agent template or a `modes/*.yaml` file. Upserts `Agent`/`Mode` rows by natural
  key (`name`) via `INSERT ... ON CONFLICT ... DO UPDATE`, which needed a new migration adding a real
  unique constraint on both columns (`uq_agent_name`/`uq_mode_name` — Postgres has no implicit one to
  use as the conflict target). Six `Agent` rows (`kind="native"`, all on the catalogue's default model,
  product-owner-confirmed `system_prompt`/`stance`): Architect, Security Reviewer, PM, Lawyer,
  Customer, Historian. Three `Mode` rows matching the checked-in `modes/{open-chat,debate,
  brainstorm}.yaml` files (never the other way around — `modes_registry.resolve_mode` always
  re-reads the YAML file directly at session-run time, this script only keeps the DB row in sync for
  whatever introspects it directly; see `modes/README.md` and `docs/decisions.md`). A plain script,
  not an Alembic data migration — same "config that changes independently of code shouldn't be
  frozen into migration history" reasoning as M2.5's mode files.
- `team-roles/*.yaml` (M2.11, repo root, not under `orchestrator/`) — the 7 team roles from
  docs/agent-communication-protocol.md's table, transcribed one file per role. Reference/
  documentation content for humans authoring new modes; no runtime loader consumes these anywhere
  (verified against the repo). Deliberately not in the repo-root `roles/` directory — that's a
  different, already-in-use M1.8/M1.9 catalog (`acp.roster`) that assembled this actual dev-team
  sandbox — see `team-roles/README.md` and `docs/decisions.md` for why.
- `tests/` — `test_health.py` (the required passing test, no DB needed), `test_acp_dependency.py`, `test_db.py`,
  `test_models_shape.py` (schema/mirror-shape checks, no DB needed), `test_live_migration.py` / `test_mirror.py`
  (run against a real Postgres via `DATABASE_URL`, using the shared `live_schema`/`live_sessionmaker` fixtures
  in `conftest.py`; skip cleanly if none is reachable). `test_mirror.py::test_pubsub_fanout_in_order` needs no
  DB at all. `test_sandbox_diff.py` (pure `_diff` unit tests, no DB), `test_sandbox_provider.py` (ABC contract,
  no DB), `test_local_sandbox.py` (`LocalSbxSandboxProvider` against a `FakeSbxRunner`; most cases use
  `live_sessionmaker` for real DB reads/writes, two argv-only cases need no DB at all). `test_conversation.py`
  (`OrchestratorConversation` against a real tmp_path factory dir; no DB or sbx needed — mode-YAML parsing
  itself is tested in `agent-comms/tests/test_modes.py`). `test_floor_round_robin.py` / `test_floor_raise_hand.py`
  (pure, no I/O — fixture `ConversationView`s and plain `HandRaise` lists). `test_floor_scorer.py` (a canned
  `tool_use` response fixture parsed through `AnthropicHandRaiseScorer`'s real parsing code, plus a fake
  Anthropic client verifying the request shape — no live API call or credentials needed).
  `test_moderator_runner.py` (M2.7): `ModeratorRunner.run_once()` against real Postgres rows
  (task/mode/agent/session/session_agent/turn/artifact), a real tmp_path `FileTransport` via
  `OrchestratorConversation` (no sbx needed), and fakes for the sandbox provider/scorer/summarizer/
  synthesizer (no live sbx CLI or Anthropic credentials needed) — covers the opening pass, missing-meta
  warn-and-continue, grant timeout/retry/escalation, every stop condition (max-rounds, budget,
  no-new-arguments, external-status-change vs. the needs_human pause, convergence), the minority-report
  trigger/no-trigger mechanics, and self-reported hand-raise parsing. `fakes.py` (not a test module
  itself): `FakeSandboxProvider`, shared with `test_api_sessions.py`.
  `test_modes_registry.py` (M2.8, pure): `resolve_mode`'s not-found/parse-error/env-var-override paths
  against real fixture files. `test_api_tasks.py` (M2.8): `POST /tasks` against real Postgres.
  `test_api_sessions.py` (M2.8): the full REST lifecycle against real Postgres with
  `app.dependency_overrides` swapping in `FakeSandboxProvider`/`FakeSummarizer`/`FakeSynthesizer` — an
  actual session runs create → start → opening pass → a stop condition → synthesis end to end within
  the test process (real `MessageMirror`/`PubSub`/`FileTransport`, only the sbx/Anthropic calls are
  faked), plus the round-robin-interject-does-not-reorder acceptance test and SSE backlog/live-tail
  checks. A shared `_wire_test_env` fixture cancels any still-running mirror/runner background tasks
  before each test's Postgres schema gets torn down (a leaked task from one test polling
  already-dropped tables was a real, fixed test-isolation bug during development).
  `test_reconcile.py` (M2.9): `reconcile_on_startup`'s selection/orphan/failure-isolation logic
  against real Task/Session/Sandbox rows with a spied `launch_runner` (no real `ModeratorRunner`
  needed) — includes the exact acceptance test product-owner asked for (one session's sandbox
  missing, other live sessions in the same pass unaffected) and the `SandboxProvider.reconcile()`-
  itself-fails case. `test_moderator_resume.py` (M2.9): two independent `ModeratorRunner` instances
  against the same real Postgres + real tmp-dir factory directory, simulating a crash between an
  assignment being durably sent and its response landing — asserts the resumed runner re-wakes
  rather than re-deciding, sends no duplicate assignment, and then proceeds exactly as a single
  continuous runner would have.
  `test_moderator_summarizer.py` / `test_moderator_synthesizer.py` (M2.10, new files — these two
  Anthropic-backed seams previously only had indirect coverage via `FakeSummarizer`/`FakeSynthesizer`
  in `test_moderator_runner.py`): request/response parsing against a fake injected client (no live
  API call), plus the `moderator.summarize`/`moderator.synthesize` span tests (real usage attributes
  from a canned response with `.usage` set, omitted when absent, and confirmation that the `Fake*`
  seams create no spans at all). `test_floor_scorer.py` gained the equivalent three `floor.score`
  span tests. `test_moderator_runner.py` gained `test_run_once_creates_the_expected_span_hierarchy`
  (a real `AnthropicSummarizer` against a real Postgres session, asserting `moderator.run_once` →
  `moderator.grant_wait` → `turn.process`, with `moderator.summarize` as a sibling of `grant_wait`,
  not nested under it), a missing-meta span test (no `gen_ai.usage.*`/`bayto.cost_usd` attributes
  when the participant never self-reported them), and a grant-timeout span test (`outcome="timeout"`
  on `moderator.grant_wait`). `conftest.py` gained a session-scoped autouse fixture installing one
  shared `InMemorySpanExporter`-backed `TracerProvider` before any test runs — OTel's
  `set_tracer_provider` is a process-global, once-only call, and `configure_tracing()` is only
  invoked from `app.py`'s `lifespan`, so the fixture must win that race unconditionally (see
  `docs/decisions.md`). `test_api_sessions.py` gained `test_create_session_rejects_a_non_positive_budget`
  (`tokens`/`dollars` ⩽ 0 → 422 via the new `Field(gt=0)` validation).
  `test_seed.py` (M2.11): `seed.py`'s agent/mode upserts against real Postgres — all six/three rows
  land with the expected shape, a second run doesn't duplicate them, and a content tweak (a
  monkeypatched `AGENT_TEMPLATES`) updates the existing row in place (same `id`) rather than erroring
  or inserting a second one. `test_modes_registry.py` gained three tests parsing the real, checked-in
  `modes/{open-chat,debate,brainstorm}.yaml` files (no DB, no fixture files — `resolve_mode`'s default
  `modes_dir()` already points at the repo's real `modes/` directory). `test_team_roles.py` (M2.11,
  pure, no DB): a light YAML-syntax-and-expected-keys check over `team-roles/*.yaml` — nothing
  programmatic consumes these files, so this isn't a loader/parser test suite, just confirms the
  content is well-formed and matches what `team-roles/README.md` documents. `test_reconcile.py`'s
  `_make_session` helper had its hardcoded `mode_name="m"` default changed to a fresh
  `f"m-{uuid.uuid4()}"` per call — several of its own tests create more than one session per test
  body, which M2.11's new `uq_mode_name` constraint turned into a real (if harmless-until-now)
  fixture collision; caught by running the full live suite, not anticipated in advance. `test_modes.py`
  / `test_send_policy.py` (agent-comms) gained the `"*"` wildcard-roles coverage: `Roster.can_send`/
  `SendPolicy.check` both accept any sender/recipient when the roster declares an open `"*"` role, a
  role listed alongside a `"*"` entry still uses its own list, and the pre-existing
  unlisted-role-is-unrestricted default is unchanged when no `"*"` entry exists.
  `test_budget.py` (M3.1, new): `session_usage` against real Turn rows — sums correctly across
  several turns, zero for a session with no turns, and a turn with no self-reported meta
  contributes 0 rather than propagating NULL through the sum. `test_api_modes.py` (M3.1, new):
  `GET /modes` against a real fixture-backed `Mode` row, plus the two failure-isolation cases
  (a `Mode` row whose YAML file is missing, and one whose YAML is syntactically broken) — both
  return the other modes rather than 500ing. `test_api_agents.py` (M3.1, new): `GET /agents/templates`
  returns the expected shape and excludes a non-`"native"` `Agent` row. `test_api_tasks.py` gained
  `GET /tasks` coverage: null status/artifact for a task with no sessions, status derived from the
  most-recently-*started* session (not insertion order), an unstarted session still counts as "last"
  when it's the task's only session, and `output_artifact_id` links the `"synthesis"` `Artifact`
  specifically, never a `"minority_report"` one. `test_api_sessions.py` gained `GET /sessions/{id}`
  coverage: 404 for an unknown session, all-zero/empty usage and turn_counts before any turns exist,
  and — after running a real session to completion the same way `test_start_runs_the_session_to_completion`
  does — `round`/`usage`/`turn_counts` cross-checked directly against the real inserted `Turn` rows
  rather than hardcoded expected numbers.
  `test_floor_raise_hand.py` gained the M3.2 mute-is-absolute coverage: a muted participant never
  wins via ranking, never wins even when explicitly ADDRESSED, and "everyone muted" is treated as a
  quiet round — all through the public `next()` path, not a hand-constructed internal state.
  `test_moderator_runner.py` gained five M3.2 end-to-end tests against real `ModeratorRunner.run_once()`
  calls (not just "the DB row changed"): muting the next-due participant mid-rotation skips them;
  removing one does too, with a direct `Turn` query proving their prior turns stay unchanged;
  adding a participant mid-session eventually gets them a real round-robin turn; the same for
  raise-hand mode, with a scorer that raises `AssertionError` if called while the late-joiner's
  opening-style grant is still pending (proving it's genuinely NOT scored competition); and a
  participant muted from session start never speaks at all and is never offered to the scorer
  (captured via a scorer stub recording what personas it received). `test_api_participants.py`
  (M3.2, new): the REST contract for all four participant-lifecycle endpoints — mute/unmute,
  remove's idempotency, add's seat_order auto-increment and explicit-override, every 404/409 case
  (unknown session, never-a-participant, already-a-participant, re-adding after remove,
  session-not-live), against directly-constructed fixture rows (no live session actually runs —
  the runner-level behavior is `test_moderator_runner.py`'s job).

## Run tests

    cd orchestrator
    uv venv --python 3.12
    uv sync --extra dev
    .venv/bin/pytest -q

All tests pass with no DATABASE_URL set; `test_live_migration.py`'s one test skips instead of failing when no
Postgres is reachable. Point `DATABASE_URL` at a real Postgres (e.g. a throwaway `docker run postgres:16-alpine`
bound to `127.0.0.1`) to also exercise it.

## Database / Alembic — verified live (M2.2, M2.3)

Verified end to end against a real, throwaway Postgres via the local Docker daemon (`postgres:16-alpine`, port
bound to `127.0.0.1` only, a random dev-only password generated at test time, container removed afterwards):
`alembic revision --autogenerate` produced the migration above with no manual edits needed, `alembic upgrade
head` applied it, `alembic check` reported no drift, a real insert/select round-trip through the ORM models
worked (including the `"from"`/`"to"` reserved-word columns on `message`, which Postgres/SQLAlchemy auto-quote),
and `alembic downgrade base` cleanly dropped every table.

M2.3's mirror tests ran against the same kind of throwaway container and passed: message ordering, idempotency
under re-polling, resume-after-restart (a brand-new `MessageMirror` instance only mirrors what's genuinely new),
and a report correctly deferred until its message is mirrored. See the PR description for the exact commands.

M2.4's `LocalSbxSandboxProvider` tests ran against the same kind of throwaway container and passed: `create` is
idempotent and inserts/updates the one `sandbox` row per task, `stop` is no-op-safe once already stopped, a
failed `sbx` command raises `SandboxCommandError` and leaves the DB row unmodified, and `reconcile` correctly
marks a gone sandbox removed, syncs a live one's status, and reports (without touching) an orphan. The `sbx`
CLI itself is stubbed with a `FakeSbxRunner` — no real `sbx` binary is available in this dev-team sandbox (see
`docs/decisions.md`, 2026-09-29).

M2.6 touches no schema (`alembic check` still reports no drift). Its `FloorPolicy`/`HandRaiseScorer` tests need
no DB at all — `AnthropicHandRaiseScorer` is verified only against a canned Anthropic `tool_use` response
fixture, not a live API call; no `ANTHROPIC_API_KEY` or network egress is assumed available in this dev-team
sandbox (see `docs/decisions.md`, 2026-09-29, for the same-shape disclosure as M2.4's `sbx` CLI gap).

M2.7 adds one migration (`c2ff4bd6d11d_m2_7_rolling_summary_columns_on_session.py`): three nullable-or-defaulted
columns on `session` (`rolling_summary`, `rolling_summary_through_seq`, `stale_argument_count`, the last with
a `server_default='0'` so it backfills safely on a non-empty table). Verified the same way as M2.2/M2.3/M2.4
against a real throwaway Postgres: `alembic upgrade head` applied cleanly, `alembic check` reported no drift,
and `alembic downgrade base` cleanly dropped the new columns. `ModeratorRunner`'s tests ran against the same
kind of throwaway container and passed: opening-pass sequencing, Turn-row construction (including the
missing-meta warn-and-continue path — this surfaced a real Alembic logging bug, `disable_existing_loggers`
silently disabling `orchestrator.moderator`'s logger; fixed in `alembic/env.py`, see `docs/decisions.md`),
every stop condition, the needs_human-pause-vs-external-stop distinction, and the minority-report mechanics.
`AnthropicSummarizer`/`AnthropicSynthesizer` are verified only via canned response fixtures, same disclosure
as M2.6's `AnthropicHandRaiseScorer` — no live Anthropic API call was attempted.

M2.8 adds one migration (`762bc15388e8_m2_8_task_created_at_column.py`): a `created_at` column on `task`
(`server_default=now()` for safe backfill), needed to fulfill `POST /tasks`'s literal response contract --
`task` had no creation timestamp before this (see `docs/decisions.md`). Verified upgrade/check/downgrade
against a real throwaway Postgres, same as every prior migration. `test_api_sessions.py` ran a full session
end to end against the same kind of container: create → start (sandbox create/start_team via a
`FakeSandboxProvider`, a real per-session `MessageMirror` + `PubSub` + `FileTransport`) → opening pass →
round-robin grants → a `max_rounds` stop condition → final synthesis, landing on `Session.status ==
"finished"` with a `synthesis` `Artifact` -- entirely within the test process. Also verified: create-session
validation (unknown task/mode/agent → 422, a `Mode` row whose YAML file is missing → 422), start's
transition legality (409 on double-start, 404 on a missing session), interject (lands in the transcript,
409 before start, and the round-robin-rotation-unaffected acceptance test), stop (`synthesize=true` runs
synthesis, `synthesize=false` skips it, 409 on a session that was never started), and SSE (backlog replay
via `?since_seq`, and that a session with nothing live to tail closes the stream immediately rather than
hanging). `AnthropicSummarizer`/`AnthropicSynthesizer`/`AnthropicHandRaiseScorer` remain unverified against
the live Anthropic API, and `LocalSbxSandboxProvider` remains unverified against the live `sbx` CLI --
same compound gap M2.4/M2.6/M2.7 already disclosed; M2.8 doesn't close it, only tests around it with fakes.

M2.9 touches no schema (`alembic check` still reports no drift -- `STATUS_ORPHANED` is just a new
string value in the already-free-form `Session.status` column). Verified: `reconcile_on_startup`'s
relaunch/orphan/failure-isolation selection logic against real Task/Session/Sandbox rows (10 tests,
including the exact one-orphan-others-unaffected acceptance test and a `SandboxProvider.reconcile()`
failure not mass-orphaning); resume correctness via two independent `ModeratorRunner` instances
against the same real Postgres + tmp-dir factory directory simulating a crash between an assignment
being sent and its response landing (3 tests) -- the resumed instance re-wakes rather than
re-deciding, sends no duplicate assignment, and then proceeds exactly as a continuous runner would
have. Also reran the full M2.2-M2.8 suite to confirm the new `lifespan` hook doesn't regress
`test_health.py` (which uses `TestClient(app)` and therefore DOES trigger the new startup
reconciliation, unlike `test_api_sessions.py`'s bare `ASGITransport`, which doesn't) -- it still
passes standalone, with neither a live `sbx` CLI nor a reachable Postgres, in about a second.
`AnthropicSummarizer`/`AnthropicSynthesizer`/`AnthropicHandRaiseScorer` and `LocalSbxSandboxProvider`
remain unverified against live credentials, same compound gap as always -- `SandboxProvider.reconcile()`
is now also invoked at startup, not a new instance of the gap.

M2.10 adds one migration (`85d8f94a9824_m2_10_session_stop_reason_column.py`): a single nullable
`stop_reason` `String` column on `session` (no `server_default` needed -- nullable, same pattern as
M2.9's `STATUS_ORPHANED`, a free-form status-adjacent value rather than an enum type change).
Verified upgrade/check/downgrade against a real throwaway Postgres, same as every prior migration.
The budget-cap enforcement mechanism itself was already fully built in M2.7/M2.8; this milestone's
actual scope was narrower than the name suggests -- `Field(gt=0)` validation on `BudgetIn`'s
`tokens`/`dollars`, the `stop_reason` column, and the OTel spans described under `telemetry.py`
above. Mid-turn budget enforcement (a cap can only trip between turns, not interrupt one already in
flight) is an accepted architecture limit, not a gap -- product-owner confirmed no `GET
/sessions/{id}` endpoint was needed for this either. `test_moderator_runner.py`'s
`test_budget_exceeded_stops_the_session` is the literal acceptance test: a session forced over
budget produces zero additional LLM calls after the cap trips, ends with `stop_reason ==
"budget_exceeded"` and no synthesis `Artifact` row, while `test_max_rounds_stops_and_runs_synthesis`
in the same file confirms a max-rounds stop in the same suite still produces one. OTel spans:
verified span hierarchy and attribute correctness against real Postgres rows (see the
`test_moderator_runner.py`/`test_floor_scorer.py`/`test_moderator_summarizer.py`/
`test_moderator_synthesizer.py` bullets above) using OTel SDK's own `InMemorySpanExporter` -- no
real OTLP collector is available in this dev-team sandbox, so the `OTLPSpanExporter` branch of
`configure_tracing()` itself is unverified live, same compound-gap disclosure as the Anthropic API
and `sbx` CLI gaps above (see `docs/decisions.md`, 2026-09-30).

M2.11 adds one migration (`f73079274d8f_m2_11_unique_constraints_on_agent_name_.py`): a real unique
constraint on `agent.name` and `mode.name` (`uq_agent_name`/`uq_mode_name`, explicitly named in the
ORM model rather than left to Postgres's auto-naming, so `alembic check` never drifts against an
unnamed DB-side constraint), needed as the conflict target for `seed.py`'s
`INSERT ... ON CONFLICT (name) DO UPDATE`. Verified upgrade/check/downgrade against a real throwaway
Postgres, same as every prior migration -- downgrade also re-verified as a genuinely separate step
here (autogenerate initially rendered an unnamed `drop_constraint()` that alembic itself warns will
fail as rendered; fixed by naming both constraints explicitly in the model before regenerating, not
by hand-patching the migration file). `test_seed.py` ran against the same kind of throwaway
container: all six `Agent` rows and all three `Mode` rows land with the expected shape, a second run
doesn't duplicate them, and a monkeypatched content tweak updates the existing row in place (same
`id`) rather than erroring or inserting a second one. Running the full live suite with the new
constraint in place surfaced one real pre-existing test-fixture collision (`test_reconcile.py`'s
`_make_session` default `Mode.name`, harmless before this constraint existed) -- fixed, see
`docs/decisions.md`. `AnthropicSummarizer`/`AnthropicSynthesizer`/`AnthropicHandRaiseScorer` and
`LocalSbxSandboxProvider` remain unverified against live credentials, same compound gap as always --
this task introduces no new live-dependent code path.

M3.2 adds one migration (`b97861c351c0_m3_2_session_agent_removed_at_column.py`): a single nullable
`removed_at` `DateTime(timezone=True)` column on `session_agent` (no `server_default` needed --
nullable, same pattern as every prior nullable-column migration in this series). Verified
upgrade/check/downgrade against a real throwaway Postgres. `test_floor_raise_hand.py`'s new mute-is-
absolute tests and `test_moderator_runner.py`'s five M3.2 end-to-end tests ran against the same kind
of container and passed; running the full live suite also surfaced a real `Roster`/`Conversation`-
layer limitation (a fixed-roster mode rejects addressing a role never declared in `mode.roles`,
discovered via a genuinely failing test, not reasoned about) -- disclosed, not fixed, since none of
M2.11's actual target discussion modes are affected (see `docs/decisions.md`). `test_api_participants.py`
(new) covers the REST contract for all four participant-lifecycle endpoints against real Postgres,
no sbx or Anthropic needed anywhere in this task.
