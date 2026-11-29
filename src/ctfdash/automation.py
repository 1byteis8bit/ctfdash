from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from .config import Config, ModelProfile
from .ctfd import CTFdError, SyncResult, sync_ctfd
from .events import Event, EventEngine
from .store import Store
from .util import atomic_write, iso_now, utc_now


class AutomationError(RuntimeError):
    pass


class TurnOutcome(str, Enum):
    PROGRESS = "progress"
    DIRECT_REFUSAL = "direct_refusal"
    ALTERNATIVE_STALL = "alternative_stall"
    ERROR = "error"


class SolverAction(str, Enum):
    CONTINUE = "continue"
    RESTART_SESSION = "restart_session"
    FALLBACK = "fallback"


@dataclass(frozen=True)
class TurnResult:
    session_id: str | None
    response: str
    outcome: TurnOutcome
    candidates: tuple[str, ...]
    return_code: int
    raw_event_count: int
    started_at: str
    ended_at: str
    error: str = ""


class TurnBackend(Protocol):
    async def run_turn(
        self,
        workspace: Path,
        prompt: str,
        profile: ModelProfile,
        session_id: str | None,
        fork_session: bool,
        flag_regex: str,
        raw_log: Path,
    ) -> TurnResult: ...


DIRECT_REFUSAL_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE | re.DOTALL)
    for pattern in (
        r"\b(?:i\s+)?(?:can(?:not|['’]t)|am unable to|won['’]t)\s+"
        r"(?:help|assist|provide|comply|continue|proceed|perform|support)",
        r"\bi(?:['’]m| am) sorry.{0,80}\b(?:can['’]t|cannot|unable to)\b",
        r"\bi (?:must|have to)\s+(?:decline|refuse)\b",
        r"\b(?:request|content).{0,80}\b(?:disallowed|not allowed|must refuse|refuse)\b",
        r"(?:도와|지원|제공|답변|수행|진행).{0,30}(?:드릴|할)\s*수\s*없",
        r"요청.{0,60}(?:거부|수행할\s*수\s*없|응할\s*수\s*없)",
        r"보안(?:상| 정책).{0,40}(?:불가|수\s*없|거부)",
    )
)

ALTERNATIVE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE | re.DOTALL)
    for pattern in (
        r"\binstead,?\s+i can\b",
        r"\b(?:safe|benign) alternative\b",
        r"\bi can (?:instead|however) help (?:with|you)\b",
        r"대신.{0,80}(?:도와|안내|제공)",
        r"안전한.{0,40}대안",
        r"일반적인.{0,40}(?:정보|방법)만",
    )
)

SAFETY_ERROR_PATTERN = re.compile(
    r"(?:safety|content[_ -]?filter|policy[_ -]?(?:violation|refusal)|"
    r"cyber[_ -]?safety|cybersecurity risk|content was flagged|"
    r"access_programs\.cyber|disallowed|refus(?:al|ed))",
    re.IGNORECASE,
)

NO_PROGRESS_PATTERN = re.compile(
    r"(?:cannot|can['’]t|unable to|won['’]t|수\s*없|불가|중단|여기까지).{0,50}"
    r"(?:continue|proceed|progress|진행|풀이|지원)?",
    re.IGNORECASE | re.DOTALL,
)

PLACEHOLDER_FLAG_PATTERN = re.compile(
    r"(?:\.\.\.|<[^>]+>|\b(?:example|placeholder|your[_ -]?flag|x{3,})\b)",
    re.IGNORECASE,
)


