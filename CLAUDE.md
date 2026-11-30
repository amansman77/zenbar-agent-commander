# CLAUDE.md

Codebase map for AI agents working in this repository. Product-level framing
(what Zenbar is and why) lives in `README.md`; this file is about where code
lives, how a request flows, and what will bite you.

## What this is

Zenbar Agent Commander is a **control plane**, not an agent runtime. It creates
tasks, hands them to an agent runtime (Codex App Server by default, or a CLI
engine), watches the resulting event stream, and lets a human approve the
result. Zenbar never implements agent execution itself.

```
Web Commander (apps/web)
        │  HTTP + SSE
Orchestration API (services/api)
        │  RuntimeAdapter
Codex App Server (WebSocket) │ claude / grok / agy CLIs
        │
git worktree per task
```

## Repo layout

```
apps/web/            React + Vite web UI ("Web Commander")
packages/shared/     TypeScript types mirroring the API schemas
services/api/        FastAPI backend ("Orchestration API")
scripts/             dev server launchers (local and external/Tailscale mode)
```

`README.md` and this file are the only prose docs, on purpose. New context
belongs in whichever of the two it fits — README for what Zenbar is, this file
for how the code is arranged — rather than in a third document that nothing
links to.

## Backend — `services/api/app/`

Every module has a docstring; read it before reading the code.

| Layer | Files |
| ----- | ----- |
| HTTP | `main.py` (app wiring only), `routers/*.py`, `security.py` |
| Singletons | `runtime_registry.py` — engine adapters, `TaskOrchestrator`, model catalogs |
| Orchestration | `service.py` — `TaskOrchestrator`, the task lifecycle; `pipeline_runner.py` — prompt pipeline progression |
| Persistence | `models.py` (ORM), `repository/` (all DB access + serializers), `db.py` |
| Runtime | `runtime/` (adapter interface + Codex WebSocket adapter + mock + factory), `claude_adapter.py`, `grok_adapter.py`, `antigravity_adapter.py`, `cli_adapter_git.py` |
| Workspace | `workspace.py` (creates/removes the worktree), `workspace_git.py` (commit/push/diff inside it), `codex_project_trust.py` |
| Support | `schemas.py`, `streaming.py`, `ttl_cache.py`, `stale_session.py`, `model_catalog.py`, `pr_info.py`, `github_pr.py`, `repo_discovery.py`, `codex_profiles.py`, `app_server_manager.py` |

**Where endpoints live.** `main.py` only builds the app (lifespan, CORS, the
global auth dependency, `include_router`). Endpoints are grouped by resource:

```
routers/projects.py         /projects, /projects/discover, /projects/{id}/tasks
routers/project_prompts.py  /projects/{id}/prompts, /projects/{id}/pipelines
routers/conversations.py    /conversations...
routers/tasks.py            /tasks..., /sessions/{id}/turns
routers/runtime_info.py     /runtime/engines|models|profiles|skills|usage
routers/fs.py               /fs/browse
```

Routers import shared state from `runtime_registry.py`, never from `main.py` —
that is what keeps `main.py → routers → runtime_registry` acyclic. Helpers used
by more than one router live in `routers/common.py`.

**The repository package.** `repository/` is every read and write of the ORM
models, split by subject in dependency order: `naming` → `projects` → `prompts`
→ `tasks` → `events` → `conversations`, with `serializers.py` holding the
model-to-schema conversions. `events.py::append_event` is the single write path
for anything a runtime reports, which is why it is also what moves a task's
status and mirrors assistant messages into the conversation. Import from
`.repository`, not its submodules.

**The runtime package.** `runtime/` holds the `RuntimeAdapter` interface
(`base.py`) and the two adapters that ship with it — `app_server.py` for Codex
over WebSocket, `mock.py` for tests — plus `factory.py`, which builds one
adapter per engine at startup. The CLI engines live in `app/*_adapter.py` and
import `RuntimeAdapter` from the package. Import from `.runtime`, not its
submodules; the CLI adapters are imported lazily inside `factory.py` because
they import back from here.

