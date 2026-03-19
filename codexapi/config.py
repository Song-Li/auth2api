from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True)
class Settings:
    db_path: Path
    tokens_dir: Path
    upstream_base_url: str
    upstream_ws_url: str
    models_cache_path: Path
    codex_bin: str
    local_service_base_url: str
    http_proxy: str | None
    ws_proxy: str | None
    api_password: str | None
    request_timeout_seconds: float
    max_attempts_per_request: int


def load_settings() -> Settings:
    project_root = Path(__file__).resolve().parent.parent
    data_dir = project_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    db_path = Path(os.getenv("CODEXAPI_DB_PATH", str(data_dir / "codexapi.db"))).expanduser()
    tokens_dir = Path(
        os.getenv("CODEXAPI_TOKENS_DIR", str(project_root / "tokens"))
    ).expanduser()
    upstream_base_url = os.getenv("CODEXAPI_UPSTREAM_BASE_URL", "https://api.openai.com").rstrip("/")
    upstream_ws_url = os.getenv(
        "CODEXAPI_UPSTREAM_WS_URL",
        "wss://chatgpt.com/backend-api/codex/responses",
    ).rstrip("/")
    models_cache_path = Path(
        os.getenv("CODEXAPI_MODELS_CACHE_PATH", str(Path.home() / ".codex" / "models_cache.json"))
    ).expanduser()
    codex_bin = (
        os.getenv("CODEXAPI_CODEX_BIN")
        or shutil.which("codex")
        or str(Path.home() / ".nvm" / "versions" / "node" / "v22.22.1" / "bin" / "codex")
    )
    local_service_base_url = os.getenv("CODEXAPI_LOCAL_BASE_URL", "http://127.0.0.1:8081").rstrip("/")
    http_proxy = (
        os.getenv("CODEXAPI_HTTP_PROXY")
        or os.getenv("https_proxy")
        or os.getenv("http_proxy")
        or None
    )
    ws_proxy = (
        os.getenv("CODEXAPI_WS_PROXY")
        or os.getenv("CODEXAPI_HTTP_PROXY")
        or os.getenv("https_proxy")
        or os.getenv("http_proxy")
        or None
    )
    api_password = os.getenv("CODEXAPI_PASSWORD") or None

    timeout_raw = os.getenv("CODEXAPI_REQUEST_TIMEOUT", "120")
    attempts_raw = os.getenv("CODEXAPI_MAX_ATTEMPTS", "5")

    return Settings(
        db_path=db_path,
        tokens_dir=tokens_dir,
        upstream_base_url=upstream_base_url,
        upstream_ws_url=upstream_ws_url,
        models_cache_path=models_cache_path,
        codex_bin=codex_bin,
        local_service_base_url=local_service_base_url,
        http_proxy=http_proxy,
        ws_proxy=ws_proxy,
        api_password=api_password,
        request_timeout_seconds=float(timeout_raw),
        max_attempts_per_request=max(int(attempts_raw), 1),
    )