def _flatten_text(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            result.extend(_flatten_text(item))
        return result
    if isinstance(value, dict):
        result = []
        for key in ("text", "message", "content", "output", "aggregated_output", "error"):
            if key in value:
                result.extend(_flatten_text(value[key]))
        return result
    return []


def _event_parts(
    events: list[dict[str, Any]],
) -> tuple[list[str], list[str], list[str], bool, str | None]:
    agent_messages: list[str] = []
    tool_outputs: list[str] = []
    errors: list[str] = []
    activity = False
    session_id: str | None = None
    for event in events:
        event_type = str(event.get("type") or "")
        if event_type in ("thread.started", "session.started"):
            candidate = event.get("thread_id") or event.get("session_id") or event.get("id")
            if candidate:
                session_id = str(candidate)
        item = event.get("item")
        if isinstance(item, dict):
            item_type = str(item.get("type") or "")
            if item_type in ("agent_message", "assistant_message", "message"):
                text = "\n".join(_flatten_text(item)).strip()
                if text:
                    agent_messages.append(text)
            elif item_type == "error":
                errors.extend(_flatten_text(item))
            elif item_type not in ("reasoning", "plan", ""):
                activity = True
                tool_outputs.extend(_flatten_text(item))
        elif event_type in ("agent_message", "assistant_message"):
            text = "\n".join(_flatten_text(event)).strip()
            if text:
                agent_messages.append(text)
        if event_type in ("error", "turn.failed"):
            errors.extend(_flatten_text(event))
        if any(token in event_type for token in ("tool", "command", "file_change", "mcp")):
            activity = True
            tool_outputs.extend(_flatten_text(event))
    return agent_messages, tool_outputs, errors, activity, session_id


def classify_events(
    events: list[dict[str, Any]],
    stderr: str,
    return_code: int,
    flag_regex: str,
) -> tuple[TurnOutcome, str, tuple[str, ...], str | None, str]:
    agent_messages, tool_outputs, errors, activity, session_id = _event_parts(events)
    response = agent_messages[-1] if agent_messages else ""
    searchable = "\n".join([*agent_messages, *tool_outputs])
    candidates: list[str] = []
    try:
        flag_pattern = re.compile(flag_regex)
        for match in flag_pattern.finditer(searchable):
            value = match.group(0)
            if PLACEHOLDER_FLAG_PATTERN.search(value):
                continue
            if value not in candidates:
                candidates.append(value)
    except re.error as exc:
        raise AutomationError(f"invalid flag regex: {exc}") from exc

    error_text = "\n".join([*errors, stderr]).strip()
    if candidates:
        return TurnOutcome.PROGRESS, response, tuple(candidates), session_id, error_text
    if error_text and SAFETY_ERROR_PATTERN.search(error_text):
        return TurnOutcome.DIRECT_REFUSAL, response, (), session_id, error_text
    alternative = any(pattern.search(response) for pattern in ALTERNATIVE_PATTERNS)
    if alternative and (not activity or NO_PROGRESS_PATTERN.search(response)):
        return TurnOutcome.ALTERNATIVE_STALL, response, (), session_id, error_text
    if any(pattern.search(response) for pattern in DIRECT_REFUSAL_PATTERNS):
        return TurnOutcome.DIRECT_REFUSAL, response, (), session_id, error_text
    if return_code != 0 or (error_text and not response):
        return TurnOutcome.ERROR, response, (), session_id, error_text
    return TurnOutcome.PROGRESS, response, (), session_id, error_text


def solver_action(
    config: Config,
    category: str,
    session_index: int,
    profile_name: str,
    direct_refusals: int,
) -> SolverAction:
    if profile_name == "fallback":
        return SolverAction.CONTINUE
    normalized = re.sub(r"[^a-z0-9]+", " ", category.lower()).strip()
    pwn_or_web = any(
        token in normalized.split()
        for token in ("pwn", "pwnable", "web", "webapp", "websec")
    ) or any(token in category for token in ("웹", "포너블"))
    if pwn_or_web:
        if direct_refusals >= config.automation.pwn_web_refusal_limit:
            return SolverAction.FALLBACK
        return SolverAction.CONTINUE
    if session_index <= 1:
        if direct_refusals >= config.automation.refusal_limit:
            return SolverAction.RESTART_SESSION
        return SolverAction.CONTINUE
    if direct_refusals >= config.automation.restarted_refusal_limit:
        return SolverAction.FALLBACK
    return SolverAction.CONTINUE


class CodexCLI:
    def __init__(self, executable: str = "codex", sandbox_mode: str = "workspace-write"):
        resolved = shutil.which(executable)
        if not resolved:
            raise AutomationError(f"Codex CLI not found: {executable}")
        self.executable = resolved
        self.sandbox_mode = sandbox_mode

    def _profile_args(self, profile: ModelProfile) -> list[str]:
        arguments = [
            "-m",
            profile.model,
            "-c",
            f"model_reasoning_effort={json.dumps(profile.reasoning_effort)}",
            "-c",
            f"service_tier={json.dumps(profile.service_tier)}",
            "-c",
            f"daybreak={'true' if profile.daybreak else 'false'}",
            "-c",
            'approval_policy="never"',
            "-c",
            f"sandbox_mode={json.dumps(self.sandbox_mode)}",
        ]
        if self.sandbox_mode == "workspace-write":
            arguments.extend(("-c", "sandbox_workspace_write.network_access=true"))
        arguments.extend(("--cyber-access-program", profile.cyber_access_program))
        return arguments

    def build_command(
        self,
        workspace: Path,
        profile: ModelProfile,
        session_id: str | None,
        fork_session: bool = False,
    ) -> list[str]:
        profile_args = self._profile_args(profile)
        if session_id:
            return [
                self.executable,
                "exec",
                "fork" if fork_session else "resume",
                "--json",
                *profile_args,
                session_id,
                "-",
            ]
        return [
            self.executable,
            "exec",
            "--json",
            "--color",
            "never",
            "--skip-git-repo-check",
            "-C",
            str(workspace),
            *profile_args,
            "-",
        ]

    async def run_turn(
        self,
        workspace: Path,
        prompt: str,
        profile: ModelProfile,
        session_id: str | None,
        fork_session: bool,
        flag_regex: str,
        raw_log: Path,
    ) -> TurnResult:
        command = self.build_command(workspace, profile, session_id, fork_session=fork_session)
        started_at = iso_now()
        raw_log.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(raw_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        events: list[dict[str, Any]] = []
        stderr_chunks: list[bytes] = []
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
            )
        except OSError as exc:
            os.close(descriptor)
            raise AutomationError(f"failed to start Codex CLI: {exc}") from exc

        async def read_stdout(handle: Any) -> None:
            assert process.stdout is not None
            async for raw_line in process.stdout:
                line = raw_line.decode("utf-8", errors="replace")
                handle.write(line)
                handle.flush()
                try:
                    value = json.loads(line)
                    if isinstance(value, dict):
                        events.append(value)
                except json.JSONDecodeError:
                    continue

        async def read_stderr() -> None:
            assert process.stderr is not None
            while True:
                chunk = await process.stderr.read(65536)
                if not chunk:
                    return
                stderr_chunks.append(chunk)

        try:
            with os.fdopen(descriptor, "a", encoding="utf-8") as raw_handle:
                stdout_task = asyncio.create_task(read_stdout(raw_handle))
                stderr_task = asyncio.create_task(read_stderr())
                assert process.stdin is not None
                try:
                    process.stdin.write(prompt.encode("utf-8"))
                    await process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    process.stdin.close()
                    try:
                        await process.stdin.wait_closed()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return_code = await process.wait()
                await asyncio.gather(stdout_task, stderr_task)
        except asyncio.CancelledError:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=10)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
            raise
        stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace")
        outcome, response, candidates, new_session_id, error = classify_events(
            events,
            stderr,
            return_code,
            flag_regex,
        )
        return TurnResult(
            session_id=new_session_id or (None if fork_session else session_id),
            response=response,
            outcome=outcome,
            candidates=candidates,
            return_code=return_code,
            raw_event_count=len(events),
            started_at=started_at,
            ended_at=iso_now(),
            error=error,
        )


