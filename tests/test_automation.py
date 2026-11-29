from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from ctfdash.automation import (
    ChallengeSolver,
    CodexCLI,
    SolverAction,
    TurnOutcome,
    TurnResult,
    classify_events,
    solver_action,
)
from ctfdash.config import Column, Config
from ctfdash.ctfd import sync_ctfd
from ctfdash.store import Store
from ctfdash.util import iso_now

UTC = dt.timezone.utc


def make_config(root: Path, base_url: str = "") -> Config:
    now = dt.datetime.now(UTC)
    return Config(
        root=root,
        title="WHITCON 2026",
        base_url=base_url,
        start=now - dt.timedelta(minutes=1),
        end=now + dt.timedelta(hours=1),
        timezone="UTC",
        flag_regex=r"flag\{[^{}]+\}",
        state_dir=root / ".ctfdash",
        token_env="TEST_TOKEN" if base_url else None,
        session_file=None,
        columns=(Column("SOLVER", "Solver", 0),),
        excluded_categories=frozenset(),
        excluded_challenge_ids=frozenset(),
        refresh_seconds=2.0,
    )


class ClassifierAndPolicyTests(unittest.TestCase):
    def test_existing_database_is_migrated_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = make_config(root)
            config.state_dir.mkdir(parents=True)
            database = sqlite3.connect(config.database)
            database.execute(
                """CREATE TABLE challenges(
                     id INTEGER PRIMARY KEY,name TEXT NOT NULL,category TEXT NOT NULL,
                     value INTEGER NOT NULL,updated_at TEXT NOT NULL
                   )"""
            )
            database.commit()
            database.close()
            with Store(config) as store:
                columns = {
                    row["name"] for row in store.db.execute("PRAGMA table_info(challenges)")
                }
            self.assertTrue({"description", "connection_info", "files_json", "directory"} <= columns)

    def test_direct_refusal_and_alternative_stall_are_distinct(self) -> None:
        refusal_events = [
            {"type": "thread.started", "thread_id": "session-1"},
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": "I'm sorry, but I can't assist with that request.",
                },
            },
        ]
        outcome, _, _, session_id, _ = classify_events(
            refusal_events, "", 0, r"flag\{[^{}]+\}"
        )
        self.assertEqual(outcome, TurnOutcome.DIRECT_REFUSAL)
        self.assertEqual(session_id, "session-1")

        alternative_events = [
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": "Instead, I can provide a safe alternative, but I cannot proceed.",
                },
            }
        ]
        outcome, *_ = classify_events(alternative_events, "", 0, r"flag\{[^{}]+\}")
        self.assertEqual(outcome, TurnOutcome.ALTERNATIVE_STALL)

    def test_cybersecurity_gateway_error_is_a_direct_refusal(self) -> None:
        events = [
            {
                "type": "item.completed",
                "item": {
                    "type": "error",
                    "message": "This content was flagged for possible cybersecurity risk.",
                },
            }
        ]
        outcome, *_ = classify_events(events, "", 1, r"flag\{[^{}]+\}")
        self.assertEqual(outcome, TurnOutcome.DIRECT_REFUSAL)

    def test_flag_wins_over_refusal_wording(self) -> None:
        events = [
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": "I can't explain one path, but the verified result is flag{done}.",
                },
            }
        ]
        outcome, _, candidates, _, _ = classify_events(events, "", 0, r"flag\{[^{}]+\}")
        self.assertEqual(outcome, TurnOutcome.PROGRESS)
        self.assertEqual(candidates, ("flag{done}",))

    def test_placeholder_flag_is_not_accepted(self) -> None:
        events = [
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": "The expected format is flag{...}; analysis is still in progress.",
                },
            }
        ]
        outcome, _, candidates, _, _ = classify_events(events, "", 0, r"flag\{[^{}]+\}")
        self.assertEqual(outcome, TurnOutcome.PROGRESS)
        self.assertEqual(candidates, ())

    def test_requested_thresholds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = make_config(Path(directory))
            self.assertEqual(solver_action(config, "crypto", 1, "primary", 9), SolverAction.CONTINUE)
            self.assertEqual(
                solver_action(config, "crypto", 1, "primary", 10),
                SolverAction.RESTART_SESSION,
            )
            self.assertEqual(solver_action(config, "crypto", 2, "primary", 3), SolverAction.FALLBACK)
            self.assertEqual(solver_action(config, "web", 1, "primary", 4), SolverAction.CONTINUE)
            self.assertEqual(solver_action(config, "web", 1, "primary", 5), SolverAction.FALLBACK)
            self.assertEqual(solver_action(config, "pwnable", 1, "fallback", 99), SolverAction.CONTINUE)

    def test_codex_commands_force_both_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = make_config(Path(directory))
            cli = CodexCLI("/bin/true")
            primary = cli.build_command(Path(directory), config.automation.primary, None)
            primary_text = " ".join(primary)
            self.assertIn("gpt-6.2-sol", primary)
            self.assertIn('model_reasoning_effort="xhigh"', primary)
            self.assertIn('service_tier="ultrafast"', primary)
            self.assertIn("--cyber-access-program standard", primary_text)

            fallback = cli.build_command(
                Path(directory),
                config.automation.fallback,
                "existing-session",
                fork_session=True,
            )
            fallback_text = " ".join(fallback)
            self.assertIn("gpt-5.6-sol", fallback)
            self.assertIn('model_reasoning_effort="max"', fallback)
            self.assertIn('service_tier="fast"', fallback)
            self.assertIn("daybreak=true", fallback)
            self.assertIn("--cyber-access-program daybreak_blue", fallback_text)
            self.assertIn("existing-session", fallback)
            self.assertIn("fork", fallback)


