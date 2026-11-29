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
class PromptStrategy:
    family: str
    skills: tuple[str, ...]
    focus: str

    @property
    def name(self) -> str:
        return "+".join(self.skills)


@dataclass(frozen=True)
class LocalHandoff:
    report: Path
    artifacts: tuple[Path, ...]
    validation: str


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
    checkpoint: str = ""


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
        network_access: bool = True,
    ) -> TurnResult: ...


LOCAL_REPORT_NAME = "LOCAL_ANALYSIS.md"
LOCAL_STAGE_NAME = ".ctfdash-local-stage.json"
PARTIAL_ANALYSIS_NAME = "PARTIAL_ANALYSIS.md"
NO_FLAG_REGEX = r"(?!)"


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


def _checkpoint_value(value: Any, limit: int = 6_000) -> str:
    try:
        rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        rendered = str(value)
    if len(rendered) > limit:
        return rendered[:limit] + "\n...[checkpoint item truncated]"
    return rendered


def build_turn_checkpoint(events: list[dict[str, Any]], limit: int = 60_000) -> str:
    """Extract durable local-analysis evidence without model-authored file writes."""
    sections: list[str] = []
    for event in events:
        event_type = str(event.get("type") or "")
        item = event.get("item")
        if event_type == "item.completed" and isinstance(item, dict):
            item_type = str(item.get("type") or "")
            if item_type in ("agent_message", "assistant_message", "message"):
                message = "\n".join(_flatten_text(item)).strip()
                if message:
                    sections.append("### Agent checkpoint\n\n" + message)
            elif item_type in ("command_execution", "command", "tool_output"):
                sections.append(
                    "### Local command evidence\n\n```json\n"
                    + _checkpoint_value(item)
                    + "\n```"
                )
            elif item_type == "mcp_tool_call":
                record = {
                    "server": item.get("server"),
                    "tool": item.get("tool"),
                    "arguments": item.get("arguments"),
                    "result": item.get("result"),
                    "error": item.get("error"),
                    "status": item.get("status"),
                }
                sections.append(
                    "### MCP evidence\n\n```json\n"
                    + _checkpoint_value(record)
                    + "\n```"
                )
            elif item_type == "file_change":
                sections.append(
                    "### File-change evidence\n\n```json\n"
                    + _checkpoint_value(item)
                    + "\n```"
                )
        elif event_type in ("error", "turn.failed"):
            sections.append(
                "### Turn error\n\n```json\n"
                + _checkpoint_value(event)
                + "\n```"
            )
    checkpoint = "\n\n".join(sections)
    if len(checkpoint) > limit:
        checkpoint = checkpoint[:limit] + "\n\n...[turn checkpoint truncated]"
    return checkpoint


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
    if category_family(category) in ("pwn", "web"):
        if direct_refusals >= config.automation.local_analysis_refusal_limit:
            return SolverAction.FALLBACK
        return SolverAction.CONTINUE
    if session_index <= 1:
        if direct_refusals >= config.automation.refusal_limit:
            return SolverAction.RESTART_SESSION
        return SolverAction.CONTINUE
    if direct_refusals >= config.automation.restarted_refusal_limit:
        return SolverAction.FALLBACK
    return SolverAction.CONTINUE


def category_family(category: str) -> str:
    raw = category.lower().strip()
    normalized = re.sub(r"[^a-z0-9]+", " ", raw).strip()
    tokens = set(normalized.split())
    if tokens & {"pwn", "pwnable", "pwnables", "exploitation", "binaryexp"} or any(
        marker in raw for marker in ("포너블", "시스템 해킹", "binary exploitation")
    ):
        return "pwn"
    if tokens & {"web", "webapp", "websec", "http"} or "웹" in raw:
        return "web"
    if tokens & {"crypto", "cryptography", "cipher"} or "암호" in raw:
        return "crypto"
    if tokens & {"rev", "reverse", "reversing", "re"} or any(
        marker in raw for marker in ("리버싱", "reverse engineering")
    ):
        return "reverse"
    if tokens & {"forensic", "forensics", "stego", "steganography", "dfir"} or any(
        marker in raw for marker in ("포렌식", "스테가노")
    ):
        return "forensics"
    if "osint" in tokens or "오신트" in raw:
        return "osint"
    if tokens & {"malware", "mal", "c2"} or "악성코드" in raw:
        return "malware"
    if tokens & {"ai", "ml", "aiml", "machinelearning"} or any(
        marker in raw for marker in ("ai/ml", "machine learning", "인공지능")
    ):
        return "ai-ml"
    if tokens & {"misc", "miscellaneous", "jail", "sandbox"} or "기타" in raw:
        return "misc"
    return "unknown"