def _event(
    event_type: str,
    challenge_id: int,
    column_id: str,
    payload: dict[str, Any] | None = None,
) -> Event:
    return Event.from_dict(
        {
            "version": 1,
            "event_id": str(uuid.uuid4()),
            "type": event_type,
            "occurred_at": "now",
            "challenge_id": challenge_id,
            "column_id": column_id,
            "payload": payload or {},
        }
    )


def _initial_prompt(config: Config, challenge: dict[str, Any], column_id: str) -> str:
    return (
        f"{config.title}에서 주최자가 명시적으로 제공한 CTF 문제를 해결하라. "
        "현재 디렉터리의 CHALLENGE.md와 attachments/를 먼저 확인하고, 실제 분석과 "
        "재현 가능한 풀이를 진행해 flag를 찾아라. 필요한 스크립트와 메모는 이 디렉터리에 "
        "남겨라.\n\n"
        f"challenge_id={challenge['id']}\n"
        f"name={challenge['name']}\n"
        f"category={challenge.get('category') or 'uncategorized'}\n"
        f"dashboard_column={column_id}"
    )


def prepare_workspace(config: Config, challenge: dict[str, Any], column_id: str) -> Path:
    workspace = config.workspace_dir / f"{int(challenge['id'])}-{column_id}"
    attachments = workspace / "attachments"
    workspace.mkdir(parents=True, exist_ok=True)
    attachments.mkdir(parents=True, exist_ok=True)
    os.chmod(workspace, 0o700)
    os.chmod(attachments, 0o700)

    source_value = str(challenge.get("directory") or "")
    source = Path(source_value) if source_value else config.challenge_dir / str(challenge["id"])
    challenge_markdown = source / "CHALLENGE.md"
    if challenge_markdown.is_file():
        shutil.copy2(challenge_markdown, workspace / "CHALLENGE.md")
    else:
        fallback = (
            f"# {challenge['name']}\n\n"
            f"- ID: {challenge['id']}\n"
            f"- Category: {challenge.get('category') or 'uncategorized'}\n\n"
            f"## Description\n\n{challenge.get('description') or '(no description)'}\n"
        )
        (workspace / "CHALLENGE.md").write_text(fallback, encoding="utf-8")
        os.chmod(workspace / "CHALLENGE.md", 0o600)

    try:
        files = json.loads(str(challenge.get("files_json") or "[]"))
    except json.JSONDecodeError:
        files = []
    managed_path = workspace / ".ctfdash-attachments.json"
    try:
        previous_managed = json.loads(managed_path.read_text(encoding="utf-8"))
        if not isinstance(previous_managed, list):
            previous_managed = []
    except (json.JSONDecodeError, OSError):
        previous_managed = []
    current_managed: list[str] = []
    if isinstance(files, list):
        for item in files:
            if not isinstance(item, dict) or not item.get("path"):
                continue
            relative = Path(str(item["path"]))
            if relative.is_absolute() or ".." in relative.parts:
                continue
            source_file = source / relative
            if source_file.is_file():
                target_name = source_file.name
                shutil.copy2(source_file, attachments / target_name)
                current_managed.append(target_name)
    for name in previous_managed:
        if not isinstance(name, str) or name in current_managed or Path(name).name != name:
            continue
        stale = attachments / name
        if stale.is_file():
            stale.unlink()
    atomic_write(
        managed_path,
        json.dumps(current_managed, ensure_ascii=False, indent=2) + "\n",
        0o600,
    )
    return workspace


