from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import requests

from .config import Config
from .store import Store
from .util import atomic_write, parse_time


class CTFdError(RuntimeError):
    pass


@dataclass(frozen=True)
class SyncResult:
    challenges: int
    ranked_challenges: int
    account_id: int | None
    new_challenges: int = 0
    downloaded_files: int = 0
    download_errors: int = 0


class CTFdClient:
    def __init__(self, config: Config):
        if not config.base_url:
            raise CTFdError("This is a local project; CTFd synchronization is not configured")
        self.config = config
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "ctfdash/0.1"})
        if config.token_env:
            token = os.environ.get(config.token_env)
            if not token:
                raise CTFdError(f"Required environment variable {config.token_env} is not set")
            self.session.headers["Authorization"] = f"Token {token}"
        if config.session_file:
            self._load_session(config.session_file)

    def close(self) -> None:
        self.session.close()

    def _load_session(self, path: Path) -> None:
        if not path.is_file():
            raise CTFdError(f"Cookie session file does not exist: {path}")
        if path.stat().st_mode & 0o077:
            raise CTFdError(f"Cookie session file must have mode 0600: {path}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            user_agent = payload.get("user_agent")
            if user_agent:
                self.session.headers["User-Agent"] = str(user_agent)
            cookies = payload.get("cookies") or []
            if isinstance(cookies, dict):
                cookies = [{"name": key, "value": value} for key, value in cookies.items()]
            for cookie in cookies:
                self.session.cookies.set(
                    str(cookie["name"]),
                    str(cookie["value"]),
                    domain=cookie.get("domain"),
                    path=str(cookie.get("path") or "/"),
                )
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise CTFdError(f"Invalid cookie session file: {path}") from exc

    def _request(self, path: str) -> Any:
        url = f"{self.config.base_url}{path}"
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = self.session.get(url, timeout=30)
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt == 0:
                        time.sleep(0.5)
                        continue
                if response.status_code in (401, 403):
                    raise CTFdError(f"CTFd authentication failed with HTTP {response.status_code}")
                if 400 <= response.status_code < 500 and response.status_code != 429:
                    raise CTFdError(f"CTFd request failed with HTTP {response.status_code} for {path}")
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not payload.get("success"):
                    raise CTFdError(f"CTFd API returned an unsuccessful response for {path}")
                return payload.get("data")
            except CTFdError:
                raise
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                if attempt == 0:
                    time.sleep(0.5)
                    continue
        name = type(last_error).__name__ if last_error else "HTTPError"
        raise CTFdError(f"CTFd request failed for {path}: {name}") from last_error

    def own_account_id(self) -> int | None:
        data = self._request("/api/v1/users/me")
        if isinstance(data, dict):
            value = data.get("id")
            if value is None and isinstance(data.get("user"), dict):
                value = data["user"].get("id")
            return int(value) if value is not None else None
        return None

    def challenges(self) -> list[dict[str, Any]]:
        data = self._request("/api/v1/challenges")
        if not isinstance(data, list):
            raise CTFdError("CTFd challenge list has an unexpected shape")
        return [dict(item) for item in data]

    def challenge(self, challenge_id: int) -> dict[str, Any]:
        data = self._request(f"/api/v1/challenges/{challenge_id}")
        if not isinstance(data, dict):
            raise CTFdError(f"Challenge {challenge_id} has an unexpected shape")
        return dict(data)

    def solves(self, challenge_id: int) -> list[dict[str, Any]]:
        data = self._request(f"/api/v1/challenges/{challenge_id}/solves")
        if not isinstance(data, list):
            raise CTFdError(f"Challenge {challenge_id} solves have an unexpected shape")
        return [dict(item) for item in data]

    def download(self, source: str, destination: Path) -> tuple[str, int]:
        absolute = urljoin(f"{self.config.base_url}/", source)
        parsed = urlsplit(absolute)
        base = urlsplit(self.config.base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise CTFdError("CTFd attachment URL is not HTTP(S)")

        same_origin = (parsed.scheme.lower(), parsed.netloc.lower()) == (
            base.scheme.lower(),
            base.netloc.lower(),
        )
        external_session: requests.Session | None = None
        session = self.session
        if not same_origin:
            external_session = requests.Session()
            external_session.headers.update(
                {"User-Agent": self.session.headers.get("User-Agent", "ctfdash/0.1")}
            )
            session = external_session

        safe_source = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        destination.parent.mkdir(parents=True, exist_ok=True)
        last_error: Exception | None = None
        try:
            for attempt in range(2):
                temporary: Path | None = None
                response: requests.Response | None = None
                try:
                    response = session.get(absolute, timeout=(15, 120), stream=True)
                    if response.status_code == 429 or response.status_code >= 500:
                        if attempt == 0:
                            response.close()
                            time.sleep(0.5)
                            continue
                    if response.status_code in (401, 403):
                        raise CTFdError(
                            f"CTFd attachment authentication failed with HTTP "
                            f"{response.status_code} for {safe_source}"
                        )
                    response.raise_for_status()
                    descriptor, temporary_name = tempfile.mkstemp(
                        prefix=f".{destination.name}.", dir=destination.parent
                    )
                    temporary = Path(temporary_name)
                    digest = hashlib.sha256()
                    size = 0
                    with os.fdopen(descriptor, "wb") as handle:
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            if not chunk:
                                continue
                            handle.write(chunk)
                            digest.update(chunk)
                            size += len(chunk)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.chmod(temporary, 0o600)
                    os.replace(temporary, destination)
                    return digest.hexdigest(), size
                except CTFdError:
                    raise
                except (OSError, requests.RequestException) as exc:
                    last_error = exc
                    if attempt == 0:
                        time.sleep(0.5)
                        continue
                finally:
                    if response is not None:
                        response.close()
                    if temporary is not None and temporary.exists():
                        temporary.unlink()
        finally:
            if external_session is not None:
                external_session.close()
        name = type(last_error).__name__ if last_error else "HTTPError"
        raise CTFdError(f"CTFd attachment download failed for {safe_source}: {name}") from last_error


def _field_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2)


def _safe_attachment_name(value: str, fallback: str) -> str:
    name = Path(unquote(value)).name.strip().lstrip(".")
    name = re.sub(r"[^\w .()+\-\[\]]+", "_", name, flags=re.UNICODE).strip()
    if not name or name in (".", ".."):
        name = fallback
    if len(name) > 180:
        suffix = Path(name).suffix[:24]
        name = f"{Path(name).stem[:150]}{suffix}"
    return name


def _attachment_entries(raw_files: Any, base_url: str) -> list[dict[str, str]]:
    if not raw_files:
        return []
    values = raw_files if isinstance(raw_files, list) else [raw_files]
    result: list[dict[str, str]] = []
    used_names: set[str] = set()
    for index, raw in enumerate(values, 1):
        if isinstance(raw, str):
            source = raw
            proposed_name = ""
        elif isinstance(raw, dict):
            source = str(
                raw.get("url")
                or raw.get("path")
                or raw.get("location")
                or raw.get("file")
                or ""
            )
            proposed_name = str(raw.get("name") or raw.get("filename") or raw.get("title") or "")
        else:
            continue
        if not source.strip():
            continue
        absolute = urljoin(f"{base_url}/", source.strip())
        parsed = urlsplit(absolute)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise CTFdError("CTFd attachment URL is not HTTP(S)")
        identity = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        candidate = proposed_name or Path(parsed.path).name
        name = _safe_attachment_name(candidate, f"attachment-{index}")
        if name in used_names:
            digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:8]
            path = Path(name)
            name = f"{path.stem}-{digest}{path.suffix}"
        used_names.add(name)
        result.append({"source": identity, "download_url": absolute, "name": name})
    return result