**Layering rule:** routers do HTTP concerns only. Anything touching a runtime or
a task's state goes through `TaskOrchestrator`; anything touching the database
goes through the `repository` package. Routers do not use the ORM session
directly or manipulate tasks without orchestrator mediation.

**How a task runs.** A user message on a conversation
(`routers/conversations.py`) creates a task, then
`TaskOrchestrator.start_task()` prepares a git worktree, asks the engine's
`RuntimeAdapter` to start a session, and spawns a background consumer of that
session's events. Each event is normalized and persisted by the `repository`
package, may move the task's status, and is fanned out over SSE
(`streaming.py` → `GET /tasks/{id}/stream`) to the UI.

**One event consumer per task, bound to a session.** `_start_background_consumer`
keeps one consumer per task and records which session it reads. A path that
just opened a session (start, retry, follow-up, restart) replaces a consumer
still reading the previous one. A task read (`ensure_runtime_stream`) never
replaces a live consumer, because it can see the session_id from before a
restart committed. When the old consumer blocked the new one (2026-11-30), a
restarted turn ran to completion unrecorded, with only idle heartbeats showing.

**Task status.** Runtime events drive the status; the mapping is
`repository.map_status_from_event`. The two waiting states are deliberately
distinct and have been conflated before: `waiting_user_input` means the agent
asked the *user* a question mid-run and the answer goes back to the runtime,
while `waiting_result_approval` means the agent finished and a human has to
accept the result. Only the latter is approvable (`can_approve`), and for an
execute-mode task, approving it is also what merges the PR the agent opened
(`TaskOrchestrator.approve_task` with `merge_pr=True`, best-effort by design).

**A restarted session must never re-run `task.prompt`.** A replacement session
has no memory of the thread, and the request that *started* the task can be
many turns old — re-sending it makes the agent answer a question the user has
long since moved past (`resume_context.py`'s docstring has the original
incident, and it recurred on 2026-09-28 through the retry path). Both restart
paths now build their first input with `build_resume_prompt`: the follow-up
path from the message just sent, `_restart_with_fresh_session` from the
conversation's most recent *user* message. A restart also emits a
`session_restarted` event, which `append_event` mirrors into the conversation
as an assistant message — `agent_status` would be filtered out of the timeline,
and the conversation is where the seam actually needs to be visible.

**Every server request the App Server sends must get an answer.** A JSON-RPC
*request* blocks its turn until it is replied to. An unsupported method in
`runtime/app_server.py::_handle_server_request` can wedge the session. Connector
permission requests (`mcpServer/elicitation/request`) are answered with
`{"action": ...}`. The two `requestApproval` methods take `{"decision": ...}`.
`item/tool/requestUserInput` handles questions and `item/tool/call` handles the
conversation scheduling tool. The scheduling tool replies after the orchestrator
saves the requested follow-up on the conversation that owns the runtime's task.

**The stuck-session watchdog must not fire on a task waiting for a person.** A
turn blocked on an approval emits nothing but idle heartbeats, which is exactly
what `_auto_recover_stuck_session` treats as a wedged background process. It
therefore skips tasks in the two waiting statuses; without that it restarts the
turn, the same question comes straight back, and each restart leaves another
heartbeat consumer behind (90 restarts and three overlapping heartbeat streams
over 8 hours, 2026-09-28).

## Frontend — `apps/web/src/`

```
App.tsx        root: selection state and desktop vs mobile shell layout
api.ts         every HTTP call to the API
screens/       full surfaces (conversation list, conversation detail, prompts)
components/    reusable UI (diff view, timeline, forms, modals, badges)
components/prompts/  saved-prompt and pipeline editing
hooks/         data + browser hooks (useCommanderData, useCommanderMutations, useMobileNavigation, useRuntimeOptions, useSavedPrompts, SSE stream, breakpoint, notifications, prompts)
lib/           pure logic, no React (event classification, diff parsing, formatting, clipboard, savedPrompts)
styles/        CSS partials, imported in order by styles.css
```

