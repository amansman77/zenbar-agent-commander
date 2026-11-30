"""RuntimeAdapter for the Claude Code CLI.

Runs `claude` in the task workspace with streaming JSON output, translating its
stream into RuntimeEvents and its workspace changes into a TaskDiff.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from .cli_adapter_git import compute_workspace_diff, summarize_stderr_for_failure
from .runtime import RuntimeAdapter, is_default_model_alias
from .schemas import (
    RuntimeEvent,
    RuntimeSession,
    RuntimeSkill,
    RuntimeStartRequest,
    RuntimeUsageInfo,
    RuntimeUsageWindow,
    TaskDiff,
)


_AUTH_SETTINGS = {
    "api": ("ZENBAR_CLAUDE_API_KEY_FILE", "ANTHROPIC_API_KEY", "API key"),
    "oauth": ("ZENBAR_CLAUDE_OAUTH_TOKEN_FILE", "CLAUDE_CODE_OAUTH_TOKEN", "OAuth token"),
}
_AUTH_OVERRIDES = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)


def _claude_bin() -> str:
    configured = os.getenv("CLAUDE_BIN")
    if configured:
        return configured
    local = Path.home() / ".local" / "bin" / "claude"
    return str(local) if local.exists() else "claude"


# `claude` has no `models list`-equivalent subcommand (unlike `grok models` /
# `agy models`), so this is a small hand-maintained catalog of the aliases
# --help itself documents ("an alias for the latest model (e.g. 'fable',
# 'opus', or 'sonnet')") plus haiku. Verified each resolves to a real model
# via a real invocation, not guessed.
KNOWN_MODELS = ["sonnet", "opus", "fable", "haiku"]


# `claude -p "/usage"` answers with plain prose, not structured data, e.g.:
#   Current session: 37% used · resets Aug 21 at 11:59am (Asia/Seoul)
#   Current week (all models): 51% used · resets Aug 23 at 11:59am (Asia/Seoul)
# Confirmed live this costs nothing (total_cost_usd: 0, num_turns: 0) -- it's
# a local/synthetic status answer, not a real model turn.
_USAGE_SESSION_RE = re.compile(r"Current session:\s*(\d+)%\s*used(?:\s*\S\s*resets\s*(.+))?")
_USAGE_WEEK_RE = re.compile(r"Current week[^:\n]*:\s*(\d+)%\s*used(?:\s*\S\s*resets\s*(.+))?")


def _parse_usage_output(text: str) -> RuntimeUsageInfo | None:
    session_match = _USAGE_SESSION_RE.search(text)
    week_match = _USAGE_WEEK_RE.search(text)
    if session_match is None and week_match is None:
        return None

    def _window(match: re.Match[str] | None) -> RuntimeUsageWindow | None:
        if match is None:
            return None
        resets_label = (match.group(2) or "").strip() or None
        return RuntimeUsageWindow(percent_used=int(match.group(1)), resets_label=resets_label)

    return RuntimeUsageInfo(session=_window(session_match), week=_window(week_match))


@dataclass
class _ClaudeSession:
    working_directory: str
    default_branch: str
    model: str | None
    execution_mode: str
    # Set from `--session-id` on the first turn (a UUID we mint ourselves,
    # matching GrokCliAdapter's approach) and kept in sync from each turn's
    # own `system/init` and `result` events afterwards.
    claude_session_id: str | None = None
    queue: asyncio.Queue[RuntimeEvent] = field(default_factory=asyncio.Queue)
    latest_diff: TaskDiff = field(default_factory=TaskDiff)
    current_process: asyncio.subprocess.Process | None = None


class ClaudeCliAdapter(RuntimeAdapter):
    """Runs Anthropic's own `claude` CLI headlessly as an alternative to the
    Codex App Server.

    Same per-turn subprocess shape as Grok/Antigravity, for the same reason:
    `claude --print` has no persistent server to connect to in headless
    mode, so each turn is one subprocess invocation run to completion.
    Two things set it apart from the other CLI adapters, both confirmed by
    running the real CLI, not by reading docs alone:

    - Its stream-json output already reports a clean, de-duplicated final
      answer per turn as a dedicated terminal `result` event (`result` /
      `is_error`), so there's no need to reassemble one from raw
      text-delta events the way Grok's adapter does -- and no need for
      `--include-partial-messages` at all, which only adds low-level
      `stream_event` chunk noise this adapter never reads.
    - It has a real native plan mode (`--permission-mode plan`) that
      genuinely refuses to write files (confirmed live: asked it to edit a
      file, it produced a plan document and left the file untouched)
      rather than being just a UI toggle with no behavioral effect
      underneath, which is what plan mode is for Grok/Antigravity.
    """

    stream_in_background = True

    def __init__(self, *, auth: Literal["api", "oauth"] | None = None) -> None:
        self._auth = auth
        self._sessions: dict[str, _ClaudeSession] = {}

    def _config_dir(self) -> Path:
        if self._auth is not None:
            # Claude can give a stored gateway login precedence over supplied credentials.
            zenbar_home = os.getenv("ZENBAR_HOME") or "~/.zenbar"
            return Path(zenbar_home).expanduser() / f"claude-{self._auth}"
        return Path(os.getenv("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()

    def _subprocess_env(self) -> dict[str, str]:
        env = {**os.environ, "NO_COLOR": "1", "TERM": "dumb"}
        files = {file_env: env.pop(file_env, "") for file_env, _, _ in _AUTH_SETTINGS.values()}
        if self._auth is not None:
            file_env, credential_env, label = _AUTH_SETTINGS[self._auth]
            credential_file = files[file_env]
            if not credential_file:
                raise RuntimeError(f"Set {file_env} on the Zenbar API host")
            try:
                credential = Path(credential_file).expanduser().read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                raise RuntimeError(f"Cannot read the Claude {label} file configured by {file_env}") from None
            if not credential:
                raise RuntimeError(f"The Claude {label} file is empty")
            for name in _AUTH_OVERRIDES:
                env.pop(name, None)
            env[credential_env] = credential
            env.update(
                CLAUDE_CONFIG_DIR=str(self._config_dir()),
                CLAUDE_CODE_SUBPROCESS_ENV_SCRUB="1",
            )
        return env

    async def list_collaboration_modes(self) -> list[str] | None:
        return ["plan"]

    async def list_models(self) -> list[str] | None:
        return list(KNOWN_MODELS)

    async def list_skills(self) -> list[RuntimeSkill] | None:
        return None

    async def get_usage(self) -> RuntimeUsageInfo | None:
        if self._auth == "api":
            return None  # The session and weekly windows are subscription limits.
        # Standalone status check, deliberately outside any task session --
        # no --session-id/--resume, since it's account-level, not
        # conversation-level. No --cwd override needed either: /usage
        # doesn't care what repo it's asked from.
        args = [
            _claude_bin(),
            "-p",
            "/usage",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "bypassPermissions",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=self._subprocess_env(),
                limit=1024 * 1024 * 20,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        except (OSError, asyncio.TimeoutError):
            return None
        final_text: str | None = None
        for line in stdout.decode("utf-8", errors="ignore").splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if item.get("type") == "result":
                result_text = item.get("result")
                if isinstance(result_text, str):
                    final_text = result_text
        if not final_text:
            return None
        return _parse_usage_output(final_text)

    async def start_task(self, request: RuntimeStartRequest) -> RuntimeSession:
        session = _ClaudeSession(
            working_directory=request.working_directory,
            default_branch=request.default_branch,
            model=None if is_default_model_alias(request.model) else request.model.strip(),
            execution_mode=request.execution_mode,
        )
        # A task can switch engines and later return to Claude. Each start needs
        # a new transcript for the conversation context supplied by Zenbar.
        session_id = str(uuid4())
        self._sessions[session_id] = session
        asyncio.create_task(self._run_turn(session, request.prompt, new_session_id=session_id))
        return RuntimeSession(session_id=session_id, effective_model=session.model or "claude-default")

    async def followup_task(
        self, session_id: str, message: str, selected_skill: str | None = None, model: str | None = None
    ) -> RuntimeSession:
        session = self._require_session(session_id)
        if model is not None:
            # Each turn is its own CLI spawn (--resume keeps the same Claude
            # session/history going; --model is a separate, independent
            # flag), so switching the model doesn't require a new session --
            # sticky from here on, not just for this one message.
            session.model = None if is_default_model_alias(model) else model.strip()
        asyncio.create_task(self._run_turn(session, message, new_session_id=None))
        return RuntimeSession(session_id=session_id, effective_model=session.model or "claude-default")

    async def retry_task(self, session_id: str) -> RuntimeSession:
        session = self._require_session(session_id)
        asyncio.create_task(self._run_turn(session, "Please try that again.", new_session_id=None))
        return RuntimeSession(session_id=session_id, effective_model=session.model or "claude-default")

    async def stop_task(self, session_id: str) -> None:
        session = self._require_session(session_id)
        if session.current_process is not None and session.current_process.returncode is None:
            session.current_process.terminate()
            await session.queue.put(RuntimeEvent(type="stopped", message="Claude turn stopped"))

    async def approve_task(self, session_id: str) -> None:
        raise RuntimeError(
            "Claude Code handles tool permissions for headless tasks. There is no pending approval to grant."
        )

    async def respond_task(self, session_id: str, request_id: int | str, answers: dict[str, list[str]]) -> None:
        raise RuntimeError("Claude tasks do not pause for user input in headless mode.")

    async def get_diff(self, session_id: str) -> TaskDiff:
        return self._require_session(session_id).latest_diff

    async def subscribe_events(self, session_id: str) -> AsyncIterator[RuntimeEvent]:
        session = self._require_session(session_id)
        while True:
            yield await session.queue.get()

    def knows_session(self, session_id: str) -> bool:
        return session_id in self._sessions

    async def reattach_session(self, session_id: str, request: RuntimeStartRequest) -> bool:
        # The CLI keeps the transcript for --session-id on disk, so
        # nothing about the session is lost when this process restarts except
        # this bookkeeping. Rebuilding it lets the next turn `--resume` the
        # same conversation. Before this, every API restart sent the task down
        # the "session expired" path, which re-seeded the agent with a
        # three-message summary instead (2026-10-09, four restarts in a day).
        if session_id in self._sessions:
            return True
        if "/" in session_id or not any((self._config_dir() / "projects").glob(f"*/{session_id}.jsonl")):
            return False
        self._sessions[session_id] = _ClaudeSession(
            working_directory=request.working_directory,
            default_branch=request.default_branch,
            model=None if is_default_model_alias(request.model) else request.model.strip(),
            execution_mode=request.execution_mode,
            claude_session_id=session_id,
        )
        return True

    def has_running_turn(self, session_id: str) -> bool:
        # A turn is a `claude --print` child of this process, so one that was
        # running when the API restarted died with it.
        session = self._sessions.get(session_id)
        process = session.current_process if session else None
        return process is not None and process.returncode is None

    def _require_session(self, session_id: str) -> _ClaudeSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise RuntimeError("Unknown Claude session")
        return session

    async def _run_turn(self, session: _ClaudeSession, prompt: str, new_session_id: str | None) -> None:
        # Plan mode is a real CLI feature here (unlike Grok/Antigravity) --
        # confirmed live that `--permission-mode plan` leaves files
        # untouched and instead produces a plan the CLI prints as its final
        # answer, since there's no human present in headless mode to drive
        # the interactive ExitPlanMode approval.
        permission_mode = "plan" if session.execution_mode == "plan" else "bypassPermissions"
        input_message = None
        if self._auth == "oauth" and session.execution_mode == "execute":
            permission_mode = "auto"
            input_message = {
                "type": "user",
                "session_id": new_session_id or session.claude_session_id or "default",
                "parent_tool_use_id": None,
                "message": {"role": "user", "content": prompt},
            }
        base_args = [
            _claude_bin(),
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            permission_mode,
        ]
        if input_message is not None:
            base_args += ["--input-format", "stream-json"]
        if session.model:
            base_args += ["--model", session.model]
        prompt_args = [] if input_message is not None else [prompt]
        if new_session_id:
            args = [*base_args, "--session-id", new_session_id, *prompt_args]
        elif session.claude_session_id:
            args = [*base_args, "--resume", session.claude_session_id, *prompt_args]
        else:
            args = [*base_args, *prompt_args]

        await session.queue.put(RuntimeEvent(type="agent_status", message="Claude turn started"))

        try:
            raw_final_text, is_error, stderr_tail, returncode = await self._spawn_and_stream(session, args, input_message)
        except FileNotFoundError:
            await session.queue.put(RuntimeEvent(type="failed", message=f"Claude CLI not found at {_claude_bin()}"))
            return
        except Exception as exc:  # noqa: BLE001 - surface any spawn/stream failure to the UI
            await session.queue.put(RuntimeEvent(type="failed", message=f"Claude turn errored: {exc}"))
            return

        if (
            new_session_id
            and returncode != 0
            and "is already in use" in stderr_tail.decode("utf-8", errors="ignore")
        ):
            # Our own in-memory session bookkeeping can go stale (e.g. the
            # API process restarted) while the Claude CLI's own session
            # store -- which lives on disk, independent of us -- still
            # remembers this id perfectly well. --session-id then means
            # "create," which the CLI correctly refuses since one already
            # exists; --resume is what actually continues it. Hit for real:
            # a follow-up on a session that predated a restart failed with
            # "Session ID <id> is already in use" instead of just resuming.
            resume_args = [*base_args, "--resume", new_session_id, *prompt_args]
            try:
                raw_final_text, is_error, stderr_tail, returncode = await self._spawn_and_stream(
                    session, resume_args, input_message
                )
            except FileNotFoundError:
                await session.queue.put(RuntimeEvent(type="failed", message=f"Claude CLI not found at {_claude_bin()}"))
                return
            except Exception as exc:  # noqa: BLE001 - surface any spawn/stream failure to the UI
                await session.queue.put(RuntimeEvent(type="failed", message=f"Claude turn errored: {exc}"))
                return

        raw_final_text = raw_final_text.strip()
        display_text = raw_final_text or "(Claude produced no text response.)"
        await session.queue.put(
            RuntimeEvent(
                type="agent_status",
                message=display_text,
                payload={"source": "agent_message", "full_content": display_text},
            )
        )

        diff = compute_workspace_diff(session.working_directory, session.default_branch, "Claude")
        session.latest_diff = diff
        if diff.files_changed:
            await session.queue.put(RuntimeEvent(type="diff_generated", message=diff.summary, payload=diff.model_dump()))

        if returncode == 0 and not is_error:
            await session.queue.put(RuntimeEvent(type="completed", message="Claude turn completed"))
        else:
            stderr_text = stderr_tail.decode("utf-8", errors="ignore")
            # Claude's own `result` text is usually the actual diagnosis
            # (e.g. "There's an issue with the selected model ...") --
            # confirmed live that stderr is empty even on a real failure
            # (an invalid --model), unlike Grok/Antigravity where stderr is
            # the only place the reason shows up. Prefer it, fall back to
            # stderr for anything that fails before producing a result at
            # all (e.g. a spawn-adjacent error).
            reason = raw_final_text or summarize_stderr_for_failure(stderr_text)
            message = f"Claude exited with code {returncode}"
            if reason:
                message += f": {reason}"
            await session.queue.put(RuntimeEvent(type="failed", message=message, payload={"stderr": stderr_text}))

    async def _spawn_and_stream(
        self, session: _ClaudeSession, args: list[str], input_message: dict[str, Any] | None = None
    ) -> tuple[str, bool, bytes, int | None]:
        """Runs one Claude CLI invocation to completion, streaming its
        stream-json output into the session's event queue as it goes.
        Split out of _run_turn so a --session-id "already in use" collision
        can retry with --resume using the exact same spawn/stream logic,
        rather than a second, drifting copy of it.
        """
        raw_final_text = ""
        is_error = False
        stderr_tail = b""
        returncode: int | None = None
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=session.working_directory,
            stdin=asyncio.subprocess.PIPE if input_message is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._subprocess_env(),
            # A single NDJSON line can carry a full tool_call's before/
            # after file content, comfortably past asyncio's 64KiB
            # readline() default -- same ceiling hit for real on Grok
            # and Antigravity turns touching a large file.
            limit=1024 * 1024 * 20,
        )
        session.current_process = proc
        try:
            assert proc.stdout is not None
            if input_message is not None:
                assert proc.stdin is not None
                await self._send_auto_prompt(proc.stdin, proc.stdout, input_message)
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    item = json.loads(line.decode("utf-8", errors="ignore"))
                except json.JSONDecodeError:
                    continue
                result = await self._handle_stream_event(session, item)
                if result is not None:
                    raw_final_text, is_error = result
            if proc.stderr is not None:
                stderr_tail = (await proc.stderr.read())[-2000:]
            returncode = await proc.wait()
        finally:
            if returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            session.current_process = None
        return raw_final_text, is_error, stderr_tail, returncode

    async def _send_auto_prompt(
        self, stdin: asyncio.StreamWriter, stdout: asyncio.StreamReader, input_message: dict[str, Any]
    ) -> None:
        # Headless Claude can report Manual despite --permission-mode auto.
        # Apply the SDK's permission-mode control before sending a user prompt.
        try:
            async with asyncio.timeout(20):
                requests = (
                    {"subtype": "initialize"},
                    {"subtype": "set_permission_mode", "mode": "auto"},
                )
                for request in requests:
                    request_id = request["subtype"]
                    message = {"type": "control_request", "request_id": request_id, "request": request}
                    stdin.write((json.dumps(message) + "\n").encode())
                    await stdin.drain()
                    while line := await stdout.readline():
                        item = json.loads(line)
                        if item.get("type") != "control_response":
                            continue
                        response = item.get("response", {})
                        if response.get("request_id") == request_id:
                            if response.get("subtype") != "success":
                                raise RuntimeError(f"Claude Code rejected {request_id} for automatic permissions")
                            break
                    else:
                        raise RuntimeError("Claude Code exited before automatic permissions were enabled")
                stdin.write((json.dumps(input_message) + "\n").encode())
                await stdin.drain()
        except TimeoutError:
            raise RuntimeError("Claude Code timed out enabling automatic permissions") from None
        finally:
            stdin.close()

    async def _handle_stream_event(self, session: _ClaudeSession, item: dict[str, Any]) -> tuple[str, bool] | None:
        """Emits any user-facing event for this stream-json line. Returns
        `(final_text, is_error)` once the terminal `result` event is seen
        (the authoritative source for both -- see the class docstring);
        `None` otherwise."""
        event_type = item.get("type")
        if event_type == "system" and item.get("subtype") == "init":
            session_id = item.get("session_id")
            if isinstance(session_id, str) and session_id:
                session.claude_session_id = session_id
        elif event_type == "assistant":
            for block in item.get("message", {}).get("content", []):
                block_type = block.get("type")
                if block_type == "tool_use":
                    tool_name = block.get("name") or "tool"
                    await session.queue.put(
                        RuntimeEvent(
                            type="command_executed",
                            message=f"Running {tool_name}...",
                            payload=block.get("input"),
                        )
                    )
                elif block_type == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text.strip():
                        await session.queue.put(RuntimeEvent(type="agent_status", message=text))
                # "thinking" blocks are internal reasoning and deliberately
                # not surfaced, matching how Grok/Antigravity treat theirs.
        elif event_type == "result":
            session_id = item.get("session_id")
            if isinstance(session_id, str) and session_id:
                session.claude_session_id = session_id
            result_text = item.get("result")
            return (result_text if isinstance(result_text, str) else ""), bool(item.get("is_error"))
        return None