def _read_manifest(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"version": 1, "files": []}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict) and isinstance(value.get("files"), list):
            return value
    except (json.JSONDecodeError, OSError):
        pass
    return {"version": 1, "files": []}


def _render_challenge_markdown(challenge: dict[str, Any], files: list[dict[str, Any]]) -> str:
    lines = [
        f"# {challenge['name']}",
        "",
        f"- ID: {challenge['id']}",
        f"- Category: {challenge.get('category') or 'uncategorized'}",
        f"- Value: {challenge.get('value') or 0}",
        "",
        "## Description",
        "",
        str(challenge.get("description") or "(no description)"),
    ]
    connection_info = str(challenge.get("connection_info") or "").strip()
    if connection_info:
        lines.extend(("", "## Connection", "", "```text", connection_info, "```"))
    lines.extend(("", "## Attachments", ""))
    if files:
        for item in files:
            path = item.get("path") or item["name"]
            suffix = f" · sha256 `{item['sha256']}`" if item.get("sha256") else " · pending"
            lines.append(f"- `{path}`{suffix}")
    else:
        lines.append("(none)")
    lines.append("")
    return "\n".join(lines)


def sync_challenge_assets(
    config: Config,
    client: CTFdClient,
    challenge: dict[str, Any],
    download_files: bool = True,
) -> tuple[list[dict[str, Any]], int, int, Path]:
    directory = config.challenge_dir / str(int(challenge["id"]))
    files_directory = directory / "files"
    directory.mkdir(parents=True, exist_ok=True)
    files_directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    os.chmod(files_directory, 0o700)
    manifest_path = directory / "manifest.json"
    previous = _read_manifest(manifest_path)
    previous_by_source = {
        str(item.get("source")): item
        for item in previous.get("files", [])
        if isinstance(item, dict) and item.get("source")
    }
    manifest_files: list[dict[str, Any]] = []
    downloaded = 0
    download_errors = 0
    for entry in _attachment_entries(challenge.get("raw_files"), config.base_url):
        old = previous_by_source.get(entry["source"])
        old_relative = str(old.get("path") or "") if old else ""
        old_relative_path = Path(old_relative) if old_relative else None
        if old_relative_path and (old_relative_path.is_absolute() or ".." in old_relative_path.parts):
            old_relative_path = None
        old_path = directory / old_relative_path if old_relative_path else None
        old_size = int(old.get("size", -1)) if old and old.get("size") is not None else -1
        if (
            old
            and old_path is not None
            and old_path.is_file()
            and (old_size < 0 or old_path.stat().st_size == old_size)
        ):
            manifest_files.append(dict(old))
            continue
        relative = Path("files") / entry["name"]
        target = directory / relative
        record: dict[str, Any] = {
            "name": entry["name"],
            "source": entry["source"],
            "path": None,
        }
        if download_files:
            try:
                sha256, size = client.download(entry["download_url"], target)
                record.update({"path": relative.as_posix(), "sha256": sha256, "size": size})
                downloaded += 1
            except CTFdError as exc:
                record.update({"path": None, "error": str(exc)})
                download_errors += 1
        manifest_files.append(record)
    manifest = {"version": 1, "challenge_id": int(challenge["id"]), "files": manifest_files}
    atomic_write(
        manifest_path,
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        0o600,
    )
    atomic_write(
        directory / "CHALLENGE.md",
        _render_challenge_markdown(challenge, manifest_files),
        0o600,
    )
    return manifest_files, downloaded, download_errors, directory


