from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import websockets
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from starlette.responses import StreamingResponse

from .config import load_settings
from .token_pool import (
    STATE_BROKEN,
    STATE_COOLDOWN_LONG,
    STATE_COOLDOWN_SHORT,
    STATE_HEALTHY,
    TokenPool,
)


RETRYABLE_STATUS_CODES = {401, 403, 429, 500, 502, 503, 504}
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

settings = load_settings()
pool = TokenPool(settings.db_path)
app = FastAPI(title="codexapi", version="0.1.0")
logger = logging.getLogger("codexapi")


def _require_password(request: Request) -> None:
    if not settings.api_password:
        return
    presented = request.headers.get("x-codexapi-key") or request.headers.get("authorization", "")
    if presented.startswith("Bearer "):
        presented = presented.removeprefix("Bearer ").strip()
    if presented != settings.api_password:
        raise HTTPException(status_code=401, detail="invalid proxy credentials")


def _extract_presented_token(auth_header: str | None, alt_header: str | None = None) -> str:
    presented = alt_header or auth_header or ""
    if presented.startswith("Bearer "):
        presented = presented.removeprefix("Bearer ").strip()
    return presented.strip()


def _require_websocket_password(websocket: WebSocket) -> bool:
    client = websocket.client.host if websocket.client else None
    if client in {"127.0.0.1", "::1"}:
        return True
    if not settings.api_password:
        return True
    presented = _extract_presented_token(
        websocket.headers.get("authorization"),
        websocket.headers.get("x-codexapi-key"),
    )
    return presented == settings.api_password


def _filter_request_headers(headers: httpx.Headers) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in headers.items():
        lowered = key.lower()
        if lowered in HOP_BY_HOP_HEADERS or lowered == "authorization":
            continue
        result[key] = value
    return result


def _filter_response_headers(headers: httpx.Headers) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in HOP_BY_HOP_HEADERS:
            continue
        result[key] = value
    return result


def _load_models_payload() -> dict[str, Any]:
    if settings.models_cache_path.exists():
        try:
            data = json.loads(settings.models_cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"fetched_at": None, "etag": None, "client_version": None, "models": []}


def _classify_failure(status_code: int | None, detail: str) -> tuple[str, int | None, bool]:
    lowered = detail.lower()

    if any(
        marker in lowered
        for marker in [
            "workspace expired",
            "invalid refresh token",
            "authentication failed",
            "unauthorized",
            "forbidden",
            "access denied",
        ]
    ):
        return STATE_BROKEN, None, True

    if any(
        marker in lowered
        for marker in [
            "usage limit",
            "weekly",
            "rate limit",
            "quota",
            "insufficient permissions",
            "api.responses.write",
            "api.model.read",
        ]
    ):
        return STATE_COOLDOWN_LONG, 6 * 60 * 60, False

    if status_code in {401, 403, 429}:
        return STATE_COOLDOWN_LONG, 60 * 60, False

    if status_code in {500, 502, 503, 504}:
        return STATE_COOLDOWN_SHORT, 5 * 60, False

    return STATE_COOLDOWN_SHORT, 60, False


def _is_streaming_request(body: bytes) -> bool:
    if not body:
        return False
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return False
    return bool(payload.get("stream"))


def _coerce_message_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return str(content)


def _coerce_responses_input(input_value: Any) -> list[dict[str, Any]]:
    if isinstance(input_value, str):
        return [{"role": "user", "content": input_value}]
    if isinstance(input_value, list):
        normalized: list[dict[str, Any]] = []
        for item in input_value:
            if isinstance(item, dict):
                role = item.get("role") or item.get("type") or "user"
                content = item.get("content")
                if content is None and isinstance(item.get("text"), str):
                    content = item["text"]
                normalized.append({"role": role, "content": content})
            elif isinstance(item, str):
                normalized.append({"role": "user", "content": item})
        return normalized
    if isinstance(input_value, dict):
        return [{"role": input_value.get("role", "user"), "content": input_value.get("content", "")}]
    return [{"role": "user", "content": str(input_value)}]