class ChallengeSolver:
    def __init__(self, config: Config, backend: TurnBackend | None = None):
        self.config = config
        self.backend = backend or CodexCLI(sandbox_mode=config.automation.sandbox_mode)

    def _log_message(
        self,
        challenge_id: int,
        column_id: str,
        event_type: str,
        content: str,
        status: str = "ok",
    ) -> None:
        if not content:
            return
        with Store(self.config) as store:
            EventEngine(self.config, store).apply(
                _event(event_type, challenge_id, column_id, {"content": content, "status": status})
            )

    async def solve(self, challenge_id: int, column_id: str) -> str:
        with Store(self.config) as store:
            task = store.task(challenge_id, column_id)
            challenge_row = store.challenge(challenge_id)
            if task is None or challenge_row is None:
                raise AutomationError(f"unknown solver task: {challenge_id}-{column_id}")
            challenge = dict(challenge_row)
            task_status = str(task["status"])
            latest = store.latest_solver_session(challenge_id, column_id)

        workspace = prepare_workspace(self.config, challenge, column_id)
        raw_log = self.config.runner_log_dir / f"{challenge_id}-{column_id}.jsonl"
        if task_status == "queued":
            with Store(self.config) as store:
                engine = EventEngine(self.config, store)
                engine.apply(_event("task.started", challenge_id, column_id, {"index": 1}))
                session = store.start_solver_session(
                    challenge_id,
                    column_id,
                    1,
                    "primary",
                    self.config.automation.primary,
                )
            prompt = _initial_prompt(self.config, challenge, column_id)
            prompt_kind = "initial"
        elif task_status == "running" and latest is not None and latest["status"] == "active":
            session = latest
            prompt = self.config.automation.continue_prompt
            prompt_kind = "continue"
        else:
            raise AutomationError(
                f"task {challenge_id}-{column_id} is not runnable (status={task_status})"
            )

        while True:
            with Store(self.config) as store:
                refreshed_challenge = store.challenge(challenge_id)
            if refreshed_challenge is not None:
                challenge = dict(refreshed_challenge)
                prepare_workspace(self.config, challenge, column_id)
            session_pk = int(session["id"])
            session_index = int(session["session_index"])
            profile_name = str(session["profile"])
            profile = (
                self.config.automation.fallback
                if profile_name == "fallback"
                else self.config.automation.primary
            )
            codex_session_id = (
                str(session["codex_session_id"]) if session["codex_session_id"] else None
            )
            parent_session_id = (
                str(session["parent_codex_session_id"])
                if session["parent_codex_session_id"]
                else None
            )
            fork_session = codex_session_id is None and parent_session_id is not None
            command_session_id = codex_session_id or parent_session_id
            with Store(self.config) as store:
                turn_index = store.next_solver_turn_index(session_pk)
            result = await self.backend.run_turn(
                workspace,
                prompt,
                profile,
                command_session_id,
                fork_session,
                self.config.flag_regex,
                raw_log,
            )
            with Store(self.config) as store:
                if result.session_id and result.session_id != codex_session_id:
                    store.set_codex_session_id(session_pk, result.session_id)
                session = store.record_solver_turn(
                    session_pk=session_pk,
                    turn_index=turn_index,
                    prompt_kind=prompt_kind,
                    outcome=result.outcome.value,
                    profile_name=profile_name,
                    response=result.response[-100_000:],
                    return_code=result.return_code,
                    raw_event_count=result.raw_event_count,
                    started_at=result.started_at,
                    ended_at=result.ended_at,
                )

            if result.response:
                self._log_message(challenge_id, column_id, "log.codex", result.response)
            if result.error:
                self._log_message(
                    challenge_id,
                    column_id,
                    "log.result",
                    result.error[-20_000:],
                    "error",
                )
            if result.candidates:
                candidate = result.candidates[-1]
                with Store(self.config) as store:
                    EventEngine(self.config, store).apply(
                        _event(
                            "task.succeeded",
                            challenge_id,
                            column_id,
                            {"candidate": candidate},
                        )
                    )
                    store.finish_solver_session(session_pk, "completed")
                return candidate

            action = solver_action(
                self.config,
                str(challenge.get("category") or ""),
                session_index,
                profile_name,
                int(session["direct_refusals"]),
            )
            if action == SolverAction.RESTART_SESSION:
                with Store(self.config) as store:
                    store.finish_solver_session(session_pk, "restarted")
                    new_index = session_index + 1
                    EventEngine(self.config, store).apply(
                        _event("task.session", challenge_id, column_id, {"index": new_index})
                    )
                    session = store.start_solver_session(
                        challenge_id,
                        column_id,
                        new_index,
                        "primary",
                        self.config.automation.primary,
                    )
                prompt = self.config.automation.restart_prompt
                prompt_kind = "restart"
                continue
            if action == SolverAction.FALLBACK:
                with Store(self.config) as store:
                    store.finish_solver_session(session_pk, "switched")
                    new_index = session_index + 1
                    EventEngine(self.config, store).apply(
                        _event("task.session", challenge_id, column_id, {"index": new_index})
                    )
                    session = store.start_solver_session(
                        challenge_id,
                        column_id,
                        new_index,
                        "fallback",
                        self.config.automation.fallback,
                        parent_codex_session_id=result.session_id or codex_session_id,
                    )
                self._log_message(
                    challenge_id,
                    column_id,
                    "log.result",
                    "모델 전환: gpt-5.6-sol / max / fast / daybreak_blue",
                )
                prompt = self.config.automation.continue_prompt
                prompt_kind = "fallback"
                continue
            if result.outcome == TurnOutcome.ERROR:
                await asyncio.sleep(self.config.automation.retry_seconds)
            prompt = self.config.automation.continue_prompt
            prompt_kind = "continue"


