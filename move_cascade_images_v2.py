import base64
import csv
import json
import os
import time
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

import requests
from PIL import Image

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

# Safety toggles: False executes live moves and variant uploads
DRY_RUN = env_bool("CASCADE_DRY_RUN", False)
SMOKE_TEST_ONLY = env_bool("CASCADE_SMOKE_TEST_ONLY", False)

# Networking & retry settings
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 90.0
MAX_RETRIES = 4
BASE_BACKOFF_SECONDS = 1.0
REQUEST_DELAY_SECONDS = 0.2

# Development stand-in for the Responsive Image factory sizes.
VARIANT_SIZES = ((1200, 800), (600, 400))

# Audit/manifest output directory
LOG_DIR = Path(os.environ.get("CASCADE_LOG_DIR", str(PROJECT_DIR / "cascade_migration_logs")))

# VERIFY SWAGGER: Confirm auth transport (Bearer header vs. payload/query apiKey).
AUTH_MODE = os.environ.get("CASCADE_AUTH_MODE", "bearer")  # "bearer" | "query_apikey"

# Filter to raster hero formats before generating resized variants
SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
IMAGE_FORMATS = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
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


def read_asset(session: requests.Session, asset_type: str, asset_id: str) -> dict[str, Any]:
    # VERIFY SWAGGER: Confirm read/{type}/{id} wrapper key.
    data = request_with_retries(session, "GET", f"read/{asset_type}/{asset_id}")
    asset = data.get("asset")
    if not isinstance(asset, dict):
        raise RuntimeError(f"Missing asset object for {asset_type}/{asset_id}")
    return asset


def cascade_bytes_to_python(data: Any) -> bytes:
    """Convert Cascade REST file payloads into raw bytes.

    REST returns binary file contents as a Java byte[]: a JSON list of signed
    ints in the range -128..127. SOAP used base64 instead.
    """
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data)
    if isinstance(data, list):
        try:
            return bytes(int(value) & 0xFF for value in data)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Cascade file data was not a signed byte array") from exc
    if isinstance(data, str) and data:
        # Defensive fallback if an instance ever returns SOAP-style base64.
        try:
            return base64.b64decode(data, validate=True)
        except Exception as exc:
            raise RuntimeError("Cascade file data string was not valid base64") from exc
    raise RuntimeError(f"Unsupported Cascade file data type: {type(data).__name__}")


def python_bytes_to_cascade(data: bytes) -> list[int]:
    """Convert raw bytes into Cascade REST's signed Java byte[] JSON list."""
    return [byte - 256 if byte >= 128 else byte for byte in data]


def variant_filename(filename: str, width: int, height: int) -> str:
    path = Path(filename)
    return f"{path.stem}-{width}x{height}{path.suffix}"


def resize_image_bytes(image_bytes: bytes, filename: str, width: int, height: int) -> bytes:
    """Resize an image to the exact factory dimensions, stretching if needed."""
    ext = Path(filename).suffix.lower()
    image_format = IMAGE_FORMATS.get(ext)
    if image_format is None:
        raise RuntimeError(f"Unsupported image extension for resize: {ext}")

    with Image.open(BytesIO(image_bytes)) as image:
        image.load()
        if image_format == "JPEG" and image.mode not in {"RGB", "L"}:
            image = image.convert("RGB")
        elif image_format == "PNG" and image.mode == "P":
            image = image.convert("RGBA")
        resized = image.resize((width, height), Image.Resampling.LANCZOS)
        output = BytesIO()
        save_kwargs: dict[str, Any] = {}
        if image_format in {"JPEG", "WEBP"}:
            save_kwargs["quality"] = 90
        resized.save(output, format=image_format, **save_kwargs)
        return output.getvalue()


def create_file_asset(
    session: requests.Session,
    *,
    parent_folder_id: str,
    filename: str,
    file_bytes: bytes,
) -> dict[str, Any]:
    payload = {
        "asset": {
            "file": {
                "name": filename,
                "siteName": SITE_NAME,
                "parentFolderId": parent_folder_id,
                "data": python_bytes_to_cascade(file_bytes),
            }
        }
    }
    return request_with_retries(session, "POST", "create", payload=payload)


def create_image_variants(
    session: requests.Session,
    *,
    dest_folder_id: str,
    filename: str,
    image_bytes: bytes,
) -> list[dict[str, Any]]:
    created: list[dict[str, Any]] = []
    for width, height in VARIANT_SIZES:
        variant_name = variant_filename(filename, width, height)
        variant_bytes = resize_image_bytes(image_bytes, filename, width, height)
        response = create_file_asset(
            session,
            parent_folder_id=dest_folder_id,
            filename=variant_name,
            file_bytes=variant_bytes,
        )
        created.append(
            {
                "name": variant_name,
                "width": width,
                "height": height,
                "bytes": len(variant_bytes),
                "createdAssetId": response.get("createdAssetId"),
            }
        )
        time.sleep(REQUEST_DELAY_SECONDS)
    return created