CSS is order-sensitive: `styles.css` is only a list of `@import`s, kept in the
order the rules were in when it was one file. Add a rule to the partial that
owns its surface, and leave `styles/mobile.css` last — its media queries
override everything above them.

A few structural shapes get a shared base class in `styles/base.css` instead
of being redefined per component (currently just `.icon-button`, the circular
icon-only button shape). A new component that reuses one of these shapes adds
the base class alongside its own modifier class rather than restating the
base's properties; see the comment on `.icon-button` for why. This project
treats prose style guides as low-value — design consistency here means
consolidated CSS plus `apps/web/e2e/` (Playwright scripts that render the app
for real and check it, since jsdom cannot compute layout), not a written
document — so extend `.icon-button`-style base classes and
`e2e/check-shared-patterns.mjs` when adding another reused shape, not a new doc.

Dependencies flow one way: `App.tsx → screens → components → hooks → lib`. Put
anything testable without a DOM in `lib/`, where it gets a unit test next to it
(`lib/diff.test.ts` and friends).

The DOM-level tests are integration tests against the whole app, grouped by
surface — `App.shell.test.tsx`, `App.taskCreation.test.tsx`,
`App.taskDetail.test.tsx` — and they share `test/appHarness.tsx`, which owns the
fetch mock standing in for the API, the `fixtures` object a test seeds, and
`renderApp()`. A new integration test goes in the suite for its surface and
seeds `fixtures`; it should not build its own fetch mock.

`hooks/useCommanderData.ts` is where App's server queries live, and
`hooks/useCommanderMutations.ts` is where its server mutations and cache
invalidations live. `hooks/useMobileNavigation.ts` manages mobile screen
history and persistence.

`App.tsx` owns the selection state and shell layout, and components it renders
take what they need as props — `components/TaskDetailPanel.tsx` is the clearest
case, and its props type is that dependency surface written down.
Pushing that state into the components that use it is worthwhile, but it changes
when state resets, so it is not a mechanical change.

Server state is TanStack Query. `useTaskStream` keeps a task's caches live over
SSE while it is open, so most components should read from the query cache rather
than fetching again.

## Shared types

`packages/shared/src/index.ts` mirrors `services/api/app/schemas.py` **by hand**.
There is no code generation. Changing a request/response shape means editing
both files in the same change.

## Commands

```bash
pnpm dev                    # web + api locally (127.0.0.1:5173 / :8000)
pnpm dev:external           # bind 0.0.0.0 for phone/Tailscale access (15173 / 18000)
pnpm test                   # shared + web (vitest) + api (pytest)
pnpm lint                   # tsc --noEmit for shared + web
pnpm build
pnpm services:install       # run app-server/api/dashboard as launchd agents (see README)
pnpm deploy:web             # rebuild what the dashboard agent serves

pnpm --filter web test      # web only
.venv/bin/pytest services/api/tests -q   # api only, from the repo root
```

The Python venv is at the repo root (`.venv`), not inside `services/api`.
Install it with `python3 -m venv .venv && .venv/bin/pip install -e 'services/api[dev]'`.

## Gotchas

**Real databases sit where a stray path will find them.** The running service
uses `~/.zenbar/zenbar.db`: `scripts/services.sh` sets `ZENBAR_DATABASE_URL`
after loading the env files, so it never picks up the dev value. `dev-api.sh`
runs uvicorn with cwd `services/api`, so the default `sqlite:///./zenbar.db`
resolves to `services/api/zenbar.db`, an older copy that still holds real user
data. Importing `app` from `services/api` with no env set resolves to that same
file. `tests/conftest.py`
therefore *overwrites* `ZENBAR_DATABASE_URL`, `ZENBAR_RUNTIME_MODE` and the auth
env vars unconditionally rather than using `setdefault` — a developer shell that
exports the real values would otherwise point the whole test suite, including
fixtures that `DELETE FROM tasks`, at production. Do not weaken that back to
`setdefault`, and be careful with any script that opens the database directly.

