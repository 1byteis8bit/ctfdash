from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from .config import Config, ModelProfile
from .util import iso_now, json_dumps, parse_time


class StoreError(RuntimeError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS challenges (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  category TEXT NOT NULL DEFAULT '',
  value INTEGER NOT NULL DEFAULT 0,
  description TEXT NOT NULL DEFAULT '',
  connection_info TEXT NOT NULL DEFAULT '',
  files_json TEXT NOT NULL DEFAULT '[]',
  directory TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
  challenge_id INTEGER NOT NULL,
  column_id TEXT NOT NULL,
  status TEXT NOT NULL,
  queued_at TEXT,
  started_at TEXT,
  ended_at TEXT,
  solve_seconds REAL,
  failure_reason TEXT,
  session_index INTEGER NOT NULL DEFAULT 0,
  candidate TEXT,
  PRIMARY KEY(challenge_id, column_id),
  FOREIGN KEY(challenge_id) REFERENCES challenges(id)
);
CREATE TABLE IF NOT EXISTS events (
  event_id TEXT PRIMARY KEY,
  event_type TEXT NOT NULL,
  occurred_at TEXT NOT NULL,
  challenge_id INTEGER NOT NULL,
  column_id TEXT NOT NULL,
  payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidates (
  event_id TEXT PRIMARY KEY,
  challenge_id INTEGER NOT NULL,
  column_id TEXT NOT NULL,
  candidate TEXT NOT NULL,
  detected_at TEXT NOT NULL,
  verdict TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS first_solves (
  challenge_id INTEGER NOT NULL,
  rank INTEGER NOT NULL,
  account_id INTEGER,
  team_name TEXT NOT NULL,
  solved_at TEXT NOT NULL,
  elapsed_seconds REAL NOT NULL,
  fetched_at TEXT NOT NULL,
  PRIMARY KEY(challenge_id, rank)
);
CREATE TABLE IF NOT EXISTS solver_sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  challenge_id INTEGER NOT NULL,
  column_id TEXT NOT NULL,
  session_index INTEGER NOT NULL,
  lane INTEGER NOT NULL DEFAULT 1,
  generation INTEGER NOT NULL DEFAULT 1,
  strategy TEXT NOT NULL DEFAULT '',
  codex_session_id TEXT,
  parent_codex_session_id TEXT,
  profile TEXT NOT NULL,
  model TEXT NOT NULL,
  reasoning_effort TEXT NOT NULL,
  service_tier TEXT NOT NULL,
  daybreak INTEGER NOT NULL DEFAULT 0,
  cyber_access_program TEXT NOT NULL DEFAULT 'standard',
  direct_refusals INTEGER NOT NULL DEFAULT 0,
  alternative_stalls INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active',
  started_at TEXT NOT NULL,
  ended_at TEXT,
  last_error TEXT,
  UNIQUE(challenge_id, column_id, session_index),
  FOREIGN KEY(challenge_id) REFERENCES challenges(id)
);
CREATE TABLE IF NOT EXISTS solver_turns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_pk INTEGER NOT NULL,
  turn_index INTEGER NOT NULL,
  prompt_kind TEXT NOT NULL,
  outcome TEXT NOT NULL,
  profile TEXT NOT NULL,
  response TEXT NOT NULL DEFAULT '',
  return_code INTEGER NOT NULL DEFAULT 0,
  raw_event_count INTEGER NOT NULL DEFAULT 0,
  started_at TEXT NOT NULL,
  ended_at TEXT NOT NULL,
  UNIQUE(session_pk, turn_index),
  FOREIGN KEY(session_pk) REFERENCES solver_sessions(id)
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_candidates_unresolved ON candidates(verdict, detected_at);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(challenge_id, column_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_solver_sessions_task
  ON solver_sessions(challenge_id, column_id, session_index);
CREATE INDEX IF NOT EXISTS idx_solver_sessions_status ON solver_sessions(status);
"""


class Store:
    def __init__(self, config: Config):
        self.config = config
        config.state_dir.mkdir(parents=True, exist_ok=True)
        config.log_dir.mkdir(parents=True, exist_ok=True)
        config.challenge_dir.mkdir(parents=True, exist_ok=True)
        config.workspace_dir.mkdir(parents=True, exist_ok=True)
        config.runner_log_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(config.state_dir, 0o700)
        os.chmod(config.log_dir, 0o700)
        os.chmod(config.challenge_dir, 0o700)
        os.chmod(config.workspace_dir, 0o700)
        os.chmod(config.runner_log_dir, 0o700)
        self.db = sqlite3.connect(config.database, timeout=5.0)
        os.chmod(config.database, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        self._migrate_schema()
        self.db.commit()

    def _migrate_schema(self) -> None:
        challenge_columns = {
            str(row["name"])
            for row in self.db.execute("PRAGMA table_info(challenges)")
        }
        additions = {
            "description": "TEXT NOT NULL DEFAULT ''",
            "connection_info": "TEXT NOT NULL DEFAULT ''",
            "files_json": "TEXT NOT NULL DEFAULT '[]'",
            "directory": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in challenge_columns:
                self.db.execute(f"ALTER TABLE challenges ADD COLUMN {name} {declaration}")
        session_columns = {
            str(row["name"])
            for row in self.db.execute("PRAGMA table_info(solver_sessions)")
        }
        session_additions = {
            "parent_codex_session_id": "TEXT",
            "lane": "INTEGER NOT NULL DEFAULT 1",
            "generation": "INTEGER NOT NULL DEFAULT 1",
            "strategy": "TEXT NOT NULL DEFAULT ''",
        }
        generation_added = "generation" not in session_columns
        for name, declaration in session_additions.items():
            if name not in session_columns:
                self.db.execute(
                    f"ALTER TABLE solver_sessions ADD COLUMN {name} {declaration}"
                )
        if generation_added:
            self.db.execute("UPDATE solver_sessions SET generation=session_index")
        # Historical configuration exclusions are display-only now: every
        # challenge must receive a solver attempt.
        self.db.execute(
            """UPDATE tasks SET status='queued',failure_reason=NULL,ended_at=NULL
               WHERE status='excluded' AND failure_reason='configured_exclusion'"""
        )

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def set_meta(self, key: str, value: Any) -> None:
        self.db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json_dumps(value)),
        )
        self.db.commit()

    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def replace_sync(
        self,
        challenges: list[dict[str, Any]],
        first_solves: dict[int, list[dict[str, Any]]],
        account_id: int | None,
    ) -> None:
        fetched_at = iso_now()
        valid_columns = tuple(column.id for column in self.config.columns)
        with self.db:
            for challenge in challenges:
                challenge_id = int(challenge["id"])
                category = str(challenge.get("category") or "")
                self.db.execute(
                    """INSERT INTO challenges(
                         id,name,category,value,description,connection_info,
                         files_json,directory,updated_at
                       ) VALUES(?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                       category=excluded.category,value=excluded.value,
                       description=excluded.description,
                       connection_info=excluded.connection_info,
                       files_json=excluded.files_json,directory=excluded.directory,
                       updated_at=excluded.updated_at""",
                    (
                        challenge_id,
                        str(challenge.get("name") or challenge_id),
                        category,
                        int(challenge.get("value") or 0),
                        str(challenge.get("description") or ""),
                        str(challenge.get("connection_info") or ""),
                        json_dumps(challenge.get("files") or []),
                        str(challenge.get("directory") or "") or None,
                        fetched_at,
                    ),
                )
                for column_id in valid_columns:
                    self.db.execute(
                        """INSERT OR IGNORE INTO tasks(
                           challenge_id,column_id,status,queued_at,failure_reason
                           ) VALUES(?,?,?,?,?)""",
                        (challenge_id, column_id, "queued", fetched_at, None),
                    )
                    self.db.execute(
                        """UPDATE tasks SET status='queued',failure_reason=NULL
                           WHERE challenge_id=? AND column_id=? AND status='excluded'
                           AND failure_reason='configured_exclusion'""",
                        (challenge_id, column_id),
                    )
                self.db.execute("DELETE FROM first_solves WHERE challenge_id=?", (challenge_id,))
                for solve in first_solves.get(challenge_id, []):
                    self.db.execute(
                        """INSERT INTO first_solves(
                           challenge_id,rank,account_id,team_name,solved_at,elapsed_seconds,fetched_at
                           ) VALUES(?,?,?,?,?,?,?)""",
                        (
                            challenge_id,
                            int(solve["rank"]),
                            solve.get("account_id"),
                            str(solve["team_name"]),
                            str(solve["solved_at"]),
                            float(solve["elapsed_seconds"]),
                            fetched_at,
                        ),
                    )
            self.db.execute(
                "INSERT INTO meta(key,value) VALUES('last_sync_at',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json_dumps(fetched_at),),
            )
            self.db.execute(
                "INSERT INTO meta(key,value) VALUES('own_account_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json_dumps(account_id),),
            )

    def upsert_challenge(self, challenge_id: int, name: str, category: str, value: int) -> None:
        """Add or update one challenge without resetting existing task state."""
        if challenge_id < 1:
            raise StoreError("challenge ID must be a positive integer")
        if not name.strip():
            raise StoreError("challenge name must not be empty")
        updated_at = iso_now()
        with self.db:
            self.db.execute(
                """INSERT INTO challenges(id,name,category,value,updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                   category=excluded.category,value=excluded.value,updated_at=excluded.updated_at""",
                (challenge_id, name.strip(), category.strip(), value, updated_at),
            )
            for column in self.config.columns:
                self.db.execute(
                    """INSERT OR IGNORE INTO tasks(
                       challenge_id,column_id,status,queued_at,failure_reason
                       ) VALUES(?,?,?,?,?)""",
                    (challenge_id, column.id, "queued", updated_at, None),
                )

    def challenge_exists(self, challenge_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM challenges WHERE id=?", (challenge_id,)).fetchone() is not None

    def task(self, challenge_id: int, column_id: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM tasks WHERE challenge_id=? AND column_id=?",
            (challenge_id, column_id),
        ).fetchone()

    def challenge(self, challenge_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM challenges WHERE id=?", (challenge_id,)).fetchone()

    def queued_solver_tasks(self) -> list[sqlite3.Row]:
        return list(
            self.db.execute(
                """SELECT t.*,c.name,c.category,c.value,c.description,
                          c.connection_info,c.files_json,c.directory
                   FROM tasks t JOIN challenges c ON c.id=t.challenge_id
                   WHERE t.status='queued'
                   ORDER BY t.challenge_id,t.column_id"""
            )
        )

    def resumable_solver_tasks(self) -> list[sqlite3.Row]:
        return list(
            self.db.execute(
                """SELECT t.*,c.name,c.category,c.value,c.description,
                          c.connection_info,c.files_json,c.directory
                   FROM tasks t JOIN challenges c ON c.id=t.challenge_id
                   WHERE t.status='running' AND EXISTS (
                     SELECT 1 FROM solver_sessions s
                     WHERE s.challenge_id=t.challenge_id
                       AND s.column_id=t.column_id AND s.status='active'
                   )
                   ORDER BY t.challenge_id,t.column_id"""
            )
        )

    def start_solver_session(
        self,
        challenge_id: int,
        column_id: str,
        session_index: int | None,
        profile_name: str,
        profile: ModelProfile,
        parent_codex_session_id: str | None = None,
        *,
        lane: int = 1,
        generation: int | None = None,
        strategy: str = "",
    ) -> sqlite3.Row:
        started_at = iso_now()
        try:
            self.db.execute("BEGIN IMMEDIATE")
            if session_index is None:
                index_row = self.db.execute(
                    """SELECT COALESCE(MAX(session_index),0)+1 AS value
                       FROM solver_sessions WHERE challenge_id=? AND column_id=?""",
                    (challenge_id, column_id),
                ).fetchone()
                session_index = int(index_row["value"])
            if generation is None:
                generation = session_index
            cursor = self.db.execute(
                """INSERT INTO solver_sessions(
                     challenge_id,column_id,session_index,lane,generation,strategy,
                     parent_codex_session_id,profile,model,reasoning_effort,service_tier,
                     daybreak,cyber_access_program,started_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    challenge_id,
                    column_id,
                    session_index,
                    lane,
                    generation,
                    strategy,
                    parent_codex_session_id,
                    profile_name,
                    profile.model,
                    profile.reasoning_effort,
                    profile.service_tier,
                    int(profile.daybreak),
                    profile.cyber_access_program,
                    started_at,
                ),
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        row = self.solver_session(int(cursor.lastrowid))
        assert row is not None
        return row

    def solver_session(self, session_pk: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM solver_sessions WHERE id=?", (session_pk,)
        ).fetchone()

    def latest_solver_session(
        self,
        challenge_id: int,
        column_id: str,
        lane: int | None = None,
    ) -> sqlite3.Row | None:
        parameters: tuple[Any, ...] = (challenge_id, column_id)
        lane_clause = ""
        if lane is not None:
            lane_clause = " AND lane=?"
            parameters = (*parameters, lane)
        return self.db.execute(
            f"""SELECT * FROM solver_sessions
                WHERE challenge_id=? AND column_id=?{lane_clause}
                ORDER BY generation DESC,session_index DESC,id DESC LIMIT 1""",
            parameters,
        ).fetchone()

    def active_solver_sessions(self, challenge_id: int, column_id: str) -> list[sqlite3.Row]:
        return list(
            self.db.execute(
                """SELECT * FROM solver_sessions
                   WHERE challenge_id=? AND column_id=? AND status='active'
                   ORDER BY lane,generation DESC,session_index DESC""",
                (challenge_id, column_id),
            )
        )

    def set_codex_session_id(self, session_pk: int, codex_session_id: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE solver_sessions SET codex_session_id=? WHERE id=?",
                (codex_session_id, session_pk),
            )

    def next_solver_turn_index(self, session_pk: int) -> int:
        row = self.db.execute(
            "SELECT COALESCE(MAX(turn_index),0)+1 AS value FROM solver_turns WHERE session_pk=?",
            (session_pk,),
        ).fetchone()
        return int(row["value"])

    def record_solver_turn(
        self,
        session_pk: int,
        turn_index: int,
        prompt_kind: str,
        outcome: str,
        profile_name: str,
        response: str,
        return_code: int,
        raw_event_count: int,
        started_at: str,
        ended_at: str,
    ) -> sqlite3.Row:
        with self.db:
            cursor = self.db.execute(
                """INSERT OR IGNORE INTO solver_turns(
                     session_pk,turn_index,prompt_kind,outcome,profile,response,
                     return_code,raw_event_count,started_at,ended_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    session_pk,
                    turn_index,
                    prompt_kind,
                    outcome,
                    profile_name,
                    response,
                    return_code,
                    raw_event_count,
                    started_at,
                    ended_at,
                ),
            )
            if cursor.rowcount and outcome == "direct_refusal":
                self.db.execute(
                    "UPDATE solver_sessions SET direct_refusals=direct_refusals+1 WHERE id=?",
                    (session_pk,),
                )
            elif cursor.rowcount and outcome == "alternative_stall":
                self.db.execute(
                    "UPDATE solver_sessions SET alternative_stalls=alternative_stalls+1 WHERE id=?",
                    (session_pk,),
                )
        row = self.solver_session(session_pk)
        assert row is not None
        return row

    def finish_solver_session(self, session_pk: int, status: str, error: str | None = None) -> None:
        with self.db:
            self.db.execute(
                """UPDATE solver_sessions SET status=?,ended_at=?,last_error=? WHERE id=?""",
                (status, iso_now(), error, session_pk),
            )

    def finish_active_solver_sessions(
        self,
        challenge_id: int,
        column_id: str,
        status: str,
        except_session_pk: int | None = None,
    ) -> None:
        parameters: list[Any] = [status, iso_now(), challenge_id, column_id]
        exception_clause = ""
        if except_session_pk is not None:
            exception_clause = " AND id<>?"
            parameters.append(except_session_pk)
        with self.db:
            self.db.execute(
                f"""UPDATE solver_sessions SET status=?,ended_at=?
                    WHERE challenge_id=? AND column_id=? AND status='active'{exception_clause}""",
                tuple(parameters),
            )

    def insert_event(
        self,
        event_id: str,
        event_type: str,
        occurred_at: str,
        challenge_id: int,
        column_id: str,
        payload: dict[str, Any],
    ) -> bool:
        cursor = self.db.execute(
            """INSERT OR IGNORE INTO events(
               event_id,event_type,occurred_at,challenge_id,column_id,payload_json
               ) VALUES(?,?,?,?,?,?)""",
            (event_id, event_type, occurred_at, challenge_id, column_id, json_dumps(payload)),
        )
        return bool(cursor.rowcount)

    def status_payload(self) -> dict[str, Any]:
        now = iso_now()
        challenges = [dict(row) for row in self.db.execute("SELECT * FROM challenges ORDER BY id")]
        tasks = [
            dict(row)
            for row in self.db.execute(
                """SELECT t.*,
                          s.profile AS solver_profile,
                          s.model AS solver_model,
                          s.reasoning_effort AS solver_reasoning_effort,
                          s.service_tier AS solver_service_tier,
                          s.daybreak AS solver_daybreak,
                          s.direct_refusals,
                          s.alternative_stalls,
                          s.codex_session_id,
                          s.lane AS solver_lane,
                          s.generation AS solver_generation,
                          s.strategy AS solver_strategy,
                          (SELECT COUNT(*) FROM solver_sessions active
                           WHERE active.challenge_id=t.challenge_id
                             AND active.column_id=t.column_id
                             AND active.status='active') AS active_solver_sessions
                   FROM tasks t
                   LEFT JOIN solver_sessions s ON s.id=(
                     SELECT latest.id FROM solver_sessions latest
                     WHERE latest.challenge_id=t.challenge_id
                       AND latest.column_id=t.column_id
                     ORDER BY latest.session_index DESC,latest.id DESC LIMIT 1
                   )
                   ORDER BY t.challenge_id,t.column_id"""
            )
        ]
        top1 = {
            int(row["challenge_id"]): dict(row)
            for row in self.db.execute("SELECT * FROM first_solves WHERE rank=1")
        }
        unresolved = [
            dict(row)
            for row in self.db.execute(
                """SELECT ca.*,ch.name AS challenge FROM candidates ca
                   JOIN challenges ch ON ch.id=ca.challenge_id
                   WHERE ca.verdict='pending' OR ca.verdict LIKE 'submit_error%'
                   ORDER BY ca.detected_at DESC"""
            )
        ]
        newest: dict[tuple[int, str], dict[str, Any]] = {}
        for candidate in unresolved:
            newest.setdefault(
                (int(candidate["challenge_id"]), str(candidate["column_id"])), candidate
            )
        return {
            "ok": True,
            "now": now,
            "title": self.config.title,
            "contest_start": self.config.start.isoformat(),
            "contest_end": self.config.end.isoformat(),
            "columns": [column.__dict__ for column in self.config.columns],
            "excluded_categories": sorted(self.config.excluded_categories),
            "excluded_challenge_ids": sorted(self.config.excluded_challenge_ids),
            "last_sync_at": self.get_meta("last_sync_at"),
            "challenges": challenges,
            "tasks": tasks,
            "top1": top1,
            "submission_fallbacks": list(newest.values()),
        }


def ensure_started_before(started_at: str, ended_at: str) -> float:
    duration = (parse_time(ended_at) - parse_time(started_at)).total_seconds()
    if duration < 0:
        raise StoreError("event time is earlier than task start")
    return duration