def _build_codex_prompt(messages: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for message in messages:
        role = str(message.get("role", "user")).strip().lower() or "user"
        content = _coerce_message_content(message.get("content", ""))
        if not content.strip():
            continue
        lines.append(f"{role.upper()}:\n{content.strip()}")
    lines.append("ASSISTANT:")
    return "\n\n".join(lines)


def _extract_codex_response(stdout: str) -> tuple[str, int | None]:
    lines = [line.rstrip() for line in stdout.splitlines()]
    if "tokens used" in lines:
        idx = lines.index("tokens used")
        token_value = None
        if idx + 1 < len(lines):
            raw = lines[idx + 1].replace(",", "").strip()
            if raw.isdigit():
                token_value = int(raw)
        lines = lines[:idx]
    else:
        token_value = None

    codex_markers = [index for index, line in enumerate(lines) if line.strip().lower() == "codex"]
    if codex_markers:
        lines = lines[codex_markers[-1] + 1 :]
    text = "\n".join(line for line in lines if line.strip()).strip()
    return text, token_value


async def _run_codex_exec(
    prompt: str,
    model: str | None,
    reasoning_effort: str | None = None,
) -> tuple[str, int | None]:
    cmd = [
        settings.codex_bin,
        "exec",
        "--skip-git-repo-check",
        "--color",
        "never",
        "-c",
        f'openai_base_url="{settings.local_service_base_url}"',
    ]
    if model:
        cmd.extend(["-m", model])
    if reasoning_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
    cmd.append(prompt)

    process = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(Path.cwd()),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    stdout, _ = await process.communicate()
    text = stdout.decode("utf-8", errors="ignore")
    if process.returncode != 0:
        raise HTTPException(status_code=502, detail=text[-1000:] or "codex exec failed")
    return _extract_codex_response(text)


def _extract_model_name(payload: dict[str, Any], default: str = "gpt-5.4") -> str:
    model = payload.get("model")
    return model.strip() if isinstance(model, str) and model.strip() else default


def _extract_reasoning_effort(payload: dict[str, Any]) -> str | None:
    direct = payload.get("reasoning_effort")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict):
        effort = reasoning.get("effort")
        if isinstance(effort, str) and effort.strip():
            return effort.strip()

    return None


def _build_messages_from_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    messages = payload.get("messages")
    if isinstance(messages, list) and messages:
        return [item for item in messages if isinstance(item, dict)]

    if "input" in payload:
        return _coerce_responses_input(payload.get("input"))

    instruction = payload.get("instruction") or payload.get("prompt")
    if isinstance(instruction, str) and instruction.strip():
        return [{"role": "user", "content": instruction}]

    return []


def _chat_completion_payload(
    *,
    response_id: str,
    created: int,
    model_name: str,
    content: str,
    total_tokens: int,
) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "chat.completion",
        "created": created,
        "model": model_name,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": total_tokens,
        },
    }


def _responses_payload(
    *,
    response_id: str,
    created: int,
    model_name: str,
    content: str,
    total_tokens: int,
) -> dict[str, Any]:
    return {
        "id": response_id.replace("chatcmpl-", "resp-"),
        "object": "response",
        "created_at": created,
        "status": "completed",
        "model": model_name,
        "output": [
            {
                "id": f"msg_{uuid.uuid4().hex}",
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": content,
                        "annotations": [],
                    }
                ],
            }
        ],
        "output_text": content,
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": total_tokens,
        },
    }