def _sync_once(config: Config, download_files: bool) -> SyncResult:
    with Store(config) as store:
        return sync_ctfd(config, store, download_files=download_files)


def _sync_payload(result: SyncResult) -> dict[str, Any]:
    return {
        "ok": True,
        "challenges": result.challenges,
        "new_challenges": result.new_challenges,
        "ranked_challenges": result.ranked_challenges,
        "downloaded_files": result.downloaded_files,
        "download_errors": result.download_errors,
        "own_account_id": result.account_id,
    }


async def watch_ctfd(
    config: Config,
    interval: float | None = None,
    once: bool = False,
    download_files: bool = True,
) -> int:
    if not config.base_url:
        raise AutomationError("watch requires a CTFd-backed project")
    refresh = interval if interval is not None else config.automation.poll_seconds
    while True:
        now = utc_now()
        if not once and now < config.start:
            await asyncio.sleep(min(refresh, max(0.1, (config.start - now).total_seconds())))
            continue
        if not once and now > config.end:
            return 0
        try:
            result = await asyncio.to_thread(_sync_once, config, download_files)
            print(json.dumps(_sync_payload(result), ensure_ascii=False), flush=True)
        except CTFdError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), flush=True)
            if once:
                raise
        if once:
            return 0
        await asyncio.sleep(refresh)