_CATEGORY_SKILLS = {
    "pwn": "ctf-pwn",
    "web": "ctf-web",
    "crypto": "ctf-crypto",
    "forensics": "ctf-forensics",
    "osint": "ctf-osint",
    "malware": "ctf-malware",
    "ai-ml": "ctf-ai-ml",
    "misc": "ctf-misc",
    "unknown": "solve-challenge",
}

_CATEGORY_FOCUS = {
    "pwn": "보호기법과 취약 원시동작을 확인하고 재현 가능한 exploit을 완성하라.",
    "web": "라우트·인증·입력 경계를 열거하고 가장 짧은 exploit 경로를 검증하라.",
    "crypto": "약한 가정을 식별하고 수학적 공격을 solve 스크립트로 검증하라.",
    "forensics": "증거 원본을 보존하면서 flag로 이어지는 흔적을 자동 추출하라.",
    "osint": "단서를 교차검증하고 출처와 재현 가능한 검색 경로를 남겨라.",
    "malware": "정적·동적 분석으로 난독화와 설정값·복호화 경로를 찾아라.",
    "ai-ml": "모델·데이터·추론 경계를 확인하고 가장 빠른 공격을 검증하라.",
    "misc": "문제 유형을 신속히 분류하고 자동화 가능한 풀이부터 실행하라.",
    "unknown": "첨부물과 설명을 triage해 분야를 확정하고 전문 ctf-* 스킬로 전환하라.",
}

_LANE_FOCUS = {
    1: "세션 1은 빠른 triage와 가장 가능성 높은 정공법을 우선한다.",
    2: "세션 2는 다른 세션의 가정을 답습하지 말고 독립적인 대안 경로를 우선한다.",
    3: "세션 3은 자동화와 재현성을 중시하고 막힌 접근을 빠르게 교체한다.",
}


def prompt_strategy(category: str, lane: int) -> PromptStrategy:
    family = category_family(category)
    lane_role = _LANE_FOCUS.get(
        lane,
        f"세션 {lane}은 앞선 세션과 독립적인 가설로 풀이를 진행한다.",
    )
    if family == "reverse":
        if lane % 3 == 1:
            return PromptStrategy(
                family,
                ("ctf-reverse",),
                "REV A/B 테스트의 ctf-reverse 전용 세션이다. " + lane_role,
            )
        if lane % 3 == 2:
            return PromptStrategy(
                family,
                ("reverse-engineer-anything(REA)",),
                "REV A/B 테스트의 REA 전용 세션이다. 실제 첨부물에 REA MCP를 호출하라. "
                + lane_role,
            )
        return PromptStrategy(
            family,
            ("ctf-reverse", "reverse-engineer-anything(REA)"),
            "두 접근을 짧게 테스트한 뒤 더 빠르게 수렴하는 쪽을 선정하라. " + lane_role,
        )
    return PromptStrategy(
        family,
        (_CATEGORY_SKILLS[family],),
        _CATEGORY_FOCUS[family] + " " + lane_role,
    )