async def _chat_completion_stream(
    *,
    prompt: str,
    model_name: str,
    reasoning_effort: str | None,
    response_id: str,
    created: int,
) -> Any:
    first_chunk = {
        "id": response_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant"},
                "finish_reason": None,
            }
        ],
    }
    yield f"data: {json.dumps(first_chunk, ensure_ascii=False)}\n\n"

    response_text, _ = await _run_codex_exec(prompt, model_name, reasoning_effort)
    if response_text:
        content_chunk = {
            "id": response_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_name,
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": response_text},
                    "finish_reason": None,
                }
            ],
        }
        yield f"data: {json.dumps(content_chunk, ensure_ascii=False)}\n\n"

    final_chunk = {
        "id": response_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "choices": [
            {
                "index": 0,
                "delta": {},
                "finish_reason": "stop",
            }
        ],
    }
    yield f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


async def _responses_stream(
    *,
    prompt: str,
    model_name: str,
    reasoning_effort: str | None,
    response_id: str,
    created: int,
) -> Any:
    response_text, total_tokens = await _run_codex_exec(prompt, model_name, reasoning_effort)
    text_chunk = {
        "type": "response.output_text.delta",
        "response_id": response_id.replace("chatcmpl-", "resp-"),
        "delta": response_text,
    }
    yield f"data: {json.dumps(text_chunk, ensure_ascii=False)}\n\n"

    completed = {
        "type": "response.completed",
        "response": _responses_payload(
            response_id=response_id,
            created=created,
            model_name=model_name,
            content=response_text,
            total_tokens=total_tokens or 0,
        ),
    }
    yield f"data: {json.dumps(completed, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


@app.on_event("startup")
def startup_import() -> None:
    pool.import_directory(settings.tokens_dir)


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    summary = pool.summarize()
    tokens = pool.list_tokens()
    available = sum(1 for token in tokens if token.state == STATE_HEALTHY and not token.disabled)
    disabled = sum(1 for token in tokens if token.state == STATE_BROKEN or token.disabled)
    return {
        "status": "ok",
        "available_tokens": available,
        "disabled_tokens": disabled,
        "state_summary": summary,
        "db_path": str(settings.db_path),
        "upstream_base_url": settings.upstream_base_url,
        "upstream_ws_url": settings.upstream_ws_url,
    }


@app.post("/admin/sync")
def sync_tokens(request: Request) -> dict[str, int]:
    _require_password(request)
    imported, skipped = pool.import_directory(settings.tokens_dir)
    return {"imported": imported, "skipped": skipped}


@app.get("/admin/tokens")
def list_tokens(request: Request) -> list[dict[str, Any]]:
    _require_password(request)
    return [
        {
            "id": token.id,
            "filename": token.filename,
            "email": token.email,
            "plan_type": token.plan_type,
            "success_count": token.success_count,
            "failure_count": token.failure_count,
            "consecutive_failures": token.consecutive_failures,
            "disabled": bool(token.disabled),
            "disabled_reason": token.disabled_reason,
            "state": token.state,
            "cooldown_until": token.cooldown_until,
            "last_status": token.last_status,
            "last_error": token.last_error,
            "last_used_at": token.last_used_at,
        }
        for token in pool.list_tokens()
    ]


@app.post("/admin/tokens/{token_id}/enable")
def enable_token(token_id: int, request: Request) -> dict[str, Any]:
    _require_password(request)
    pool.reset_token(token_id)
    return {"ok": True, "token_id": token_id}


@app.get("/models")
@app.get("/v1/models")
def list_models() -> dict[str, Any]:
    return _load_models_payload()


def _filter_websocket_request_headers(headers: list[tuple[bytes, bytes]]) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_key, raw_value in headers:
        key = raw_key.decode("latin1")
        value = raw_value.decode("latin1")
        lowered = key.lower()
        if lowered in {
            "host",
            "connection",
            "upgrade",
            "sec-websocket-key",
            "sec-websocket-version",
            "sec-websocket-extensions",
            "sec-websocket-protocol",
            "authorization",
        }:
            continue
        result[key] = value
    return result