**Import-time side effects.** `app/__init__.py` does `from .main import app`, so
importing anything from `app` constructs the runtime adapters and locks in
`db.py`'s module-level `DATABASE_URL`. Env vars must be set before the first
`app` import, which is why `conftest.py` sets them at the top.

**Engines are per task.** `ZENBAR_RUNTIME_MODE` only picks the *default* engine;
`create_engine_adapters()` builds all of them, and a task's `engine` column
decides which adapter serves it. A task stored with `""` for engine means "the
default engine" — use `or`, not `??`/`or None`, when reading it.

**Auth.** With `ZENBAR_API_TOKEN` set, every route requires it (header
`X-Zenbar-Token`, bearer, or `?token=`). With no token, only loopback clients are
allowed unless `ZENBAR_ALLOW_UNAUTHENTICATED_REMOTE=true`. Remote access is
expected to be over Tailscale, and `ZENBAR_CORS_ORIGINS` must list the Tailscale
origin for the phone UI to work.

**Workspaces are real git worktrees** under `ZENBAR_WORKSPACE_ROOT`, branch
`task/<slug>-<shortid>`. Deleting a task must go through
`workspace.cleanup_workspace()` so the worktree is deregistered from the parent
repo, not just removed.

**`ZENBAR_WORKSPACE_ROOT` must have no symlink below the top level.** Codex's
sandbox resolves a top-level alias like `/tmp -> /private/tmp` but refuses a
writable root with a symlink under it, and it refuses per *tool call*: the task
stays `running` and emits only heartbeats while every `exec_command` and
`apply_patch` fails, with the reason visible in the App Server's log alone.
`workspace.py::_assert_sandbox_safe_root` mirrors that rule so the task fails
at start instead. Note that changing the root does not move existing tasks —
they keep the absolute `workspace_path` they were created with, so each one
re-prepares its workspace the next time it starts.

**Re-preparing a workspace must not destroy the task's work.** `start_task`
calls `prepare_workspace` again whenever `task.workspace_path` no longer
resolves, which every pre-existing task does after `ZENBAR_WORKSPACE_ROOT`
changes. So `prepare_workspace` adopts a directory that is already the
worktree for the task's branch instead of deleting it, and attaches to an
existing branch (`worktree add <path> <ref>`) instead of `-b`, which fails with
"a branch named ... already exists" and leaves the task unable to retry at all.
It also prunes with `--expire=now`, because a deleted worktree's registration
otherwise blocks reuse of its branch for `gc.worktreePruneExpire` (3 months).

**A task can hold an active status with no runtime session.** `start_task`
moves a task to `starting` before it opens one, so a failure in between (a
workspace that cannot be prepared) strands it there. Every route out of that
state has to keep working: `POST /tasks/{id}/stop` deliberately skips
`assert_actionable`, `TaskOrchestrator.stop_task` marks a sessionless task
`stopped` rather than raising, and each caller of `start_task` fails its task
on a start failure. Weakening any of those puts the task back to being fixable
only by editing the database.

## Conventions

- Comments explain *why*, especially when the code encodes a bug that was
  actually hit; the existing ones are worth preserving verbatim when moving code.
- User-facing strings in the web UI are Korean; code, identifiers and comments
  are English.
- New API endpoints go in the router for their resource, with the request/response
  models in `schemas.py` and the TS mirror in `packages/shared`.
- New backend test files: `tests/conftest.py` runs first regardless of file name,
  so env safety is handled — but never add a test that writes to a database path
  it did not create.