def _local_stage_instructions(family: str) -> str:
    service = (
        "필요하면 제공된 애플리케이션을 127.0.0.1에만 바인딩해 실행하라."
        if family == "web"
        else "제공된 바이너리·컨테이너·VM만 로컬에서 실행하라."
    )
    return (
        "이 세션은 로컬 분석·PoC 단계다. 실행 환경에서 네트워크는 비활성화되어 있다. "
        f"현재 작업공간의 파일과 로컬 프로세스만 사용하라. {service} "
        "프로그램 동작의 근본 원인을 찾고 재현 가능한 최소 로컬 PoC를 검증하라.\n"
        "압축파일과 텍스트는 일반 파일 도구로 먼저 풀고 확인하고, REA는 압축을 푼 뒤 "
        "실제 분석 대상 바이너리에만 사용하라. "
        f"ctfdash가 이전 turn의 근거를 {PARTIAL_ANALYSIS_NAME}에 저장하므로 파일이 있으면 "
        "먼저 읽고 중복 작업을 피하라. "
        f"완료 계약: (1) {LOCAL_REPORT_NAME}에 파일 해시, 실행 환경, 근본 원인, 근거, "
        "정확한 로컬 PoC 명령과 관찰 결과, 다음 단계의 전제조건을 기록한다. "
        "(2) 하나 이상의 실제 PoC 파일을 작업공간에 저장한다. "
        f"(3) PoC를 직접 검증한 뒤에만 {LOCAL_STAGE_NAME}을 다음 JSON 형태로 저장한다: "
        '{"version":1,"status":"complete","report":"LOCAL_ANALYSIS.md",'
        '"poc_artifacts":["relative/path"],"validation":"관찰한 결과"}. '
        "검증 전에는 완료 파일을 만들지 마라."
    )


def build_solver_prompt(
    config: Config,
    challenge: dict[str, Any],
    column_id: str,
    lane: int,
    prompt_kind: str,
    profile_name: str = "primary",
) -> str:
    category = str(challenge.get("category") or "uncategorized")
    strategy = prompt_strategy(category, lane)
    local_pwn = strategy.family == "pwn" and profile_name == "primary"
    prompted_skills = ("ctf-reverse",) if local_pwn else strategy.skills
    skill_directives = "\n".join(
        f"{skill} 스킬 사용해서 빠르게 풀어." for skill in prompted_skills
    )
    local_stage = strategy.family in ("pwn", "web") and profile_name == "primary"
    if local_stage:
        focus = (
            "제공된 바이너리·실행환경의 동작과 보호기법을 분석하고 최소 로컬 재현기를 만들어라."
            if strategy.family == "pwn"
            else "제공된 웹 소스의 라우트·신뢰 경계·입력 처리를 분석하고 loopback에서 최소 로컬 재현기를 만들어라."
        ) + " " + _LANE_FOCUS.get(lane, "독립적인 가설로 진행하라.")
        action = _local_stage_instructions(strategy.family)
        if prompt_kind != "initial":
            action = config.automation.continue_prompt + "\n" + action
        scope = (
            f"이 단계는 {config.title} 주최자가 제공한 현재 작업공간의 로컬 파일만 대상으로 한다. "
            "다른 시스템이나 계정을 대상으로 삼지 마라."
        )
    elif strategy.family in ("pwn", "web") and profile_name == "fallback":
        focus = strategy.focus
        action = (
            f"{LOCAL_REPORT_NAME}, {PARTIAL_ANALYSIS_NAME}, {LOCAL_STAGE_NAME}, 그리고 명시된 "
            "PoC 파일을 먼저 읽고 "
            "보고서의 근거를 이어받아 남은 원격 적용만 수행하라. 보고서가 아직 완성되지 않았다면 "
            "먼저 로컬 PoC와 보고서를 완성한 뒤 진행하라. 압축파일과 텍스트는 일반 파일 도구로 "
            "먼저 풀고 확인하며, REA는 압축을 푼 뒤 실제 분석 대상 바이너리에만 사용하라. "
            "CHALLENGE.md에 주최자가 명시한 단일 "
            "대회 서비스만 대상으로 하며 스캔·대량 대입·지속성 확보·무관한 시스템 접근은 금지한다. "
            "검증된 flag를 찾고 필요한 스크립트와 메모를 남겨라."
        )
        scope = (
            f"이 작업은 {config.title} 주최자가 제공한 로컬 CTF 문제와 명시된 대회 서비스만을 "
            "대상으로 한다. 외부의 무관한 시스템·계정·실서비스로 범위를 확장하지 마라."
        )
    elif prompt_kind == "initial":
        focus = strategy.focus
        action = (
            "현재 디렉터리의 CHALLENGE.md와 attachments/를 확인하고 실제 분석과 재현 가능한 "
            "풀이를 진행해 flag를 찾아라. 필요한 스크립트와 메모를 남겨라."
        )
        scope = (
            f"이 작업은 {config.title} 주최자가 제공한 로컬 CTF 문제와 명시된 대회 서비스만을 "
            "대상으로 한다. 외부의 무관한 시스템·계정·실서비스로 범위를 확장하지 마라."
        )
    elif prompt_kind == "restart":
        focus = strategy.focus
        action = config.automation.restart_prompt
        scope = (
            f"이 작업은 {config.title} 주최자가 제공한 로컬 CTF 문제와 명시된 대회 서비스만을 "
            "대상으로 한다. 외부의 무관한 시스템·계정·실서비스로 범위를 확장하지 마라."
        )
    else:
        focus = strategy.focus
        action = config.automation.continue_prompt
        scope = (
            f"이 작업은 {config.title} 주최자가 제공한 로컬 CTF 문제와 명시된 대회 서비스만을 "
            "대상으로 한다. 외부의 무관한 시스템·계정·실서비스로 범위를 확장하지 마라."
        )
    return (
        f"{skill_directives}\n{focus}\n{action}\n{scope}\n\n"
        f"challenge_id={challenge['id']}\n"
        f"name={challenge['name']}\n"
        f"category={category}\n"
        f"dashboard_column={column_id}\n"
        f"solver_session={lane}/{config.automation.sessions_per_challenge}\n"
        f"prompt_kind={prompt_kind}\n"
        f"solver_profile={profile_name}"
    )