@app.websocket("/responses")
async def proxy_responses_websocket(websocket: WebSocket) -> None:
    if not _require_websocket_password(websocket):
        await websocket.close(code=1008, reason="invalid proxy credentials")
        return
    await websocket.accept()
    request_id = pool.next_request_id()
    attempts: list[dict[str, Any]] = []

    for _ in range(settings.max_attempts_per_request):
        token = pool.get_candidate()
        if token is None:
            await websocket.send_json(
                {
                    "type": "error",
                    "error": {
                        "message": "No available auth.json tokens in pool",
                        "request_id": request_id,
                        "attempts": attempts,
                    },
                }
            )
            await websocket.close(code=1013)
            return

        upstream_headers = _filter_websocket_request_headers(websocket.headers.raw)
        upstream_headers["Authorization"] = f"Bearer {token.access_token}"
        upstream_headers.setdefault("Origin", "https://chatgpt.com")
        upstream_headers.setdefault("User-Agent", "codexapi/0.1")

        try:
            async with websockets.connect(
                settings.upstream_ws_url,
                additional_headers=upstream_headers,
                proxy=settings.ws_proxy if settings.ws_proxy else None,
                open_timeout=settings.request_timeout_seconds,
                close_timeout=settings.request_timeout_seconds,
                max_size=None,
            ) as upstream:
                pool.mark_success(token.id, request_id, "/responses", "WEBSOCKET", 101)

                async def client_to_upstream() -> None:
                    while True:
                        message = await websocket.receive()
                        if message.get("type") == "websocket.disconnect":
                            await upstream.close()
                            return
                        if message.get("text") is not None:
                            await upstream.send(message["text"])
                        elif message.get("bytes") is not None:
                            await upstream.send(message["bytes"])

                async def upstream_to_client() -> None:
                    async for message in upstream:
                        if isinstance(message, bytes):
                            await websocket.send_bytes(message)
                        else:
                            await websocket.send_text(message)

                await asyncio.gather(client_to_upstream(), upstream_to_client())
                return
        except WebSocketDisconnect:
            return
        except Exception as exc:
            detail = f"websocket_error: {type(exc).__name__}: {exc}"
            state, cooldown_seconds, disable = _classify_failure(None, detail)
            pool.mark_failure(
                token.id,
                request_id,
                "/responses",
                "WEBSOCKET",
                None,
                detail,
                state,
                cooldown_seconds,
                disable=disable,
            )
            attempts.append({"token": token.filename, "detail": detail[:200]})
            continue

    await websocket.send_json(
        {
            "type": "error",
            "error": {
                "message": "All websocket token attempts failed",
                "request_id": request_id,
                "attempts": attempts,
            },
        }
    )
    await websocket.close(code=1011)


