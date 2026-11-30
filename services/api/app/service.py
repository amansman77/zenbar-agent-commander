"""TaskOrchestrator: the task lifecycle, sitting between routers and runtimes.

Starts/stops/approves/retries tasks, prepares and cleans up task workspaces,
consumes each runtime session's event stream in the background, persists the
resulting events and status transitions, advances prompt pipelines, and
reconciles tasks left active across a restart.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .github_pr import MergeResult, merge_pull_request_for_branch
from .db import SessionLocal
from .models import Project, Task, utcnow
from .repository import (
    add_conversation_message_for_task,
    append_event,
    clear_runtime_session,
    create_run,
    create_scheduled_action,
    create_turn,
    delete_task as db_delete_task,
    get_latest_run,
    get_conversation_for_task,
    get_project,
    get_task,
    has_running_scheduled_action,
    replace_diff,
    list_events,
    latest_user_message_for_task,
    list_recent_conversation_messages,
    serialize_diff,
    serialize_event,
    serialize_task_detail,
    set_task_pipeline_step,
    set_task_workspace,
    set_task_status,
)
from .resume_context import (
    ENGINE_SWITCH_CHAR_BUDGET,
    ENGINE_SWITCH_MESSAGE_LIMIT,
    RECENT_MESSAGE_LIMIT,
    ResumeMessage,
    build_resume_prompt,
    engine_switch_notice,
    fit_to_budget,
)
from .attachments import message_runtime_content
from . import workspace_git
from .codex_profiles import get_profile
from .runtime import ENGINE_LABELS, AppServerWebSocketAdapter, RuntimeAdapter, RuntimeSessionReattachError
from .schemas import (
    CreateScheduledActionRequest,
    RespondTaskRequest,
    RuntimeEvent,
    RuntimeStartRequest,
    TaskCommitRequest,
    TaskDiff,
    TaskGitActionResponse,
    TaskPushRequest,
)
from .streaming import broker
from .workspace import PreparedWorkspace, cleanup_workspace, prepare_directory_workspace, prepare_workspace

from .pipeline_runner import advance_pipeline_if_needed
from .stale_session import is_stale_session_error

logger = logging.getLogger(__name__)

# Back-compat alias
_is_stale_session_error = is_stale_session_error


class TaskOrchestrator:
    ACTIVE_TASK_STATUSES = {"starting", "running", "waiting_user_input", "waiting_result_approval"}

    def __init__(
        self,
        adapters: dict[str, RuntimeAdapter],
        default_engine: str = "codex",
        codex_provider_adapters: dict[str, RuntimeAdapter] | None = None,
    ) -> None:
        self.adapters = adapters
        self.default_engine = default_engine
        # Codex adapters for App Servers pinned to one provider (see
        # create_codex_provider_adapters), keyed by provider id.
        self.codex_provider_adapters = codex_provider_adapters or {}
        # Back-compat alias: main.py's model_catalog and several tests reach
        # into `orchestrator.adapter` directly, expecting "the" adapter. Keep
        # it pointed at the default engine's (same object as adapters[...],
        # not a second instance — see create_engine_adapters' docstring).
        self.adapter = adapters[default_engine]
        self._launching_followups: set[str] = set()
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._stream_tasks: dict[str, asyncio.Task[None]] = {}
        # The session each _stream_tasks entry is reading. One consumer per
        # task is the rule, but a task changes session (a restart, an engine
        # switch), and a consumer still reading the old one must not count as
        # "already streaming" the new one -- see _start_background_consumer.
        self._stream_sessions: dict[str, str] = {}
        # codex-rs has no watchdog of its own for a backgrounded shell/PTY
        # process (unified_exec) that nobody ever polls again -- confirmed by
        # reading process_manager.rs, 2026-08-31: it only exposes explicit
        # terminate_process()/terminate_all_processes(), no idle reaper. When
        # that happens the session keeps reporting itself alive forever while
        # producing nothing but idle_heartbeat events. Mitigated here instead
        # of in the fork, since it's a narrower, testable, control-plane-side
        # fix rather than surgery on an unfamiliar process manager that also
        # has to keep working for legitimate long-lived background processes.
        self._stuck_session_idle_seconds = float(
            os.getenv("ZENBAR_STUCK_SESSION_IDLE_SECONDS", str(15 * 60))
        )
        for adapter in (*adapters.values(), *self.codex_provider_adapters.values()):
            if isinstance(adapter, AppServerWebSocketAdapter):
                adapter.schedule_followup = self.schedule_followup

    def schedule_followup(self, task_id: str, request: CreateScheduledActionRequest) -> None:
        """Save a Codex tool's follow-up in the conversation that owns its task."""
        if request.run_at <= utcnow():
            raise ValueError("The scheduled time must be in the future.")
        with SessionLocal() as db:
            conversation = get_conversation_for_task(db, task_id)
            if conversation is None or conversation.project_id is None or get_project(db, conversation.project_id) is None:
                raise ValueError("This turn does not have an active Zenbar project conversation.")
            create_scheduled_action(db, conversation.id, request)

    def _adapter_for(self, task: Task | None) -> RuntimeAdapter:
        engine = (task.engine if task is not None else None) or self.default_engine
        if engine == "codex" and task is not None and task.profile and self.codex_provider_adapters:
            # Since Codex 0.166 one App Server serves one provider, and every
            # task on a profile whose provider differed from config.toml's
            # failed at turn/start with "This chat uses azure, but your
            # current provider is openai" (2026-10-30). Such a task goes to
            # the App Server pinned to its provider. The profile is read on
            # each call, so a retry that changes the profile changes servers.
            profile = get_profile(task.profile)
            provider = profile.model_provider if profile else None
            if provider and provider in self.codex_provider_adapters:
                return self.codex_provider_adapters[provider]
        return self.adapters.get(engine, self.adapter)

    def _adapter_for_task_id(self, task_id: str) -> RuntimeAdapter:
        with SessionLocal() as db:
            task = get_task(db, task_id)
        return self._adapter_for(task)

    def _require_task(self, db: Session, task_id: str, action: str) -> Task:
        refreshed = get_task(db, task_id)
        if refreshed is None:
            raise RuntimeError(f"Task '{task_id}' disappeared while {action}")
        return refreshed

    async def _reattach_session_if_lost(self, db: Session, task: Task) -> bool:
        """Lets the adapter rebuild a session this process forgot.

        A task's runtime_session_id survives an API restart in the database,
        but the adapter's state for it does not. Without this, every restart
        turned the next message into "session expired", and the agent was
        restarted from a summary even when the engine still had the whole
        conversation (see RuntimeAdapter.reattach_session). Returns whether
        the adapter holds the session now.
        """
        session_id = task.runtime_session_id
        if not session_id:
            return False
        adapter = self._adapter_for(task)
        if adapter.knows_session(session_id):
            return True
        project = task.project
        if not task.workspace_path or (project is None and task.workspace_type != "directory"):
            return False
        request = RuntimeStartRequest(
            task_id=task.id,
            title=task.title,
            prompt="",
            engine=task.engine,
            model=task.effective_model or task.model or "default",
            profile=task.profile,
            reasoning_effort=task.reasoning_effort if task.reasoning_effort in {"low", "medium", "high"} else "medium",
            repo_path=project.repo_path if project else task.workspace_path,
            working_directory=task.workspace_path,
            default_branch=project.default_branch if project else "",
            execution_mode=task.execution_mode,  # type: ignore[arg-type]
            workspace_type=task.workspace_type,  # type: ignore[arg-type]
            workspace_ref=task.workspace_ref,
        )
        return await adapter.reattach_session(session_id, request)

    def ensure_runtime_stream(self, task_id: str, session_id: str | None) -> None:
        if not session_id:
            return
        adapter = self._adapter_for_task_id(task_id)
        if not adapter.stream_in_background or not adapter.knows_session(session_id):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Called from a sync context without an active event loop.
            return
        # Any live consumer is left alone here, even one on another session:
        # this runs on every task read, and a read can see the session_id from
        # just before a restart committed the new one. Replacing a consumer is
        # for the paths that just opened a session (start, retry, follow-up).
        existing = self._stream_tasks.get(task_id)
        if existing is not None and not existing.done():
            return
        self._start_background_consumer(task_id, session_id, loop=loop)

    def _start_background_consumer(
        self,
        task_id: str,
        session_id: str,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        existing = self._stream_tasks.get(task_id)
        if existing is not None and not existing.done():
            if self._stream_sessions.get(task_id) == session_id:
                return
            # The task has moved to another session, and nothing will ever
            # arrive on the one this consumer reads. Keeping it meant the new
            # session got no consumer at all: on 2026-11-30 a follow-up was
            # restarted on a fresh Codex thread, Codex did the whole
            # commit/push/deploy, and Zenbar recorded none of it -- only the
            # old consumer's idle heartbeats, until the stuck-session watchdog
            # was minutes from running the deploy a second time.
            existing.cancel()
        if loop is None:
            loop = asyncio.get_running_loop()
        runner = loop.create_task(self._consume_events(task_id, session_id))
        self._background_tasks.add(runner)
        self._stream_tasks[task_id] = runner
        self._stream_sessions[task_id] = session_id

        def _cleanup(completed: asyncio.Task[None]) -> None:
            self._background_tasks.discard(completed)
            current = self._stream_tasks.get(task_id)
            if current is completed:
                self._stream_tasks.pop(task_id, None)
                self._stream_sessions.pop(task_id, None)

        runner.add_done_callback(_cleanup)

    async def start_task(
        self,
        db: Session,
        task: Task,
        project: Project | None,
        selected_skill: str | None = None,
        prompt_override: str | None = None,
    ) -> Task:
        """Starts a runtime session for the task.

        `prompt_override` replaces what is sent to the runtime without touching
        `task.prompt`; it exists for the session-restart path, which must not
        re-run the original request (see resume_context).
        """
        adapter = self._adapter_for(task)
        initial_prompt = prompt_override if prompt_override is not None else task.prompt
        parent_run = get_latest_run(db, task.id)
        create_run(db, task, input_text=initial_prompt, parent_run_id=parent_run.id if parent_run else None)
        set_task_status(db, task, "starting")
        if task.execution_mode == "plan":
            append_event(db, task, RuntimeEvent(type="agent_status", message="Checking Codex runtime plan capability"))
            supported_modes = await adapter.list_collaboration_modes()
            if supported_modes is None:
                append_event(
                    db,
                    task,
                    RuntimeEvent(type="agent_status", message="Codex runtime does not expose collaborationMode/list; attempting direct plan mode start"),
                )
            elif "plan" not in supported_modes:
                append_event(
                    db,
                    task,
                    RuntimeEvent(
                        type="failed",
                        message="Plan mode is not supported by this Codex App Server",
                        payload={"modes": supported_modes},
                    ),
                )
                raise RuntimeError("Plan mode is not supported by this Codex App Server")
            else:
                append_event(db, task, RuntimeEvent(type="agent_status", message="Codex runtime supports plan mode"))
        if task.workspace_type == "directory":
            prepared = prepare_directory_workspace(task.workspace_path, task.workspace_ref)
        elif project is None:
            raise RuntimeError("Task project is missing")
        elif task.workspace_path and Path(task.workspace_path).exists():
            prepared = PreparedWorkspace(task.workspace_path, task.workspace_ref, task.workspace_type)
        else:
            prepared = await asyncio.to_thread(
                prepare_workspace,
                project.repo_path,
                project.default_branch,
                task.workspace_type,
                task.workspace_ref,
            )
        refreshed = self._require_task(db, task.id, "preparing workspace")
        resolved_model, was_defaulted = self._resolve_task_model(db, refreshed)
        resolved_reasoning_effort = self._resolve_reasoning_effort(db, refreshed)
        if was_defaulted:
            refreshed = set_task_status(db, refreshed, "starting")
        refreshed = set_task_workspace(db, refreshed, prepared.workspace_path)
        request = RuntimeStartRequest(
            task_id=refreshed.id,
            title=refreshed.title,
            prompt=initial_prompt,
            engine=refreshed.engine,
            model=resolved_model,
            profile=refreshed.profile,
            reasoning_effort=resolved_reasoning_effort,  # type: ignore[arg-type]
            repo_path=project.repo_path if project else prepared.workspace_path,
            working_directory=prepared.workspace_path,
            default_branch=project.default_branch if project else "",
            execution_mode=refreshed.execution_mode,  # type: ignore[arg-type]
            workspace_type=refreshed.workspace_type,  # type: ignore[arg-type]
            workspace_ref=refreshed.workspace_ref,
            selected_skill=selected_skill,
        )
        session = await adapter.start_task(request)
        refreshed = self._require_task(db, refreshed.id, "starting runtime session")
        refreshed = set_task_status(
            db,
            refreshed,
            "running",
            runtime_session_id=session.session_id,
            effective_model=session.effective_model or resolved_model,
        )
        if adapter.stream_in_background:
            self._start_background_consumer(task.id, session.session_id)
        else:
            await self._consume_events(task.id, session.session_id)
        return refreshed

    async def approve_task(self, db: Session, task: Task, merge_pr: bool = False) -> Task:
        if not task.runtime_session_id:
            raise RuntimeError("Task has no runtime session")
        adapter = self._adapter_for(task)
        try:
            await self._reattach_session_if_lost(db, task)
            await adapter.approve_task(task.runtime_session_id)
        except RuntimeError as exc:
            # See _is_stale_session_error's own comment for the two shapes
            # this recognizes.
            if not _is_stale_session_error(exc):
                raise
            append_event(
                db,
                task,
                RuntimeEvent(
                    type="failed",
                    message="Codex App Server session is no longer available. Retry the task to continue.",
                    payload={"reason": "stale_runtime_session"},
                ),
            )
            refreshed = self._require_task(db, task.id, "clearing stale runtime session")
            refreshed = clear_runtime_session(db, refreshed)
            raise RuntimeError("Task runtime session is no longer available. Retry the task to continue.") from exc
        if not adapter.stream_in_background:
            await self._consume_events(task.id, task.runtime_session_id)
        db.expire_all()
        refreshed = self._require_task(db, task.id, "refreshing approval state")
        if merge_pr:
            await self.merge_task_pull_request(db, refreshed)
            db.expire_all()
            refreshed = self._require_task(db, task.id, "refreshing approval state after merge")
        return refreshed

    async def merge_task_pull_request(self, db: Session, task: Task) -> None:
        """Approving a task also merges the pull request its agent opened.

        Tasks are told to open a PR and explicitly not to merge it themselves
        (see _prompt_with_workspace in runtime/base.py), so this is what
        actually gets approved work onto the default branch. Records the
        outcome as a task event either way and never raises: the approval
        itself already succeeded by this point, and a merge that can't happen
        (no PR, conflicts, plan-mode task, missing credential) must not
        retroactively fail it -- the event log is where the user sees why.
        """
        if task.execution_mode == "plan" or task.workspace_type == "directory" or not task.workspace_path:
            return
        try:
            result = await merge_pull_request_for_branch(task.workspace_path, task.workspace_ref)
        except Exception as exc:  # defensive: helper is already non-raising
            result = MergeResult(False, f"Unexpected error while merging: {exc}")
        append_event(
            db,
            task,
            RuntimeEvent(
                type="agent_status",
                message=result.message,
                payload={
                    "source": "pull_request_merge",
                    "ok": result.ok,
                    "pr_number": result.pr_number,
                    "pr_url": result.pr_url,
                },
            ),
        )

    def delete_task(self, db: Session, task: Task) -> None:
        """Cancel background streaming, deregister/clean up worktree, and remove task record."""
        stream_task = self._stream_tasks.pop(task.id, None)
        self._stream_sessions.pop(task.id, None)
        if stream_task is not None and not stream_task.done():
            stream_task.cancel()
        repo_path = task.project.repo_path if task.project else None
        cleanup_workspace(task.workspace_path, task.workspace_type, repo_path)
        db_delete_task(db, task.id)


    async def respond_task(self, db: Session, task: Task, payload: RespondTaskRequest) -> Task:
        if not task.runtime_session_id:
            raise RuntimeError("Task has no runtime session")
        if task.pending_interaction_type != "user_input" or not task.pending_request_id:
            raise RuntimeError("Task is not waiting for user input")
        adapter = self._adapter_for(task)
        try:
            await self._reattach_session_if_lost(db, task)
            await adapter.respond_task(task.runtime_session_id, task.pending_request_id, payload.answers)
        except RuntimeError as exc:
            # See _is_stale_session_error's own comment for the two shapes
            # this recognizes.
            if not _is_stale_session_error(exc):
                raise
            append_event(
                db,
                task,
                RuntimeEvent(
                    type="failed",
                    message="Codex App Server session is no longer available. Retry the task to continue.",
                    payload={"reason": "stale_runtime_session"},
                ),
            )
            refreshed = self._require_task(db, task.id, "clearing stale runtime session")
            refreshed = clear_runtime_session(db, refreshed)
            raise RuntimeError("Task runtime session is no longer available. Retry the task to continue.") from exc
        if not adapter.stream_in_background:
            await self._consume_events(task.id, task.runtime_session_id)
        db.expire_all()
        refreshed = self._require_task(db, task.id, "refreshing response state")
        return refreshed

    async def stop_task(self, db: Session, task: Task) -> Task:
        if not task.runtime_session_id:
            # A task can hold an active status with no session at all:
            # start_task moves it to "starting" before it opens one, so a
            # failure in between (a workspace that cannot be prepared, say)
            # strands it there. Refusing to stop used to make that permanent
            # -- can_retry rejects "starting", and reconcile_active_tasks only
            # looks at tasks that do have a session, so nothing could heal it
            # and the task had to be fixed in the database by hand. Recording
            # the stop the caller asked for is both honest and what makes the
            # task retryable again.
            append_event(
                db,
                task,
                RuntimeEvent(
                    type="agent_status",
                    message="Stopped a task that had no runtime session.",
                    payload={"reason": "stop_without_session"},
                ),
            )
            refreshed = self._require_task(db, task.id, "stopping a task with no session")
            return set_task_status(db, refreshed, "stopped")
        adapter = self._adapter_for(task)
        try:
            await self._reattach_session_if_lost(db, task)
            # turn/interrupt usually answers promptly even on a wedged turn,
            # but not always: a turn blocked on a server request nobody
            # answered left this call hanging with no timeout, so the one
            # action meant to free the task hung too. Stopping is the user's
            # last resort -- record it even when the runtime will not say so.
            await asyncio.wait_for(adapter.stop_task(task.runtime_session_id), timeout=15.0)
        except Exception as exc:
            # append_event on the caller's own session, not
            # _handle_runtime_event: that opens a second SessionLocal, which
            # blocks on the write lock this session already holds.
            append_event(
                db,
                task,
                RuntimeEvent(
                    type="agent_status",
                    message="Runtime did not acknowledge the stop; marking the task stopped anyway.",
                    payload={"reason": "stop_not_acknowledged", "error": str(exc)[:500]},
                ),
            )
            refreshed = self._require_task(db, task.id, "stopping an unresponsive task")
            return set_task_status(db, refreshed, "stopped")
        if not adapter.stream_in_background:
            await self._consume_events(task.id, task.runtime_session_id)
        db.expire_all()
        refreshed = self._require_task(db, task.id, "stopping task")
        return refreshed

    async def retry_task(
        self,
        db: Session,
        task: Task,
        model_override: str | None = None,
        profile_override: str | None = None,
    ) -> Task:
        model_changed = bool(model_override and model_override != task.model)
        profile_changed = profile_override is not None and profile_override != (task.profile or "")
        if model_changed or profile_changed:
            if model_changed:
                task.model = model_override
            if profile_changed:
                task.profile = profile_override or None
            db.add(task)
            db.commit()
            append_event(
                db,
                task,
                RuntimeEvent(
                    type="agent_status",
                    message="Retry requested with " + " and ".join(
                        filter(
                            None,
                            [
                                f"model override: {model_override}" if model_changed else None,
                                f"profile override: {task.profile or 'none'}" if profile_changed else None,
                            ],
                        )
                    ),
                    payload={
                        "type": "retry_override",
                        "model": model_override if model_changed else None,
                        "profile": task.profile if profile_changed else None,
                    },
                ),
            )
            refreshed = self._require_task(db, task.id, "applying retry overrides")
            if refreshed.runtime_session_id:
                refreshed = clear_runtime_session(db, refreshed, status=refreshed.status)
            return await self._restart_with_fresh_session(db, refreshed)
        if not task.runtime_session_id:
            return await self._restart_with_fresh_session(db, task)
        parent_run = get_latest_run(db, task.id)
        create_run(db, task, input_text="Run again", parent_run_id=parent_run.id if parent_run else None)
        adapter = self._adapter_for(task)
        await self._reattach_session_if_lost(db, task)
        try:
            session = await adapter.retry_task(task.runtime_session_id)
        except RuntimeError as exc:
            # See _is_stale_session_error's own comment for the two shapes
            # this recognizes.
            if not _is_stale_session_error(exc):
                raise
            refreshed = self._require_task(db, task.id, "recovering from stale retry session")
            refreshed = clear_runtime_session(db, refreshed)
            return await self._restart_with_fresh_session(db, refreshed)
        db.expire_all()
        refreshed = self._require_task(db, task.id, "retrying task")
        refreshed = set_task_status(
            db,
            refreshed,
            "starting",
            runtime_session_id=session.session_id,
            effective_model=session.effective_model or refreshed.model,
        )
        if adapter.stream_in_background:
            self._start_background_consumer(task.id, session.session_id)
        else:
            await self._consume_events(task.id, session.session_id)
        return refreshed

    def is_launching_followup(self, task_id: str) -> bool:
        return task_id in self._launching_followups

    @contextmanager
    def _launch_followup(self, task_id: str) -> Iterator[None]:
        # The adapter can await session reattachment before it sets the task
        # running. A scheduled launch and a human follow-up can land in that gap.
        if self.is_launching_followup(task_id):
            raise RuntimeError("A follow-up is already starting")
        self._launching_followups.add(task_id)
        try:
            yield
        finally:
            self._launching_followups.remove(task_id)

    async def launch_followup_task(
        self, db: Session, task: Task, content: str, model: str | None = None
    ) -> Task:
        with self._launch_followup(task.id):
            return await self.followup_task(db, task, content, model=model)

    async def followup_task(
        self, db: Session, task: Task, content: str, selected_skill: str | None = None, model: str | None = None
    ) -> Task:
        if task.status in {"starting", "running", "waiting_user_input", "waiting_result_approval"}:
            raise RuntimeError(f"Task cannot accept follow-up from status '{task.status}'")
        if not task.runtime_session_id:
            raise RuntimeError("Task has no runtime session")
        create_turn(db, task, role="user", content=content)
        append_event(
            db,
            task,
            RuntimeEvent(
                type="agent_status",
                message=content,
                payload={"role": "user", "content": content},
            ),
        )
        parent_run = get_latest_run(db, task.id)
        create_run(db, task, input_text=content, parent_run_id=parent_run.id if parent_run else None)
        adapter = self._adapter_for(task)
        # model: switch for this and subsequent turns, same session/
        # workspace/history -- None means "keep whatever this task is
        # already using". effective_model below picks up the change
        # automatically since it already always trusts what the adapter
        # reports back.
        await self._reattach_session_if_lost(db, task)
        session = await adapter.followup_task(task.runtime_session_id, content, selected_skill=selected_skill, model=model)
        refreshed = self._require_task(db, task.id, "starting follow-up turn")
        refreshed = set_task_status(
            db,
            refreshed,
            "running",
            runtime_session_id=session.session_id,
            effective_model=session.effective_model or refreshed.model,
        )
        # Unlike start_task/retry_task (which this mirrors), this call was
        # missing the stream_in_background branch entirely -- a follow-up
        # message on a completed/failed/stopped task always mints a brand
        # new session_id, so without spawning a fresh background consumer
        # here, the new turn ran completely unmonitored for a background-
        # streaming adapter (Codex App Server, Claude, Grok, Antigravity):
        # no heartbeats, no completion/failure detection, nothing -- until
        # some unrelated request happened to poll the task and trigger
        # reconcile_and_ensure_task_runtime_stream. Caught live 2026-08-30:
        # two follow-up turns sat "running" with zero events for ~45
        # minutes because nothing was subscribed to their new session.
        if adapter.stream_in_background:
            self._start_background_consumer(task.id, session.session_id)
        else:
            await self._consume_events(task.id, session.session_id)
        return refreshed

    async def followup_or_restart_task(
        self,
        db: Session,
        task: Task,
        project: Project | None,
        content: str,
        selected_skill: str | None = None,
        model: str | None = None,
        engine: str | None = None,
        profile: str | None = None,
    ) -> Task:
        with self._launch_followup(task.id):
            return await self._followup_or_restart_task(
                db, task, project, content, selected_skill, model, engine=engine, profile=profile
            )

    async def _followup_or_restart_task(
        self,
        db: Session,
        task: Task,
        project: Project | None,
        content: str,
        selected_skill: str | None = None,
        model: str | None = None,
        *,
        engine: str | None = None,
        profile: str | None = None,
    ) -> Task:
        """Follows up on a completed/stopped/failed task, restarting the session if expired.

        If the underlying runtime session is stale (e.g. after an API restart or
        App Server eviction), clears the dead session and starts a fresh one in
        the existing workspace.

        The restart does *not* re-run the task's original prompt. It used to,
        and that was actively dangerous: a task whose original prompt was
        "스테이지에 배포해줘" silently began deploying again when the user asked
        about something else entirely, because ``start_task`` re-sent that
        prompt and dropped the message the user had actually typed. The agent,
        handed it with no history, said it had "mistaken the task metadata's
        deployment wording for a real user request".

        Instead the replacement session starts from a prompt built by
        ``resume_context``: the new message as the only instruction, with the
        original request and the last few turns included as labelled history.
        """
        if engine and engine != (task.engine or self.default_engine):
            return await self.switch_engine(db, task, project, content, engine, model=model, profile=profile,
                                            selected_skill=selected_skill)
        try:
            return await self.followup_task(
                db, task, content, selected_skill=selected_skill, model=model
            )
        except Exception as exc:
            if not is_stale_session_error(exc):
                raise
            # Session expired — restart the engine in the same task workspace
            db.expire_all()
            refreshed = self._require_task(db, task.id, "restarting expired session for follow-up")
            recent = [
                ResumeMessage(role=message.role, content=message_runtime_content(message))
                for message in list_recent_conversation_messages(
                    db, refreshed.id, RECENT_MESSAGE_LIMIT
                )
            ]
            append_event(
                db,
                refreshed,
                RuntimeEvent(
                    type="session_restarted",
                    message=(
                        "이전 세션이 만료되어 새 세션으로 다시 시작합니다. "
                        f"직전 대화 {len(recent)}건과 최초 요청을 요약해 이어갑니다."
                    ),
                    payload={
                        "previous_session_id": task.runtime_session_id,
                        "recent_messages": len(recent),
                    },
                ),
            )
            return await self.start_task(
                db,
                refreshed,
                project,
                selected_skill=selected_skill,
                prompt_override=build_resume_prompt(
                    original_prompt=refreshed.prompt,
                    recent_messages=recent,
                    new_message=content,
                ),
            )

    async def switch_engine(
        self,
        db: Session,
        task: Task,
        project: Project | None,
        content: str,
        engine: str,
        *,
        model: str | None = None,
        profile: str | None = None,
        selected_skill: str | None = None,
    ) -> Task:
        """Continues a conversation on another engine (Codex <-> Claude, ...).

        Engines share nothing at runtime: a Codex thread cannot be resumed by
        Claude. What carries over is everything Zenbar owns -- the worktree
        (branch and uncommitted changes stay as they are) and the conversation
        transcript, handed to the new engine as history the same way a dead
        session is replaced (resume_context), only with much more of it.
        The new message is the only instruction; the original request is
        background, for the same reason as on a restart.
        """
        if task.status in self.ACTIVE_TASK_STATUSES:
            raise RuntimeError(f"Task cannot switch engine from status '{task.status}'")
        if engine not in self.adapters:
            raise RuntimeError(f"Unknown engine '{engine}'")
        previous_engine = task.engine or self.default_engine
        task.engine = engine
        task.model = model or "default"
        # Profiles are Codex configuration (~/.codex/*.config.toml); one
        # chosen for a Codex session means nothing to another engine.
        task.profile = profile if engine == "codex" else None
        db.add(task)
        db.commit()
        refreshed = self._require_task(db, task.id, "switching engine")
        if refreshed.runtime_session_id:
            refreshed = clear_runtime_session(db, refreshed, status=refreshed.status)
        recent = fit_to_budget(
            [ResumeMessage(role=m.role, content=message_runtime_content(m))
             for m in list_recent_conversation_messages(db, refreshed.id, ENGINE_SWITCH_MESSAGE_LIMIT)],
            ENGINE_SWITCH_CHAR_BUDGET,
        )
        from_label = ENGINE_LABELS.get(previous_engine, previous_engine)
        to_label = ENGINE_LABELS.get(engine, engine)
        append_event(
            db,
            refreshed,
            RuntimeEvent(
                type="session_restarted",
                message=(
                    f"엔진을 {from_label}에서 {to_label}(으)로 전환합니다. "
                    f"같은 작업 폴더에서, 직전 대화 {len(recent)}건과 최초 요청을 넘겨 이어갑니다."
                ),
                payload={"reason": "engine_switched", "from_engine": previous_engine, "to_engine": engine,
                         "recent_messages": len(recent)},
            ),
        )
        return await self.start_task(
            db,
            refreshed,
            project,
            selected_skill=selected_skill,
            prompt_override=build_resume_prompt(
                original_prompt=refreshed.prompt,
                recent_messages=recent,
                new_message=content,
                notice=engine_switch_notice(from_label, to_label),
            ),
        )

    async def refresh_diff(self, db: Session, task: Task) -> Task:
        if task.workspace_type == "directory":
            return task
        runtime_diff: TaskDiff | None = None
        if task.runtime_session_id:
            try:
                await self._reattach_session_if_lost(db, task)
                runtime_diff = await self._adapter_for(task).get_diff(task.runtime_session_id)
            except RuntimeSessionReattachError:
                # The workspace diff is still available when the runtime is down.
                pass
            except RuntimeError as exc:
                # See _is_stale_session_error's own comment for the two
                # shapes this recognizes.
                if not _is_stale_session_error(exc):
                    raise

        fallback_diff = await asyncio.to_thread(workspace_git.compute_workspace_diff, task)
        # Workspace git diff is ground truth (staged/unstaged only — empty after commit).
        # If workspace is clean, clear any stale diff in the DB.
        chosen = fallback_diff if fallback_diff is not None else TaskDiff()

        updated = replace_diff(db, task, chosen)
        db.expire_all()
        if updated is None:
            raise RuntimeError(f"Task '{task.id}' disappeared while persisting diff")
        return updated

    async def reconcile_task_runtime_session(self, db: Session, task: Task) -> Task:
        if task.status not in self.ACTIVE_TASK_STATUSES:
            return task
        session_id = task.runtime_session_id
        if not session_id:
            return task
        adapter = self._adapter_for(task)
        reattached = False
        if not adapter.knows_session(session_id):
            try:
                reattached = await self._reattach_session_if_lost(db, task)
            except RuntimeSessionReattachError:
                # An unavailable App Server must not fail every active task
                # or block API startup. The next task read can try again.
                logger.warning("Could not check runtime session for task %s", task.id, exc_info=True)
                return task
            db.expire_all()
            task = self._require_task(db, task.id, "reattaching runtime session")
            if task.runtime_session_id != session_id or task.status not in self.ACTIVE_TASK_STATUSES:
                return task
        if reattached and not adapter.has_running_turn(session_id):
            # Keep the thread id so the next message or retry has the full
            # conversation even when the previous turn can no longer be watched.
            append_event(
                db,
                task,
                RuntimeEvent(
                    type="failed",
                    message="No running turn could be recovered after the API restart. Retry or send a message to continue the same session.",
                    payload={"reason": "turn_interrupted_by_restart"},
                ),
            )
            db.expire_all()
            return self._require_task(db, task.id, "marking an interrupted turn")
        try:
            await adapter.get_diff(session_id)
            return task
        except RuntimeError as exc:
            # Some adapters cannot recover their in-process session, and a
            # Codex thread can lose its transcript. Fail that task during
            # reconciliation so it can be retried and the API can start.
            if not _is_stale_session_error(exc):
                raise
        refreshed = self._require_task(db, task.id, "reconciling stale runtime session")
        refreshed = clear_runtime_session(db, refreshed)
        append_event(
            db,
            refreshed,
            RuntimeEvent(
                type="failed",
                message="Runtime session is no longer available. Retry the task to continue.",
                payload={"reason": "stale_runtime_session", "cleanup": "reconcile"},
            ),
        )
        db.expire_all()
        return self._require_task(db, task.id, "refreshing reconciled task")

    async def reconcile_active_tasks(self) -> int:
        with SessionLocal() as db:
            task_ids = list(
                db.scalars(
                    select(Task.id).where(
                        Task.status.in_(self.ACTIVE_TASK_STATUSES),
                        Task.runtime_session_id.is_not(None),
                    )
                )
            )
            reconciled = 0
            for task_id in task_ids:
                task = get_task(db, task_id)
                if task is None:
                    continue
                status_before = task.status
                task = await self.reconcile_task_runtime_session(db, task)
                if status_before != task.status and task.status == "failed":
                    reconciled += 1
                elif task.status in self.ACTIVE_TASK_STATUSES:
                    self.ensure_runtime_stream(task.id, task.runtime_session_id)

            # Tasks in an active status with NO runtime session at all can't
            # be running: an active status is only ever set alongside opening
            # a session, so this means the process died between the two (e.g.
            # a start/retry that raised, or the server being killed mid-start).
            # The query above deliberately requires a session, and
            # reconcile_task_runtime_session early-returns without one, so
            # nothing else can ever heal these -- they'd stay "in progress"
            # forever and refuse follow-ups/retries. Safe to do here because
            # reconcile_active_tasks only runs at startup, when no task in
            # this process can legitimately be mid-start.
            orphan_ids = list(
                db.scalars(
                    select(Task.id).where(
                        Task.status.in_(self.ACTIVE_TASK_STATUSES),
                        Task.runtime_session_id.is_(None),
                    )
                )
            )
            for task_id in orphan_ids:
                task = get_task(db, task_id)
                if task is None:
                    continue
                append_event(
                    db,
                    task,
                    RuntimeEvent(
                        type="failed",
                        message="Task was left without a runtime session (interrupted while starting). Retry to continue.",
                        payload={"reason": "orphaned_active_task_no_session"},
                    ),
                )
                reconciled += 1
            return reconciled

    async def commit_workspace(self, db: Session, task: Task, payload: TaskCommitRequest) -> TaskGitActionResponse:
        if task.workspace_type == "directory":
            raise RuntimeError("General conversations do not have a task Git workspace")
        if not task.workspace_path:
            raise RuntimeError("Task workspace is not ready")
        result = await asyncio.to_thread(workspace_git.commit_workspace, task.workspace_path, payload.message, payload.actor)
        append_event(
            db,
            task,
            RuntimeEvent(
                type="agent_status",
                message=f"Workspace committed on {result.branch}",
                payload={"type": "workspace_committed", "branch": result.branch, "message": payload.message},
            ),
        )
        return result

    async def push_workspace(self, db: Session, task: Task, payload: TaskPushRequest) -> TaskGitActionResponse:
        if task.workspace_type == "directory":
            raise RuntimeError("General conversations do not have a task Git workspace")
        if not task.workspace_path:
            raise RuntimeError("Task workspace is not ready")
        result = await asyncio.to_thread(
            workspace_git.push_workspace,
            task.workspace_path,
            payload.remote,
            payload.set_upstream,
        )
        append_event(
            db,
            task,
            RuntimeEvent(
                type="agent_status",
                message=f"Workspace branch pushed: {result.remote}/{result.branch}",
                payload={"type": "workspace_pushed", "branch": result.branch, "remote": result.remote},
            ),
        )
        return result

    async def _restart_with_fresh_session(self, db: Session, task: Task) -> Task:
        """Replaces a dead session, resuming from what the user last asked.

        A restart has no new message of its own, so this used to fall through
        to start_task's default and re-send `task.prompt` -- the request that
        *started* the task, which by then can be many turns old. Live on
        2026-09-28: a task begun with "GPT-6-sol을 실험에 추가해줘" was restarted
        while the user was asking why a chart was missing, and the agent spent
        the new session answering the original request again. That is the
        exact failure resume_context was written for; only the follow-up path
        had been wired to it.
        """
        project = task.project
        if project is None and task.workspace_type != "directory":
            raise RuntimeError("Task project is missing")
        recent = [
            ResumeMessage(role=message.role, content=message_runtime_content(message))
            for message in list_recent_conversation_messages(db, task.id, RECENT_MESSAGE_LIMIT)
        ]
        latest_request = latest_user_message_for_task(db, task.id)
        prompt_override = (
            build_resume_prompt(
                original_prompt=task.prompt,
                recent_messages=recent,
                new_message=latest_request,
            )
            if latest_request
            else None
        )
        append_event(
            db,
            task,
            RuntimeEvent(
                # session_restarted, not agent_status: the frontend filters
                # agent_status out of the timeline, so the old breadcrumb was
                # invisible to the person whose task had just been restarted.
                type="session_restarted",
                message=(
                    "새 Codex 세션으로 다시 시작했습니다. "
                    + (
                        f"직전 대화 {len(recent)}건을 이어받아 마지막 요청부터 진행합니다."
                        if prompt_override is not None
                        else "이어받을 대화 기록이 없어 최초 요청부터 다시 진행합니다."
                    )
                ),
                payload={
                    "reason": "fresh_retry_session",
                    "previous_session_id": task.runtime_session_id,
                    "recent_messages": len(recent),
                    "resumed_from_latest_request": prompt_override is not None,
                },
            ),
        )
        refreshed = self._require_task(db, task.id, "starting fresh retry session")
        return await self.start_task(db, refreshed, project, prompt_override=prompt_override)

    def _resolve_task_model(self, db: Session, task: Task) -> tuple[str, bool]:
        if task.model:
            # effective_model wins when set -- a mid-session model switch
            # updates only that field (not task.model, the originally
            # *requested* one), so a session-expired restart that goes
            # through this same start_task path must prefer it too, or it
            # would silently revert to whatever model the task started
            # with. Legacy tasks with no task.model at all still fall
            # through to the backfill below unchanged.
            return task.effective_model or task.model, False
        default_model = os.getenv("ZENBAR_LEGACY_DEFAULT_MODEL", "default").strip() or "default"
        task.model = default_model
        db.add(task)
        db.commit()
        append_event(
            db,
            task,
            RuntimeEvent(
                type="agent_status",
                message="Model defaulted for legacy task retry",
                payload={"type": "model_defaulted", "reason": "legacy_task", "model": default_model},
            ),
        )
        refreshed = self._require_task(db, task.id, "defaulting legacy model")
        return default_model, True

    def _resolve_reasoning_effort(self, db: Session, task: Task) -> str:
        if task.reasoning_effort in {"low", "medium", "high"}:
            return task.reasoning_effort
        task.reasoning_effort = "medium"
        db.add(task)
        db.commit()
        return "medium"

    async def _consume_events(self, task_id: str, session_id: str) -> None:
        adapter = self._adapter_for_task_id(task_id)
        if not adapter.stream_in_background:
            async for event in adapter.subscribe_events(session_id):
                await self._handle_runtime_event(task_id, event)
            return

        async def _task_still_active() -> bool:
            with SessionLocal() as db:
                current = get_task(db, task_id)
            return current is not None and current.status in self.ACTIVE_TASK_STATUSES

        # Whatever opens a task after an API restart starts this consumer, so
        # this is usually the first thing to touch a forgotten session.
        with SessionLocal() as db:
            current = get_task(db, task_id)
            if current is not None and current.runtime_session_id == session_id:
                await self._reattach_session_if_lost(db, current)

        attempts = 0
        # See the comment on self._stuck_session_idle_seconds: codex-rs
        # itself never reaps a backgrounded process nobody polls again, so a
        # session can report itself "alive" forever while producing nothing
        # but idle_heartbeat events. A task that's genuinely working -- even
        # on a slow shell command -- keeps producing other event types
        # (command_executed/outputDelta chunks, plan updates, ...) in
        # between heartbeats, which is what makes "only heartbeats for this
        # long" a reliable stuck signal rather than a false positive on a
        # slow-but-live command. Tracked across reconnects (not reset inside
        # the try block below), since a reconnect alone doesn't mean the
        # underlying session became any less stuck.
        last_real_event_at = time.monotonic()
        while True:
            try:
                async for event in adapter.subscribe_events(session_id):
                    is_idle_heartbeat = (
                        event.type == "agent_status" and (event.payload or {}).get("reason") == "idle_heartbeat"
                    )
                    if is_idle_heartbeat:
                        idle_for = time.monotonic() - last_real_event_at
                        if idle_for >= self._stuck_session_idle_seconds:
                            if await self._auto_recover_stuck_session(task_id, idle_for):
                                return
                            # Recovery didn't apply (task no longer active,
                            # or lost its session in the meantime) -- avoid
                            # re-checking on every single heartbeat until it
                            # does.
                            last_real_event_at = time.monotonic()
                    else:
                        last_real_event_at = time.monotonic()
                    await self._handle_runtime_event(task_id, event)
                # A "failed"/"completed"/"stopped" event delivered as a
                # normal item on this same stream (e.g. the notLoaded
                # handler in runtime/app_server.py) already moved
                # task.status to a terminal one via _handle_runtime_event
                # above -- reconnecting after that produced "still running"
                # heartbeats on a task already reported failed, for as long
                # as nobody happened to check (hours, reproduced live).
                # Checked *after* the attempt (not before, unlike the
                # exception branch's stale-session check below) so a loop
                # entered against an already-terminal task -- e.g. cleaning
                # up a leftover session_id after completion -- still gets
                # its one subscribe attempt instead of exiting before ever
                # trying.
                if not await _task_still_active():
                    return
                # Re-subscribe if runtime stream ended unexpectedly while
                # the task is still genuinely active.
                attempts += 1
                await self._handle_runtime_event(
                    task_id,
                    RuntimeEvent(
                        type="agent_status",
                        message="Runtime event stream closed; attempting to reconnect.",
                        payload={"attempts": attempts, "reason": "stream_closed"},
                    ),
                )
            except Exception as exc:
                attempts += 1
                detail = str(exc)
                # See _is_stale_session_error's own comment for the two
                # shapes this recognizes -- missing the second one
                # ("thread not found: ...") here specifically meant a task
                # already reported failed elsewhere kept this loop alive,
                # reconnecting forever and producing "still running"
                # heartbeat events indefinitely instead of actually ending.
                if _is_stale_session_error(exc):
                    await self._handle_stale_runtime_session(task_id, attempts)
                    return
                if not await _task_still_active():
                    return
                await self._handle_runtime_event(
                    task_id,
                    RuntimeEvent(
                        type="agent_status",
                        message="Runtime stream interrupted; reconnecting in background.",
                        payload={"attempts": attempts, "error": detail[:500]},
                    ),
                )
            await asyncio.sleep(min(0.5 * attempts, 5.0))

    async def _auto_recover_stuck_session(self, task_id: str, idle_seconds: float) -> bool:
        """Self-heals a task whose session has gone quiet for too long with
        zero real output -- see self._stuck_session_idle_seconds' comment for
        why this lives here rather than as a fix in codex-rs. Stops the
        wedged session and retries with a fresh one, the same recovery this
        mirrors from being done by hand (2026-08-30: two tasks sat "running"
        for 30-90 minutes on a hung backgrounded process before anyone
        noticed). Returns True if a fresh consumer now owns task_id's stream
        (the caller must stop consuming the old one either way), False if
        recovery didn't apply (task already left the active states, or lost
        its session) -- the caller keeps consuming the current stream then.
        """
        with SessionLocal() as db:
            task = get_task(db, task_id)
            if task is None or task.status not in self.ACTIVE_TASK_STATUSES or not task.runtime_session_id:
                return False
            if task.status in {"waiting_user_input", "waiting_result_approval"}:
                # Waiting on a person is not being stuck. Restarting the turn
                # here only throws the question away and asks it again -- the
                # session that prompted this guard had been restarted 90 times
                # over 8 hours against the same unanswered approval. Keyed on
                # the status rather than pending_request_id, which a task can
                # still carry from an already-answered earlier turn.
                return False
            # A scheduled follow-up can affect an external system. Stopping
            # is safe to attempt, but starting the same request again can
            # duplicate an action that had already reached that system.
            retry = not has_running_scheduled_action(db, task_id)
            append_event(
                db,
                task,
                RuntimeEvent(
                    type="agent_status",
                    message=(
                        f"No real output for over {int(idle_seconds // 60)} minute(s) -- "
                        "assuming the runtime session is stuck (likely a backgrounded process "
                        "the App Server spawned that nobody is polling anymore). "
                        + ("Stopping and retrying automatically." if retry else "Stopping the scheduled turn.")
                    ),
                    payload={"reason": "auto_recovered_stuck_session", "idle_seconds": int(idle_seconds)},
                ),
            )
        # This coroutine is itself the background consumer currently
        # registered under _stream_tasks[task_id]. retry_task (below) will
        # try to register a fresh one under that same key via
        # ensure_runtime_stream/_start_background_consumer, whose "already
        # have one" guard would otherwise see this not-yet-returned task and
        # skip spawning the new one -- so it has to be cleared first.
        self._stream_tasks.pop(task_id, None)
        self._stream_sessions.pop(task_id, None)

        async def _recover() -> None:
            with SessionLocal() as db:
                task = get_task(db, task_id)
                if task is None:
                    return
                try:
                    await self.stop_task(db, task)
                except Exception:
                    # Matches a known gap: the App Server's interrupt RPC can
                    # itself fail ("no active turn to interrupt") when the
                    # turn is this wedged. Proceed regardless, same as the
                    # manual recovery this mirrors.
                    pass
                task = get_task(db, task_id)
                if task is None:
                    return
                if not retry:
                    if task.status in self.ACTIVE_TASK_STATUSES:
                        append_event(
                            db, task, RuntimeEvent(
                                type="failed",
                                message="Scheduled turn stalled. Verify external effects before running it again.",
                                payload={"reason": "scheduled_turn_stalled"},
                            ),
                        )
                    return
                # stop_task doesn't clear runtime_session_id itself (that
                # normally only happens once the App Server pushes its own
                # stopped/failed notification through the event stream) --
                # but that stream is exactly what we just stopped consuming,
                # and the stuck thread may never actually deliver one. Force
                # it explicitly so retry_task below takes the guaranteed-
                # clean _restart_with_fresh_session path (a brand new
                # thread/turn) instead of reusing the same possibly-still-
                # wedged thread_id via adapter.retry_task's plain turn/start.
                if task.runtime_session_id:
                    task = clear_runtime_session(db, task)
                await self.retry_task(db, task)

        try:
            # This is an unsupervised background action -- nobody's around to
            # notice if the very RPCs meant to recover a wedged session hang
            # too. Live evidence from the incident this mirrors says
            # turn/interrupt responds promptly even when the turn itself is
            # stuck, but that's not a guarantee, so bound it rather than risk
            # trading "stuck producing heartbeats" for "stuck silently with
            # no heartbeats at all".
            await asyncio.wait_for(_recover(), timeout=60.0)
            return True
        except Exception:
            logger.exception("Auto-recovery from stuck runtime session failed for task %s", task_id)
            return False

    async def _handle_stale_runtime_session(self, task_id: str, attempts: int) -> None:
        with SessionLocal() as db:
            task = get_task(db, task_id)
            if task is None:
                return
            terminal = task.status in {"completed", "stopped"}
            if terminal:
                # Nothing is running, so there is nothing to fail. The session
                # id is kept: clearing it here, as this used to, meant the next
                # message could not even report which session it replaced, and
                # an adapter able to reattach never got the chance.
                return
            if task.runtime_session_id:
                task = clear_runtime_session(db, task, status="failed")
            event = RuntimeEvent(
                type="failed",
                message="Runtime session is no longer available. Retry the task to continue.",
                payload={"attempts": attempts, "reason": "stale_runtime_session"},
            )
            append_event(db, task, event)
            task = get_task(db, task_id)
            if task is None:
                return
            records = list_events(db, task_id)
            latest_event = serialize_event(records[-1])
            payload = {
                "event": latest_event.model_dump(mode="json"),
                "task": serialize_task_detail(task).model_dump(mode="json"),
                "diff": serialize_diff(task).model_dump(mode="json"),
            }
        await broker.publish(task_id, payload)

    async def _handle_runtime_event(self, task_id: str, event: RuntimeEvent) -> None:
        with SessionLocal() as db:
            task = get_task(db, task_id)
            if task is None:
                return
            if (
                (event.payload or {}).get("reason") == "thread_status_notLoaded"
                and task.status not in self.ACTIVE_TASK_STATUSES
            ):
                # App Server can unload a thread after the turn has finished.
                return
            append_event(db, task, event)
            task = get_task(db, task_id)
            if task is None:
                return
            if task.runtime_session_id and event.type in {"diff_generated", "completed"}:
                task = await self.refresh_diff(db, task)
            task = await self._advance_pipeline_if_needed(db, task)
            records = list_events(db, task_id)
            latest_event = serialize_event(records[-1])
            payload = {
                "event": latest_event.model_dump(mode="json"),
                "task": serialize_task_detail(task).model_dump(mode="json"),
                "diff": serialize_diff(task).model_dump(mode="json"),
            }
        await broker.publish(task_id, payload)

    async def _advance_pipeline_if_needed(self, db: Session, task: Task) -> Task:
        return await advance_pipeline_if_needed(self, db, task)


async def stream_task_events(task_id: str) -> AsyncIterator[str]:
    async for payload in broker.subscribe(task_id):
        yield payload