def download_file_bytes(session: requests.Session, file_id: str) -> bytes:
    """Download a Cascade file asset by ID and return its contents in memory."""
    asset = read_asset(session, "file", file_id)
    file_obj = asset.get("file")
    if not isinstance(file_obj, dict):
        raise RuntimeError(f"Unexpected file payload for {file_id}")

    data = file_obj.get("data")
    if data not in (None, "", []):
        file_bytes = cascade_bytes_to_python(data)
    else:
        text = file_obj.get("text")
        if isinstance(text, str):
            file_bytes = text.encode("utf-8")
        else:
            raise RuntimeError(f"File {file_id} did not include binary data or text")

    if not file_bytes:
        raise RuntimeError(f"File {file_id} returned empty contents")
    return file_bytes


def main() -> None:
    logger = MigrationLogger(LOG_DIR)
    session = build_session()

    print(f"Starting Cascade hero migration (DRY_RUN={DRY_RUN}, AUTH_MODE={AUTH_MODE})")
    dest_folder = get_folder(session, DEST_FOLDER_PATH)
    dest_folder_id = str(dest_folder["id"])

    source_folder = get_folder(session, SOURCE_FOLDER_PATH)
    children = source_folder.get("children", [])
    files = [c for c in children if isinstance(c, dict) and c.get("type") == "file"]

    print(f"Destination verified: {DEST_FOLDER_PATH} (id={dest_folder_id})")
    print(f"Found {len(files)} file assets in {SOURCE_FOLDER_PATH}.")
    print(f"DRY_RUN?: {DRY_RUN}")
    print(f"SMOKE_TEST_ONLY: {SMOKE_TEST_ONLY}")

    if SMOKE_TEST_ONLY:
        print("SMOKE_TEST_ONLY=True; exiting after connection and folder verification.")
        return

    for item in files:
        file_id = str(item["id"])
        path_info = item.get("path", {})
        old_path = (
            path_info.get("path")
            if isinstance(path_info, dict)
            else f"{SOURCE_FOLDER_PATH}/{item.get('name', '')}"
        )
        filename = old_path.rstrip("/").split("/")[-1]
        new_path = f"{DEST_FOLDER_PATH}/{filename}"
        ext = Path(filename).suffix.lower()

        # 1. Move image (Cascade handles tracked chooser/picker references implicitly)
        if DRY_RUN:
            print(f"[DRY_RUN] 1. Move {old_path} -> {new_path}")
            logger.record("move", "move", "file", file_id, old_path, new_path, "planned", "")
        else:
            try:
                move_file(session, file_id, dest_folder_id)
                logger.record("move", "move", "file", file_id, old_path, new_path, "moved", "")
                print(f"1. Moved: {old_path} -> {new_path}")
            except Exception as exc:
                logger.record("move", "move", "file", file_id, old_path, new_path, "error", str(exc))
                print(f"ERROR moving {old_path}: {exc}")
                continue
            time.sleep(REQUEST_DELAY_SECONDS)

        # Filter to supported raster hero formats before generating variants
        if ext not in SUPPORTED_EXTENSIONS:
            logger.record(
                "variants",
                "resize",
                "file",
                file_id,
                old_path,
                new_path,
                "skipped",
                f"unsupported ext {ext}",
            )
            print(f"   Skipping variants for {filename} (unsupported extension: {ext})")
            continue

        variant_names = [variant_filename(filename, width, height) for width, height in VARIANT_SIZES]
        # 2. Download image bytes in memory & 3. Create resized variants in the destination folder
        if DRY_RUN:
            print(
                f"[DRY_RUN] 2-3. Download {file_id} in-memory & create "
                f"{', '.join(variant_names)} in {DEST_FOLDER_PATH}"
            )
            logger.record(
                "variants",
                "resize",
                "file",
                file_id,
                old_path,
                new_path,
                "planned",
                ",".join(variant_names),
            )
            continue

        try:
            image_bytes = download_file_bytes(session, file_id)
            logger.record(
                "download",
                "read",
                "file",
                file_id,
                old_path,
                new_path,
                "ok",
                f"bytes={len(image_bytes)}",
            )

            created_variants = create_image_variants(
                session,
                dest_folder_id=dest_folder_id,
                filename=filename,
                image_bytes=image_bytes,
            )
            for variant in created_variants:
                variant_path = f"{DEST_FOLDER_PATH}/{variant['name']}"
                logger.record(
                    "variants",
                    "create",
                    "file",
                    str(variant.get("createdAssetId") or ""),
                    new_path,
                    variant_path,
                    "created",
                    f"{variant['width']}x{variant['height']} bytes={variant['bytes']}",
                )
                print(
                    f"   Created variant: {variant_path} "
                    f"({variant['width']}x{variant['height']}, {variant['bytes']} bytes)"
                )
        except Exception as exc:
            logger.record("variants", "resize", "file", file_id, old_path, new_path, "error", str(exc))
            print(f"   ERROR creating variants for {filename}: {exc}")

        time.sleep(REQUEST_DELAY_SECONDS)

    logger.write_csv_summary()
    print(f"\nManifest written to: {logger.jsonl_path}")
    print(f"CSV summary written to: {logger.csv_path}")
    print("Next step: Manually run your site-wide publish in Cascade CMS and verify CDN/Velocity output.")


if __name__ == "__main__":
    main()