async def _proxy_v1(path: str, request: Request, *, require_auth: bool = True) -> Response:
    if require_auth:
        _require_password(request)

    body = await request.body()
    streaming = _is_streaming_request(body)
    query_string = request.url.query
    upstream_url = f"{settings.upstream_base_url}/v1/{path}"
    if query_string:
        upstream_url = f"{upstream_url}?{query_string}"

    request_id = pool.next_request_id()
    filtered_headers = _filter_request_headers(request.headers)
    attempts: list[dict[str, Any]] = []

    for _ in range(settings.max_attempts_per_request):
        token = pool.get_candidate()
        if token is None:
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "message": "No available auth.json tokens in pool",
                        "type": "service_unavailable",
                        "request_id": request_id,
                        "attempts": attempts,
                    }
                },
            )

        headers = dict(filtered_headers)
        headers["Authorization"] = f"Bearer {token.access_token}"

        try:
            async with httpx.AsyncClient(
                timeout=settings.request_timeout_seconds,
                proxy=settings.http_proxy if settings.http_proxy else None,
                trust_env=not bool(settings.http_proxy),
            ) as client:
                upstream_response = await client.request(
                    method=request.method,
                    url=upstream_url,
                    headers=headers,
                    content=body,
                )
        except httpx.HTTPError as exc:
            detail = f"transport_error: {type(exc).__name__}: {exc}"
            state, cooldown_seconds, disable = _classify_failure(None, detail)
            pool.mark_failure(
                token.id,
                request_id,
                f"/v1/{path}",
                request.method,
                None,
                detail,
                state,
                cooldown_seconds,
                disable=disable,
            )
            attempts.append({"token": token.filename, "status": None, "detail": detail})
            continue

        status_code = upstream_response.status_code
        content_type = upstream_response.headers.get("content-type", "")
        response_body = upstream_response.content

        if status_code < 400:
            pool.mark_success(token.id, request_id, f"/v1/{path}", request.method, status_code)
            return Response(
                content=response_body,
                status_code=status_code,
                headers=_filter_response_headers(upstream_response.headers),
                media_type=content_type or None,
            )

        detail = response_body.decode("utf-8", errors="ignore")[:1000]
        state, cooldown_seconds, disable = _classify_failure(status_code, detail)
        pool.mark_failure(
            token.id,
            request_id,
            f"/v1/{path}",
            request.method,
            status_code,
            detail,
            state,
            cooldown_seconds,
            disable=disable,
        )
        attempts.append({"token": token.filename, "status": status_code, "detail": detail[:160]})

        if status_code in RETRYABLE_STATUS_CODES and not streaming:
            continue

        return Response(
            content=response_body,
            status_code=status_code,
            headers=_filter_response_headers(upstream_response.headers),
            media_type=content_type or None,
        )

    return JSONResponse(
        status_code=502,
        content={
            "error": {
                "message": "All token attempts failed",
                "type": "bad_gateway",
                "request_id": request_id,
                "attempts": attempts,
            }
        },
    )


@app.api_route("/responses", methods=["POST"])
async def proxy_responses_http(request: Request) -> Response:
    client = request.client.host if request.client else None
    require_auth = client not in {"127.0.0.1", "::1"}
    return await _proxy_v1("responses", request, require_auth=require_auth)


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> JSONResponse:
    _require_password(request)
    payload = await request.json()
    messages = _build_messages_from_payload(payload)
    if not messages:
        raise HTTPException(status_code=400, detail="messages must be a non-empty list")

    prompt = _build_codex_prompt(messages)
    model_name = _extract_model_name(payload)
    reasoning_effort = _extract_reasoning_effort(payload)
    response_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    if payload.get("stream"):
        return StreamingResponse(
            _chat_completion_stream(
                prompt=prompt,
                model_name=model_name,
                reasoning_effort=reasoning_effort,
                response_id=response_id,
                created=created,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    response_text, total_tokens = await _run_codex_exec(prompt, model_name, reasoning_effort)
    return JSONResponse(
        content=_chat_completion_payload(
            response_id=response_id,
            created=created,
            model_name=model_name,
            content=response_text,
            total_tokens=total_tokens or 0,
        )
    )


@app.post("/v1/responses")
async def responses(request: Request) -> Response:
    _require_password(request)
    payload = await request.json()
    messages = _build_messages_from_payload(payload)
    if not messages:
        raise HTTPException(status_code=400, detail="input or messages must be provided")

    prompt = _build_codex_prompt(messages)
    model_name = _extract_model_name(payload)
    reasoning_effort = _extract_reasoning_effort(payload)
    response_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())

    if payload.get("stream"):
        return StreamingResponse(
            _responses_stream(
                prompt=prompt,
                model_name=model_name,
                reasoning_effort=reasoning_effort,
                response_id=response_id,
                created=created,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    response_text, total_tokens = await _run_codex_exec(prompt, model_name, reasoning_effort)
    return JSONResponse(
        content=_responses_payload(
            response_id=response_id,
            created=created,
            model_name=model_name,
            content=response_text,
            total_tokens=total_tokens or 0,
        )
    )


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(path: str, request: Request) -> Response:
    if path == "chat/completions" and request.method == "POST":
        return await chat_completions(request)
    if path == "responses" and request.method == "POST":
        return await responses(request)
    _require_password(request)
    return await _proxy_v1(path, request, require_auth=False)