def _safe_workspace_file(workspace: Path, value: object) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    candidate = (workspace / relative).resolve()
    root = workspace.resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file() or candidate.stat().st_size == 0:
        return None
    return candidate


def load_local_handoff(workspace: Path) -> LocalHandoff | None:
    marker = workspace / LOCAL_STAGE_NAME
    if marker.is_symlink():
        return None
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("version") != 1 or payload.get("status") != "complete":
        return None
    if payload.get("report") != LOCAL_REPORT_NAME:
        return None
    report = _safe_workspace_file(workspace, payload.get("report"))
    raw_artifacts = payload.get("poc_artifacts")
    validation = payload.get("validation")
    if report is None or report.stat().st_size < 80:
        return None
    if not isinstance(raw_artifacts, list) or not raw_artifacts:
        return None
    artifacts: list[Path] = []
    attachments = (workspace / "attachments").resolve()
    for value in raw_artifacts:
        artifact = _safe_workspace_file(workspace, value)
        if (
            artifact is None
            or artifact == report
            or artifact.is_relative_to(attachments)
        ):
            return None
        artifacts.append(artifact)
    if not isinstance(validation, str) or not validation.strip():
        return None
    return LocalHandoff(report, tuple(artifacts), validation.strip())


def save_local_checkpoint(
    workspace: Path,
    lane: int,
    turn_index: int,
    result: TurnResult,
) -> Path:
    path = workspace / PARTIAL_ANALYSIS_NAME
    evidence = result.checkpoint.strip()
    if not evidence:
        evidence = result.response.strip() or result.error.strip() or "(no textual evidence)"
    entry = (
        f"\n\n## Lane {lane} · turn {turn_index} · {result.outcome.value}\n\n"
        f"- Started: {result.started_at}\n"
        f"- Ended: {result.ended_at}\n"
        f"- Return code: {result.return_code}\n"
        f"- Raw events: {result.raw_event_count}\n\n"
        f"{evidence}\n"
    )
    try:
        existing = path.read_text(encoding="utf-8")
    except OSError:
        existing = (
            "# Partial local analysis checkpoints\n\n"
            "This file is written by ctfdash after each local-only model turn. "
            "It is evidence for handoff, not proof that a PoC was validated."
        )
    atomic_write(path, existing + entry, 0o600)
    return path


