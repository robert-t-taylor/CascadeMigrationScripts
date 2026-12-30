import json
import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent


def load_dotenv(env_path: Path = PROJECT_DIR / ".env") -> None:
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
        # Preserve explicit shell overrides
        os.environ.setdefault(key, value)


# Load .env before importing move_cascade_images_v2 so its module-level env reads see it
load_dotenv()

# Ensure the script directory is importable when running from another path
sys.path.insert(0, str(PROJECT_DIR))

from move_cascade_images_v2 import build_session, request_with_retries

DEFAULT_FACTORY_ID = "5ba6ec100a0000eb536e01a3ea27016d"


def resolve_factory_id() -> tuple[str, str]:
    raw_env = os.environ.get("CASCADE_ASSET_FACTORY_ID")
    if raw_env is not None and raw_env.strip():
        return raw_env.strip(), "env:CASCADE_ASSET_FACTORY_ID"
    return DEFAULT_FACTORY_ID, "default"


def main() -> None:
    factory_id, source = resolve_factory_id()
    session = build_session()

    # VERIFY SWAGGER: Confirm the read route and asset wrapper key for asset factories
    # (some specs use "assetFactory" or "assetfactory" in lowercase).
    data = request_with_retries(session, "GET", f"read/assetfactory/{factory_id}")

    asset = data.get("asset", {})
    factory = (
        asset.get("assetFactory")
        or asset.get("assetfactory")
        or (asset if isinstance(asset, dict) else {})
    )

    name = factory.get("name") or data.get("name") or "<unknown>"
    site = (
        factory.get("siteName")
        or factory.get("site")
        or data.get("siteName")
        or "<global or not returned>"
    )

    print(f"ID:     {factory_id} ({source})")
    print(f"Name:   {name}")
    print(f"Site:   {site}")

    # Uncomment if the wrapper keys above don't match your Swagger response:
    # print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
