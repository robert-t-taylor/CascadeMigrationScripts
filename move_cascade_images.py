import csv
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

PROJECT_DIR = Path(__file__).resolve().parent


def load_dotenv(env_path: Path = PROJECT_DIR / ".env") -> None:
    """Load KEY=VALUE pairs from .env without overriding explicit shell variables."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


# Load .env before reading module-level environment variables.
load_dotenv()


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def require_env(name: str, *, default: str | None = None) -> str:
    raw = os.environ.get(name)
    if raw is not None and raw.strip():
        return raw.strip()
    if default is not None:
        return default
    raise RuntimeError(f"Missing required environment variable: {name} (check .env or shell)")


# ==============================================================================
# CONFIGURATION
# ==============================================================================
CASCADE_URL = require_env("CASCADE_URL").rstrip("/")  # include tenant base
API_KEY = require_env("CASCADE_API_KEY")  # from your CMS profile > API Key
SITE_NAME = require_env("CASCADE_SITE_NAME")

# Paths relative to site root (no leading or trailing slashes)
SOURCE_FOLDER_PATH = os.environ.get("CASCADE_SOURCE_FOLDER_PATH", "_assets/images/test")
DEST_FOLDER_PATH = os.environ.get("CASCADE_DEST_FOLDER_PATH", "_assets/images/static")

# Optional external URL prefix for hardcoded/Velocity replacements
LIVE_SITE_DOMAIN: str | None = os.environ.get("CASCADE_LIVE_SITE_DOMAIN", "https://yourdomain.com")

# Safety toggles: False executes live moves, edits, and publishes
DRY_RUN = env_bool("CASCADE_DRY_RUN", True)
SMOKE_TEST_ONLY = env_bool("CASCADE_SMOKE_TEST_ONLY", True)

# Networking & retry settings
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 30.0
MAX_RETRIES = 4
BASE_BACKOFF_SECONDS = 1.0
REQUEST_DELAY_SECONDS = 0.2

# Audit/manifest output directory
LOG_DIR = Path(os.environ.get("CASCADE_LOG_DIR", str(PROJECT_DIR / "cascade_migration_logs")))

# VERIFY SWAGGER: Confirm auth transport (Bearer header vs. payload/query apiKey).
AUTH_MODE = os.environ.get("CASCADE_AUTH_MODE", "bearer")  # "bearer" | "query_apikey"

# Only mutate these content fields during untracked reference updates.
# VERIFY SWAGGER: Confirm exact property names on page/block/format payloads.
SCOPED_TEXT_KEYS = {
    "xhtml",
    "text",
    "script",
    "code",
    "velocity",
    "content",
    "value",
}
# ==============================================================================


class MigrationLogger:
    """Writes an append-friendly JSONL manifest plus a summary CSV for rollback."""

    def __init__(self, log_dir: Path) -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.jsonl_path = log_dir / f"manifest_{stamp}.jsonl"
        self.csv_path = log_dir / f"manifest_{stamp}.csv"
        self.records: list[dict[str, Any]] = []

    def record(
        self,
        phase: str,
        action: str,
        asset_type: str,
        asset_id: str,
        old_path: str,
        new_path: str,
        status: str,
        detail: str = "",
    ) -> None:
        entry = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "dry_run": DRY_RUN,
            "phase": phase,
            "action": action,
            "asset_type": asset_type,
            "asset_id": asset_id,
            "old_path": old_path,
            "new_path": new_path,
            "status": status,
            "detail": detail,
        }
        self.records.append(entry)
        with self.jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    def write_csv_summary(self) -> None:
        fieldnames = [
            "timestamp_utc",
            "dry_run",
            "phase",
            "action",
            "asset_type",
            "asset_id",
            "old_path",
            "new_path",
            "status",
            "detail",
        ]
        with self.csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(self.records)


def build_session() -> requests.Session:
    session = requests.Session()
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if AUTH_MODE == "bearer":
        headers["Authorization"] = f"Bearer {API_KEY}"
    session.headers.update(headers)
    return session


def request_with_retries(
    session: requests.Session,
    method: str,
    endpoint: str,
    *,
    payload: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # VERIFY SWAGGER: Confirm base path (/api/v1 vs /ws/api) and response envelope.
    url = f"{CASCADE_URL}/api/v1/{endpoint.lstrip('/')}"
    query = dict(params or {})
    if AUTH_MODE == "query_apikey":
        query["apiKey"] = API_KEY

    for attempt in range(MAX_RETRIES + 1):
        try:
            response = session.request(
                method=method,
                url=url,
                json=payload,
                params=query,
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            )
        except requests.RequestException as exc:
            if attempt == MAX_RETRIES:
                raise RuntimeError(f"{method} {endpoint} failed after retries: {exc}") from exc
            sleep_for = BASE_BACKOFF_SECONDS * (2**attempt)
            time.sleep(sleep_for)
            continue

        if response.status_code == 429 or response.status_code >= 500:
            if attempt == MAX_RETRIES:
                response.raise_for_status()
            retry_after = response.headers.get("Retry-After")
            try:
                delay = float(retry_after) if retry_after else BASE_BACKOFF_SECONDS * (2**attempt)
            except ValueError:
                delay = BASE_BACKOFF_SECONDS * (2**attempt)
            time.sleep(min(delay, 60.0))
            continue

        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict) and "success" in data and not data["success"]:
            raise RuntimeError(f"API {method} {endpoint} rejected: {data.get('message')}")
        return data

    raise RuntimeError(f"Unreachable retry state for {method} {endpoint}")


def get_folder(session: requests.Session, folder_path: str) -> dict[str, Any]:
    # VERIFY SWAGGER: Confirm whether folder reads take {site}/{path} or id/identifier.
    data = request_with_retries(session, "GET", f"read/folder/{SITE_NAME}/{folder_path}")
    folder = data.get("asset", {}).get("folder")
    if not isinstance(folder, dict):
        raise RuntimeError(f"Unexpected folder payload for '{folder_path}'")
    return folder


def get_relationships(session: requests.Session, asset_type: str, asset_id: str) -> list[dict[str, Any]]:
    # VERIFY SWAGGER: Confirm relationships route and response key ("relationships" vs "subscribers").
    data = request_with_retries(session, "GET", f"relationships/{asset_type}/{asset_id}")
    rels = data.get("relationships", [])
    return rels if isinstance(rels, list) else []


def move_file(session: requests.Session, file_id: str, dest_folder_id: str) -> dict[str, Any]:
    # VERIFY SWAGGER: Confirm move/{type}/{id} vs move with identifier + moveParameters.
    payload = {
        "moveParameters": {
            "destinationContainerIdentifier": {
                "id": dest_folder_id,
                "type": "folder",
            },
            "doWorkflow": False,
        }
    }
    return request_with_retries(session, "POST", f"move/file/{file_id}", payload=payload)


def publish_asset(session: requests.Session, asset_type: str, asset_id: str) -> dict[str, Any]:
    # VERIFY SWAGGER: Confirm publish route and destination/publish-set parameters.
    return request_with_retries(session, "POST", f"publish/{asset_type}/{asset_id}", payload={})


def search_untracked_references(session: requests.Session, search_term: str) -> list[dict[str, Any]]:
    # VERIFY SWAGGER: Confirm search endpoint, request body schema, and matches key.
    payload = {
        "searchInformation": {
            "searchTerms": search_term,
            "searchFields": ["xml"],
            "searchTypes": ["page", "block", "format"],
        }
    }
    data = request_with_retries(session, "POST", "search", payload=payload)
    matches = data.get("matches", [])
    return matches if isinstance(matches, list) else []


def read_asset(session: requests.Session, asset_type: str, asset_id: str) -> dict[str, Any]:
    # VERIFY SWAGGER: Confirm read/{type}/{id} wrapper key.
    data = request_with_retries(session, "GET", f"read/{asset_type}/{asset_id}")
    asset = data.get("asset")
    if not isinstance(asset, dict):
        raise RuntimeError(f"Missing asset object for {asset_type}/{asset_id}")
    return asset


def edit_asset(session: requests.Session, asset_type: str, asset_id: str, asset_obj: dict[str, Any]) -> None:
    # VERIFY SWAGGER: Confirm edit/{type}/{id} vs edit with { "asset": ... }.
    request_with_retries(session, "POST", f"edit/{asset_type}/{asset_id}", payload={"asset": asset_obj})


def build_replacement_patterns(filename: str) -> list[tuple[re.Pattern[str], str]]:
    """Build boundary-aware regex replacements to avoid double-replacing substrings."""
    old_rel = f"/{SOURCE_FOLDER_PATH}/{filename}"
    new_rel = f"/{DEST_FOLDER_PATH}/{filename}"
    old_bare = f"{SOURCE_FOLDER_PATH}/{filename}"
    new_bare = f"{DEST_FOLDER_PATH}/{filename}"

    pairs: list[tuple[str, str]] = []
    if LIVE_SITE_DOMAIN:
        domain = LIVE_SITE_DOMAIN.rstrip("/")
        pairs.append((f"{domain}{old_rel}", f"{domain}{new_rel}"))
    pairs.append((old_rel, new_rel))
    pairs.append((old_bare, new_bare))

    # Longest-first prevents partial overlap when domain prefix is present.
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)

    patterns: list[tuple[re.Pattern[str], str]] = []
    for old_str, new_str in pairs:
        # Match path literals bounded by quotes, whitespace, parens, or string edges.
        regex = re.compile(rf'(?<![A-Za-z0-9._-]){re.escape(old_str)}(?=$|["\'\s\)<>])')
        patterns.append((regex, new_str))
    return patterns


def replace_in_scoped_fields(
    obj: Any,
    patterns: list[tuple[re.Pattern[str], str]],
    *,
    in_allowed_scope: bool = False,
    change_counter: list[int] | None = None,
) -> Any:
    """Recursively update only designated content fields; never mutate IDs/metadata."""
    if change_counter is None:
        change_counter = [0]

    if isinstance(obj, dict):
        updated: dict[str, Any] = {}
        for key, value in obj.items():
            # Explicitly skip identity/routing metadata even if nested.
            if key in {"id", "siteId", "siteName", "parentFolderId", "createdBy", "lastModifiedBy"}:
                updated[key] = value
                continue
            key_allowed = in_allowed_scope or (key in SCOPED_TEXT_KEYS)
            updated[key] = replace_in_scoped_fields(
                value,
                patterns,
                in_allowed_scope=key_allowed,
                change_counter=change_counter,
            )
        return updated

    if isinstance(obj, list):
        return [
            replace_in_scoped_fields(
                item,
                patterns,
                in_allowed_scope=in_allowed_scope,
                change_counter=change_counter,
            )
            for item in obj
        ]

    if isinstance(obj, str) and in_allowed_scope:
        result = obj
        for regex, replacement in patterns:
            result, count = regex.subn(replacement, result)
            change_counter[0] += count
        return result

    return obj


def main() -> None:
    logger = MigrationLogger(LOG_DIR)
    session = build_session()

    print(f"Starting Cascade image migration (DRY_RUN={DRY_RUN}, AUTH_MODE={AUTH_MODE})")
    dest_folder = get_folder(session, DEST_FOLDER_PATH)
    dest_folder_id = str(dest_folder["id"])

    source_folder = get_folder(session, SOURCE_FOLDER_PATH)
    children = source_folder.get("children", [])
    files = [c for c in children if isinstance(c, dict) and c.get("type") == "file"]
    print(f"Destination verified: {DEST_FOLDER_PATH} (id={dest_folder_id})")
    print(f"Found {len(files)} file assets in {SOURCE_FOLDER_PATH}.")

    if DRY_RUN:
        print(f"DRY_RUN?: {DRY_RUN}")

    if SMOKE_TEST_ONLY:
        print("SMOKE_TEST_ONLY= True; exiting after connection and folder verification.")
        return

    publish_queue: set[tuple[str, str, str]] = set()
    moved_entries: list[tuple[str, str, str]] = []  # (file_id, old_path, filename)

    print("\n--- Phase 1: Move Files & Capture Tracked Relationships ---")
    for item in files:
        file_id = str(item["id"])
        path_info = item.get("path", {})
        file_path = path_info.get("path") if isinstance(path_info, dict) else f"{SOURCE_FOLDER_PATH}/{item.get('name', '')}"
        filename = file_path.rstrip("/").split("/")[-1]
        new_path = f"{DEST_FOLDER_PATH}/{filename}"

        rels = get_relationships(session, "file", file_id)
        for rel in rels:
            r_type = str(rel.get("type", ""))
            r_id = str(rel.get("id", ""))
            r_path = str(rel.get("path", {}).get("path", "")) if isinstance(rel.get("path"), dict) else ""
            if r_type in {"page", "file", "block"} and r_id:
                publish_queue.add((r_type, r_id, r_path))

        if DRY_RUN:
            print(f"[DRY_RUN] Would move {file_path} -> {new_path} (refs={len(rels)})")
            logger.record("phase_1", "move", "file", file_id, file_path, new_path, "planned", f"refs={len(rels)}")
            moved_entries.append((file_id, file_path, filename))
            continue

        try:
            move_file(session, file_id, dest_folder_id)
            moved_entries.append((file_id, file_path, filename))
            logger.record("phase_1", "move", "file", file_id, file_path, new_path, "moved", f"refs={len(rels)}")
            print(f"Moved: {file_path} -> {new_path}")
        except Exception as exc:
            logger.record("phase_1", "move", "file", file_id, file_path, new_path, "error", str(exc))
            print(f"ERROR moving {file_path}: {exc}")
        time.sleep(REQUEST_DELAY_SECONDS)

    print("\n--- Phase 2: Field-Scoped Updates for Untracked References ---")
    for file_id, old_file_path, filename in moved_entries:
        old_rel = f"/{SOURCE_FOLDER_PATH}/{filename}"
        new_rel = f"/{DEST_FOLDER_PATH}/{filename}"
        patterns = build_replacement_patterns(filename)

        matches = search_untracked_references(session, old_rel)
        for match in matches:
            m_type = str(match.get("type", ""))
            m_id = str(match.get("id", ""))
            m_path = str(match.get("path", {}).get("path", "")) if isinstance(match.get("path"), dict) else ""
            if not m_type or not m_id:
                continue

            if DRY_RUN:
                print(f"[DRY_RUN] Would inspect/edit [{m_type}] {m_path} for {old_rel} -> {new_rel}")
                logger.record("phase_2", "edit_scoped", m_type, m_id, old_rel, new_rel, "planned", m_path)
                continue

            try:
                asset_obj = read_asset(session, m_type, m_id)
                counter = [0]
                updated_obj = replace_in_scoped_fields(asset_obj, patterns, change_counter=counter)
                if counter[0] == 0:
                    logger.record("phase_2", "edit_scoped", m_type, m_id, old_rel, new_rel, "skipped", "no scoped match")
                    continue

                edit_asset(session, m_type, m_id, updated_obj)
                publish_queue.add((m_type, m_id, m_path))
                logger.record("phase_2", "edit_scoped", m_type, m_id, old_rel, new_rel, "updated", f"replacements={counter[0]}")
                print(f"Updated [{m_type}] {m_path} ({counter[0]} replacements)")
            except Exception as exc:
                logger.record("phase_2", "edit_scoped", m_type, m_id, old_rel, new_rel, "error", str(exc))
                print(f"ERROR editing [{m_type}] {m_path}: {exc}")
            time.sleep(REQUEST_DELAY_SECONDS)

    print(f"\n--- Phase 3: Publish {len(publish_queue)} Queued Assets ---")
    for asset_type, asset_id, asset_path in sorted(publish_queue):
        if DRY_RUN:
            print(f"[DRY_RUN] Would publish [{asset_type}] {asset_path} ({asset_id})")
            logger.record("phase_3", "publish", asset_type, asset_id, asset_path, asset_path, "planned", "")
            continue

        try:
            publish_asset(session, asset_type, asset_id)
            logger.record("phase_3", "publish", asset_type, asset_id, asset_path, asset_path, "queued", "")
            print(f"Queued publish: [{asset_type}] {asset_path}")
        except Exception as exc:
            logger.record("phase_3", "publish", asset_type, asset_id, asset_path, asset_path, "error", str(exc))
            print(f"ERROR publishing [{asset_type}] {asset_path}: {exc}")
        time.sleep(REQUEST_DELAY_SECONDS)

    logger.write_csv_summary()
    print(f"\nManifest written to: {logger.jsonl_path}")
    print(f"CSV summary written to: {logger.csv_path}")


if __name__ == "__main__":
    main()