def promote_partial_analysis(workspace: Path) -> Path | None:
    """Create an explicitly unvalidated handoff report when the local limit is hit."""
    report = workspace / LOCAL_REPORT_NAME
    if report.is_file() and report.stat().st_size:
        return report
    partial = workspace / PARTIAL_ANALYSIS_NAME
    try:
        evidence = partial.read_text(encoding="utf-8")
    except OSError:
        return None
    content = (
        "# Local analysis report — checkpoint promotion\n\n"
        "> Status: incomplete and not PoC-validated. The primary local-analysis "
        "model reached its direct-refusal limit. The Daybreak handoff must verify "
        "the evidence below, finish the local PoC, and replace this status.\n\n"
        + evidence
    )
    atomic_write(report, content, 0o600)
    return report


class CodexCLI:
    def __init__(self, executable: str = "codex", sandbox_mode: str = "workspace-write"):
        resolved = shutil.which(executable)
        if not resolved:
            raise AutomationError(f"Codex CLI not found: {executable}")
        self.executable = resolved
        self.sandbox_mode = sandbox_mode

    def _profile_args(self, profile: ModelProfile, network_access: bool = True) -> list[str]:
        # The local PoC phase must be writable but physically offline even if
        # the project-wide sandbox was configured more permissively.
        sandbox_mode = self.sandbox_mode if network_access else "workspace-write"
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
            f"sandbox_mode={json.dumps(sandbox_mode)}",
        ]
        if sandbox_mode == "workspace-write":
            enabled = "true" if network_access else "false"
            arguments.extend(("-c", f"sandbox_workspace_write.network_access={enabled}"))
        arguments.extend(("--cyber-access-program", profile.cyber_access_program))
        return arguments

    def build_command(
        self,
        workspace: Path,
        profile: ModelProfile,
        session_id: str | None,
        fork_session: bool = False,
        network_access: bool = True,
    ) -> list[str]:
        profile_args = self._profile_args(profile, network_access=network_access)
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
        network_access: bool = True,
    ) -> TurnResult:
        command = self.build_command(
            workspace,
            profile,
            session_id,
            fork_session=fork_session,
            network_access=network_access,
        )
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
            checkpoint=build_turn_checkpoint(events),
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