def sync_ctfd(config: Config, store: Store, download_files: bool = True) -> SyncResult:
    client = CTFdClient(config)
    try:
        account_id = client.own_account_id()
        listing = client.challenges()
        known_ids = {
            int(row["id"])
            for row in store.db.execute("SELECT id FROM challenges")
        }
        challenges: list[dict[str, Any]] = []
        ranked: dict[int, list[dict[str, Any]]] = {}
        downloaded_files = 0
        download_errors = 0
        for summary in listing:
            challenge_id = int(summary["id"])
            detail = client.challenge(challenge_id)
            challenge = {
                "id": challenge_id,
                "name": detail.get("name", summary.get("name", challenge_id)),
                "category": detail.get("category", summary.get("category", "")),
                "value": detail.get("value", summary.get("value", 0)),
                "description": _field_text(detail.get("description")),
                "connection_info": _field_text(
                    detail.get("connection_info", detail.get("connectionInfo"))
                ),
                "raw_files": detail.get("files", summary.get("files", [])),
            }
            files, downloaded, errors, directory = sync_challenge_assets(
                config,
                client,
                challenge,
                download_files=download_files,
            )
            challenge.update({"files": files, "directory": str(directory)})
            challenges.append(challenge)
            downloaded_files += downloaded
            download_errors += errors
            normalized: list[tuple[Any, int | None, str]] = []
            for raw in client.solves(challenge_id):
                raw_account = raw.get("account_id")
                solve_account = int(raw_account) if raw_account is not None else None
                if account_id is not None and solve_account == account_id:
                    continue
                solved_at = parse_time(str(raw.get("date") or raw.get("solved_at")))
                team_name = str(
                    raw.get("name")
                    or raw.get("team_name")
                    or raw.get("account_name")
                    or solve_account
                    or "unknown"
                )
                normalized.append((solved_at, solve_account, team_name))
            normalized.sort(key=lambda item: item[0])
            ranked[challenge_id] = [
                {
                    "rank": rank,
                    "account_id": solve_account,
                    "team_name": team_name,
                    "solved_at": solved_at.isoformat(timespec="milliseconds"),
                    "elapsed_seconds": max(0.0, (solved_at - config.start).total_seconds()),
                }
                for rank, (solved_at, solve_account, team_name) in enumerate(normalized[:3], 1)
            ]
        store.replace_sync(challenges, ranked, account_id)
        return SyncResult(
            challenges=len(challenges),
            ranked_challenges=sum(bool(values) for values in ranked.values()),
            account_id=account_id,
            new_challenges=len({int(item["id"]) for item in challenges} - known_ids),
            downloaded_files=downloaded_files,
            download_errors=download_errors,
        )
    finally:
        client.close()