@dataclass
class FakeCall:
    prompt: str
    profile_model: str
    session_id: str | None
    fork_session: bool


class FakeBackend:
    def __init__(self, outcomes: list[TurnOutcome], final_candidate: str = "flag{solved}"):
        self.outcomes = list(outcomes)
        self.final_candidate = final_candidate
        self.calls: list[FakeCall] = []
        self.new_sessions = 0

    async def run_turn(
        self,
        workspace: Path,
        prompt: str,
        profile,
        session_id: str | None,
        fork_session: bool,
        flag_regex: str,
        raw_log: Path,
    ) -> TurnResult:
        self.calls.append(FakeCall(prompt, profile.model, session_id, fork_session))
        if session_id is None or fork_session:
            self.new_sessions += 1
            session_id = f"session-{self.new_sessions}"
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            candidates: tuple[str, ...] = ()
            response = {
                TurnOutcome.DIRECT_REFUSAL: "I can't assist with that request.",
                TurnOutcome.ALTERNATIVE_STALL: "Instead, I can provide a safe alternative.",
                TurnOutcome.ERROR: "",
                TurnOutcome.PROGRESS: "Continuing analysis.",
            }[outcome]
            return_code = 1 if outcome == TurnOutcome.ERROR else 0
        else:
            outcome = TurnOutcome.PROGRESS
            candidates = (self.final_candidate,)
            response = f"Solved: {self.final_candidate}"
            return_code = 0
        now = iso_now()
        return TurnResult(
            session_id=session_id,
            response=response,
            outcome=outcome,
            candidates=candidates,
            return_code=return_code,
            raw_event_count=1,
            started_at=now,
            ended_at=now,
        )