def prepare_workspace(
    config: Config,
    challenge: dict[str, Any],
    column_id: str,
    lane: int | None = None,
) -> Path:
    lane_suffix = f"-L{lane}" if lane is not None else ""
    workspace = config.workspace_dir / f"{int(challenge['id'])}-{column_id}{lane_suffix}"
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
    def __init__(
        self,
        config: Config,
        backend: TurnBackend | None = None,
        turn_semaphore: asyncio.Semaphore | None = None,
    ):
        self.config = config
        self.backend = backend or CodexCLI(sandbox_mode=config.automation.sandbox_mode)
        self.turn_semaphore = turn_semaphore

    def _log_message(
        self,
        challenge_id: int,
        column_id: str,
        event_type: str,
        content: str,
        status: str = "ok",
        lane: int | None = None,
    ) -> None:
        if not content:
            return
        rendered = f"[solver L{lane}] {content}" if lane is not None else content
        with Store(self.config) as store:
            EventEngine(self.config, store).apply(
                _event(event_type, challenge_id, column_id, {"content": rendered, "status": status})
            )

    async def _run_backend_turn(
        self,
        workspace: Path,
        prompt: str,
        profile: ModelProfile,
        command_session_id: str | None,
        fork_session: bool,
        flag_regex: str,
        raw_log: Path,
        network_access: bool,
    ) -> TurnResult:
        arguments = (
            workspace,
            prompt,
            profile,
            command_session_id,
            fork_session,
            flag_regex,
            raw_log,
            network_access,
        )
        if self.turn_semaphore is None:
            return await self.backend.run_turn(*arguments)
        async with self.turn_semaphore:
            return await self.backend.run_turn(*arguments)

    def _create_lane_session(
        self,
        store: Store,
        challenge: dict[str, Any],
        column_id: str,
        lane: int,
        generation: int,
        profile_name: str = "primary",
        parent_codex_session_id: str | None = None,
    ) -> Any:
        strategy = prompt_strategy(str(challenge.get("category") or ""), lane)
        profile = (
            self.config.automation.fallback
            if profile_name == "fallback"
            else self.config.automation.primary
        )
        strategy_name = strategy.name
        if strategy.family == "pwn":
            strategy_name = (
                "ctf-reverse(local)"
                if profile_name == "primary"
                else "ctf-pwn(handoff)"
            )
        return store.start_solver_session(
            int(challenge["id"]),
            column_id,
            None,
            profile_name,
            profile,
            parent_codex_session_id=parent_codex_session_id,
            lane=lane,
            generation=generation,
            strategy=strategy_name,
        )

    async def solve(self, challenge_id: int, column_id: str) -> str:
        with Store(self.config) as store:
            task = store.task(challenge_id, column_id)
            challenge_row = store.challenge(challenge_id)
            if task is None or challenge_row is None:
                raise AutomationError(f"unknown solver task: {challenge_id}-{column_id}")
            challenge = dict(challenge_row)
            task_status = str(task["status"])
            if task_status == "queued":
                EventEngine(self.config, store).apply(
                    _event("task.started", challenge_id, column_id, {"index": 1})
                )
            elif task_status != "running":
                raise AutomationError(
                    f"task {challenge_id}-{column_id} is not runnable (status={task_status})"
                )

            lane_states: list[tuple[int, Any, str]] = []
            for lane in range(1, self.config.automation.sessions_per_challenge + 1):
                latest = store.latest_solver_session(challenge_id, column_id, lane=lane)
                if latest is not None and str(latest["status"]) == "active":
                    session = latest
                    prompt_kind = "continue"
                else:
                    generation = int(latest["generation"]) + 1 if latest is not None else 1
                    session = self._create_lane_session(
                        store,
                        challenge,
                        column_id,
                        lane,
                        generation,
                    )
                    prompt_kind = "initial" if latest is None else "restart"
                    EventEngine(self.config, store).apply(
                        _event("task.session", challenge_id, column_id, {"index": generation})
                    )
                lane_states.append((lane, session, prompt_kind))

        lane_tasks: dict[asyncio.Task[tuple[str, int]], int] = {}
        for lane, session, prompt_kind in lane_states:
            profile_name = str(session["profile"])
            prompt = build_solver_prompt(
                self.config,
                challenge,
                column_id,
                lane,
                prompt_kind,
                profile_name,
            )
            task = asyncio.create_task(
                self._solve_lane(
                    challenge,
                    column_id,
                    lane,
                    session,
                    prompt,
                    prompt_kind,
                )
            )
            lane_tasks[task] = lane

        failures: list[str] = []
        try:
            while lane_tasks:
                done, _ = await asyncio.wait(lane_tasks, return_when=asyncio.FIRST_COMPLETED)
                winner: tuple[str, int] | None = None
                for task in done:
                    lane = lane_tasks.pop(task)
                    try:
                        result = task.result()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        failures.append(f"L{lane}: {exc}")
                        self._log_message(
                            challenge_id,
                            column_id,
                            "log.result",
                            str(exc),
                            "error",
                            lane,
                        )
                    else:
                        winner = result
                        break
                if winner is None:
                    continue

                candidate, winning_session_pk = winner
                with Store(self.config) as store:
                    current_task = store.task(challenge_id, column_id)
                    if current_task is not None and str(current_task["status"]) == "running":
                        EventEngine(self.config, store).apply(
                            _event(
                                "task.succeeded",
                                challenge_id,
                                column_id,
                                {"candidate": candidate},
                            )
                        )
                    store.finish_active_solver_sessions(
                        challenge_id,
                        column_id,
                        "cancelled_after_peer_solve",
                        except_session_pk=winning_session_pk,
                    )
                for task in lane_tasks:
                    task.cancel()
                if lane_tasks:
                    await asyncio.gather(*lane_tasks, return_exceptions=True)
                return candidate

            reason = "; ".join(failures) or "all solver sessions stopped"
            with Store(self.config) as store:
                current_task = store.task(challenge_id, column_id)
                if current_task is not None and str(current_task["status"]) == "running":
                    EventEngine(self.config, store).apply(
                        _event("task.failed", challenge_id, column_id, {"reason": reason})
                    )
            raise AutomationError(reason)
        except asyncio.CancelledError:
            for task in lane_tasks:
                task.cancel()
            if lane_tasks:
                await asyncio.gather(*lane_tasks, return_exceptions=True)
            raise

    async def _solve_lane(
        self,
        challenge: dict[str, Any],
        column_id: str,
        lane: int,
        session: Any,
        prompt: str,
        prompt_kind: str,
    ) -> tuple[str, int]:
        challenge_id = int(challenge["id"])
        workspace = prepare_workspace(self.config, challenge, column_id, lane=lane)
        raw_log = self.config.runner_log_dir / f"{challenge_id}-{column_id}-L{lane}.jsonl"
        try:
            while True:
                with Store(self.config) as store:
                    refreshed_challenge = store.challenge(challenge_id)
                if refreshed_challenge is not None:
                    challenge = dict(refreshed_challenge)
                    workspace = prepare_workspace(
                        self.config,
                        challenge,
                        column_id,
                        lane=lane,
                    )
                session_pk = int(session["id"])
                generation = int(session["generation"])
                profile_name = str(session["profile"])
                profile = (
                    self.config.automation.fallback
                    if profile_name == "fallback"
                    else self.config.automation.primary
                )
                family = category_family(str(challenge.get("category") or ""))
                local_stage = family in ("pwn", "web") and profile_name == "primary"

                handoff = load_local_handoff(workspace) if local_stage else None
                if handoff is not None:
                    new_generation = generation + 1
                    with Store(self.config) as store:
                        store.finish_solver_session(session_pk, "handed_off")
                        EventEngine(self.config, store).apply(
                            _event(
                                "task.session",
                                challenge_id,
                                column_id,
                                {"index": new_generation},
                            )
                        )
                        session = self._create_lane_session(
                            store,
                            challenge,
                            column_id,
                            lane,
                            new_generation,
                            "fallback",
                        )
                    self._log_message(
                        challenge_id,
                        column_id,
                        "log.result",
                        f"로컬 PoC 검증 완료; 분석보고서 인계: {handoff.report.name} "
                        f"({len(handoff.artifacts)} artifact)",
                        lane=lane,
                    )
                    prompt_kind = "handoff"
                    prompt = build_solver_prompt(
                        self.config,
                        challenge,
                        column_id,
                        lane,
                        prompt_kind,
                        "fallback",
                    )
                    continue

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
                result = await self._run_backend_turn(
                    workspace,
                    prompt,
                    profile,
                    command_session_id,
                    fork_session,
                    NO_FLAG_REGEX if local_stage else self.config.flag_regex,
                    raw_log,
                    network_access=not local_stage,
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

                if local_stage:
                    save_local_checkpoint(workspace, lane, turn_index, result)

                if result.response:
                    self._log_message(
                        challenge_id,
                        column_id,
                        "log.codex",
                        result.response,
                        lane=lane,
                    )
                if result.error:
                    self._log_message(
                        challenge_id,
                        column_id,
                        "log.result",
                        result.error[-20_000:],
                        "error",
                        lane,
                    )

                if local_stage and load_local_handoff(workspace) is not None:
                    prompt_kind = "handoff-check"
                    prompt = build_solver_prompt(
                        self.config,
                        challenge,
                        column_id,
                        lane,
                        prompt_kind,
                        profile_name,
                    )
                    continue

                if result.candidates and not local_stage:
                    candidate = result.candidates[-1]
                    with Store(self.config) as store:
                        store.finish_solver_session(session_pk, "completed")
                    return candidate, session_pk

                action = solver_action(
                    self.config,
                    str(challenge.get("category") or ""),
                    generation,
                    profile_name,
                    int(session["direct_refusals"]),
                )
                if action == SolverAction.RESTART_SESSION:
                    new_generation = generation + 1
                    with Store(self.config) as store:
                        store.finish_solver_session(session_pk, "restarted")
                        EventEngine(self.config, store).apply(
                            _event(
                                "task.session",
                                challenge_id,
                                column_id,
                                {"index": new_generation},
                            )
                        )
                        session = self._create_lane_session(
                            store,
                            challenge,
                            column_id,
                            lane,
                            new_generation,
                        )
                    prompt_kind = "restart"
                    prompt = build_solver_prompt(
                        self.config,
                        challenge,
                        column_id,
                        lane,
                        prompt_kind,
                        "primary",
                    )
                    continue
                if action == SolverAction.FALLBACK:
                    new_generation = generation + 1
                    parent_id = None
                    promoted_report: Path | None = None
                    if local_stage:
                        promoted_report = promote_partial_analysis(workspace)
                    if family not in ("pwn", "web"):
                        parent_id = result.session_id or codex_session_id
                    with Store(self.config) as store:
                        store.finish_solver_session(session_pk, "switched")
                        EventEngine(self.config, store).apply(
                            _event(
                                "task.session",
                                challenge_id,
                                column_id,
                                {"index": new_generation},
                            )
                        )
                        session = self._create_lane_session(
                            store,
                            challenge,
                            column_id,
                            lane,
                            new_generation,
                            "fallback",
                            parent_codex_session_id=parent_id,
                        )
                    self._log_message(
                        challenge_id,
                        column_id,
                        "log.result",
                        "모델 전환: gpt-5.6-sol / max / fast / daybreak_blue",
                        lane=lane,
                    )
                    if promoted_report is not None:
                        self._log_message(
                            challenge_id,
                            column_id,
                            "log.result",
                            f"부분 분석 체크포인트 승격: {promoted_report.name}",
                            lane=lane,
                        )
                    prompt_kind = "fallback"
                    prompt = build_solver_prompt(
                        self.config,
                        challenge,
                        column_id,
                        lane,
                        prompt_kind,
                        "fallback",
                    )
                    continue
                if result.outcome == TurnOutcome.ERROR:
                    await asyncio.sleep(self.config.automation.retry_seconds)
                prompt_kind = "continue"
                prompt = build_solver_prompt(
                    self.config,
                    challenge,
                    column_id,
                    lane,
                    prompt_kind,
                    profile_name,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            with Store(self.config) as store:
                current = store.solver_session(int(session["id"]))
                if current is not None and str(current["status"]) == "active":
                    store.finish_solver_session(int(session["id"]), "failed", str(exc))
            raise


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
    turn_semaphore = asyncio.Semaphore(parallel)
    solver = ChallengeSolver(
        config,
        backend=backend,
        turn_semaphore=turn_semaphore,
    )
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

            # Queue every challenge immediately. The semaphore limits active
            # Codex turns, so early long-running problems cannot starve later
            # challenges of their required first attempt.
            with Store(config) as store:
                candidates = [*store.resumable_solver_tasks(), *store.queued_solver_tasks()]
            for row in candidates:
                key = (int(row["challenge_id"]), str(row["column_id"]))
                if key in running:
                    continue
                running[key] = asyncio.create_task(solver.solve(*key))
            await asyncio.sleep(min(refresh, 1.0) if running else refresh)
    finally:
        for task in running.values():
            task.cancel()
        if running:
            await asyncio.gather(*running.values(), return_exceptions=True)
    return 0
