# Project-Level Rules

> Project-specific specialisation and corrections. Loaded after `org.md` and
> `team.md` as strict-additive guidance.
> Populated by practices-discovery and the self-learning loop.
>
> Use sparingly: most teams don't need a project layer. Reach for it
> only when this specific project needs stable, durable guidance beyond the
> team practice (for example, package-specific release checks or an additional
> regression suite for a legacy component).

## Way of Working

<!-- Project-specific specialisation. Example: -->
<!-- This monorepo requires package-scoped branch names and a package owner -->
<!-- review in addition to the team's normal merge policy. -->
<!-- A project that merges into another branch than team.md names says so on its own line, read before team.md's: -->
<!-- - **Integration branch**: develop -->

Bayto's own rules are in `AGENTS.md` in the repository root. Read it before any work. Where this file and `AGENTS.md`
differ, `AGENTS.md` wins.

- Before coding, read `docs/work-plan.md` (tasks), `docs/product-design.md` and `docs/agent-communication-protocol.md`.
- **Integration branch**: main. Work on a branch named `sbx/<short-task-name>` and open a pull request against `main`.
- Small commits; the message says what and why, and ends with the trailer line from `AGENTS.md`.
- Tick finished items in `docs/work-plan.md` in the same commit as the work.
- Record new decisions in `docs/decisions.md` by adding an entry at the end. AI-DLC's records under `aidlc/` do not replace it.


## Walking Skeleton

<!-- Project-specific specialisation. Example: -->
<!-- The walking skeleton must exercise the legacy service adapter as well -->
<!-- as the new service boundary. -->

## Testing Posture

<!-- Project-specific specialisation. -->

A task is done only when its tests pass with real exit codes. Report failures as failures.

| Part | Command | Needs |
| --- | --- | --- |
| Orchestrator | `cd orchestrator && BAYTO_REQUIRE_DB=1 python -m pytest -q` | a throwaway Postgres 16 at `DATABASE_URL`, never the one with real sessions |
| Control panel script | `python -m pytest -q scripts/tests` | |
| Protocol package | `cd agent-comms && python -m pytest -q` | `pip install -e ".[dev]"` |
| Web | `cd web && npx tsc -b && npm test` | `npm ci` |
| Whole app | `scripts/validate.sh` | a throwaway Postgres too: set `DATABASE_URL`, because the default is the development database. CI runs it on every pull request |


## Guard Policy

<!-- Project-specific. Mode: strict, relaxed, or off. Strict here holds for every intent, whatever one person asks in chat; relaxed or off here applies to every intent whose policy came from its scope, unless the person sets another; changing this line changes it. A section under the retired Change Control heading, written by an earlier release, is still read. -->

## Deployment

<!-- Project-specific specialisation. -->

## Code Style

<!-- Project-specific specialisation. -->

## Tech Stack

<!-- Technology choices locked for this project. -->

- Python 3.12 with `uv` and pydantic v2; FastAPI, SQLAlchemy and Alembic; Postgres 16.
- Web: React and TypeScript with Vite, vitest and oxlint.
- Tool versions are pinned in `versions.env`; change them there.


## Decided

<!-- Decisions made in earlier stages that should not be re-asked. -->
<!-- Format: DECIDED: [decision] (Stage [slug], [date]) -->

## Scope Overrides

<!-- Custom scope rules for this project. -->

## Forbidden

<!-- Populated by practices-discovery affirmation gate. -->
<!-- Format: - NEVER [behavior] (affirmed [date]) -->
<!-- Example: - NEVER throw exceptions across service layer boundaries (affirmed 2026-05-17) -->

- NEVER edit `vendor/`: it is copied third-party code (affirmed 2026-12-26)
- NEVER change or remove existing entries in `docs/decisions.md` (affirmed 2026-12-26)
- NEVER edit files that contain credentials, write secrets into the repository, or look for, print or store a token (affirmed 2026-12-26)
- NEVER commit to `main` or force-push (affirmed 2026-12-26)
- NEVER merge a pull request; a person does that, apart from the exception in `AGENTS.md` (affirmed 2026-12-26)


## Mandated

<!-- Populated by practices-discovery affirmation gate. -->
<!-- Format: - ALWAYS [behavior] (affirmed [date]) -->
<!-- Example: - ALWAYS use Result<T,E> for fallible operations in service layer (affirmed 2026-05-17) -->

## Corrections

<!-- Project-specific corrections from human feedback. -->
<!-- Format: NEVER/ALWAYS [behavior] (learned [date]) -->