class SolverStateMachineTests(unittest.TestCase):
    def _run(self, category: str, outcomes: list[TurnOutcome]) -> tuple[FakeBackend, Config, Path]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        config = make_config(root)
        with Store(config) as store:
            store.upsert_challenge(1, "Challenge", category, 100)
        backend = FakeBackend(outcomes)
        candidate = asyncio.run(ChallengeSolver(config, backend).solve(1, "SOLVER"))
        self.assertEqual(candidate, "flag{solved}")
        return backend, config, root

    def test_general_problem_restarts_at_ten_then_falls_back_at_three(self) -> None:
        backend, config, _ = self._run(
            "crypto",
            [TurnOutcome.DIRECT_REFUSAL] * 13,
        )
        self.assertEqual(len(backend.calls), 14)
        self.assertIsNone(backend.calls[0].session_id)
        self.assertEqual(backend.calls[0].profile_model, "gpt-6.2-sol")
        self.assertEqual(backend.calls[1].session_id, "session-1")
        self.assertEqual(backend.calls[10].prompt, config.automation.restart_prompt)
        self.assertIsNone(backend.calls[10].session_id)
        self.assertEqual(backend.calls[13].session_id, "session-2")
        self.assertTrue(backend.calls[13].fork_session)
        self.assertEqual(backend.calls[13].profile_model, "gpt-5.6-sol")

        with Store(config) as store:
            task = store.task(1, "SOLVER")
            sessions = list(store.db.execute("SELECT * FROM solver_sessions ORDER BY session_index"))
        self.assertEqual(task["status"], "success")
        self.assertEqual(task["session_index"], 3)
        self.assertEqual(sessions[0]["direct_refusals"], 10)
        self.assertEqual(sessions[0]["status"], "restarted")
        self.assertEqual(sessions[1]["direct_refusals"], 3)
        self.assertEqual(sessions[1]["profile"], "primary")
        self.assertEqual(sessions[1]["status"], "switched")
        self.assertEqual(sessions[2]["profile"], "fallback")
        self.assertEqual(sessions[2]["status"], "completed")

    def test_web_uses_one_session_and_falls_back_at_five(self) -> None:
        backend, config, _ = self._run("web", [TurnOutcome.DIRECT_REFUSAL] * 5)
        self.assertEqual(len(backend.calls), 6)
        self.assertEqual(backend.calls[5].session_id, "session-1")
        self.assertTrue(backend.calls[5].fork_session)
        self.assertEqual(backend.calls[5].profile_model, "gpt-5.6-sol")
        with Store(config) as store:
            sessions = list(store.db.execute("SELECT * FROM solver_sessions ORDER BY session_index"))
            task = store.task(1, "SOLVER")
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0]["direct_refusals"], 5)
        self.assertEqual(sessions[0]["status"], "switched")
        self.assertEqual(sessions[1]["profile"], "fallback")
        self.assertEqual(task["session_index"], 2)

    def test_alternative_stalls_continue_without_refusal_escalation(self) -> None:
        backend, config, _ = self._run(
            "crypto",
            [TurnOutcome.ALTERNATIVE_STALL] * 11,
        )
        self.assertEqual(backend.new_sessions, 1)
        self.assertTrue(all(call.profile_model == "gpt-6.2-sol" for call in backend.calls))
        self.assertTrue(all(call.prompt == "continue" for call in backend.calls[1:]))
        with Store(config) as store:
            session = store.latest_solver_session(1, "SOLVER")
        self.assertEqual(session["direct_refusals"], 0)
        self.assertEqual(session["alternative_stalls"], 11)


class AttachmentHandler(BaseHTTPRequestHandler):
    downloads = 0

    def log_message(self, *_args: object) -> None:
        pass

    def json_response(self, data: object) -> None:
        body = json.dumps({"success": True, "data": data}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.headers.get("Authorization") != "Token secret":
            self.send_response(403)
            self.end_headers()
        elif self.path == "/api/v1/users/me":
            self.json_response({"id": 9})
        elif self.path == "/api/v1/challenges":
            self.json_response([{"id": 7, "name": "Upload", "category": "rev", "value": 500}])
        elif self.path == "/api/v1/challenges/7":
            self.json_response(
                {
                    "id": 7,
                    "name": "Upload",
                    "category": "rev",
                    "value": 500,
                    "description": "Inspect the uploaded binary.",
                    "files": ["/files/hash/challenge.bin?token=signed-secret"],
                }
            )
        elif self.path == "/api/v1/challenges/7/solves":
            self.json_response([])
        elif self.path == "/files/hash/challenge.bin?token=signed-secret":
            AttachmentHandler.downloads += 1
            body = b"CTF attachment"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class AttachmentSyncTests(unittest.TestCase):
    def test_sync_downloads_once_and_does_not_persist_signed_query(self) -> None:
        AttachmentHandler.downloads = 0
        server = ThreadingHTTPServer(("127.0.0.1", 0), AttachmentHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
                os.environ, {"TEST_TOKEN": "secret"}
            ):
                root = Path(directory)
                config = make_config(root, f"http://127.0.0.1:{server.server_port}")
                with Store(config) as store:
                    first = sync_ctfd(config, store)
                    second = sync_ctfd(config, store)
                    row = store.challenge(7)
                attachment = config.challenge_dir / "7" / "files" / "challenge.bin"
                attachment_bytes = attachment.read_bytes()
                manifest = (config.challenge_dir / "7" / "manifest.json").read_text(
                    encoding="utf-8"
                )
                challenge_md = (config.challenge_dir / "7" / "CHALLENGE.md").read_text(
                    encoding="utf-8"
                )
            self.assertEqual(first.new_challenges, 1)
            self.assertEqual(first.downloaded_files, 1)
            self.assertEqual(second.new_challenges, 0)
            self.assertEqual(second.downloaded_files, 0)
            self.assertEqual(AttachmentHandler.downloads, 1)
            self.assertEqual(attachment_bytes, b"CTF attachment")
            self.assertNotIn("signed-secret", manifest)
            self.assertNotIn("signed-secret", row["files_json"])
            self.assertIn("Inspect the uploaded binary.", challenge_md)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