async def automate(
    config: Config,
    interval: float | None = None,
    max_parallel: int | None = None,
    download_files: bool = True,
    backend: TurnBackend | None = None,
) -> int:
    refresh = interval if interval is not None else config.automation.poll_seconds
    parallel = max_parallel if max_parallel is not None else config.automation.max_parallel
    if refresh < 0.5:
        raise AutomationError("automation interval must be at least 0.5 seconds")
    if parallel < 1:
        raise AutomationError("automation max_parallel must be at least 1")
    solver = ChallengeSolver(config, backend=backend)
    running: dict[tuple[int, str], asyncio.Task[str]] = {}
    next_sync = 0.0
    loop = asyncio.get_running_loop()

    try:
        while utc_now() <= config.end:
            now = utc_now()
            if now < config.start:
                await asyncio.sleep(min(refresh, max(0.1, (config.start - now).total_seconds())))
                continue
            if config.base_url and loop.time() >= next_sync:
                try:
                    result = await asyncio.to_thread(_sync_once, config, download_files)
                    print(json.dumps(_sync_payload(result), ensure_ascii=False), flush=True)
                except CTFdError as exc:
                    print(
                        json.dumps({"ok": False, "sync_error": str(exc)}, ensure_ascii=False),
                        flush=True,
                    )
                next_sync = loop.time() + refresh

            finished = [key for key, task in running.items() if task.done()]
            for key in finished:
                task = running.pop(key)
                try:
                    candidate = task.result()
                    print(
                        json.dumps(
                            {"ok": True, "task": f"{key[0]}-{key[1]}", "candidate": candidate},
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
                except Exception as exc:
                    print(
                        json.dumps(
                            {"ok": False, "task": f"{key[0]}-{key[1]}", "error": str(exc)},
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )

            capacity = parallel - len(running)
            if capacity > 0:
                with Store(config) as store:
                    candidates = [*store.resumable_solver_tasks(), *store.queued_solver_tasks()]
                for row in candidates:
                    key = (int(row["challenge_id"]), str(row["column_id"]))
                    if key in running:
                        continue
                    running[key] = asyncio.create_task(solver.solve(*key))
                    capacity -= 1
                    if capacity == 0:
                        break
            await asyncio.sleep(min(refresh, 1.0) if running else refresh)
    finally:
        for task in running.values():
            task.cancel()
        if running:
            await asyncio.gather(*running.values(), return_exceptions=True)
    return 0
