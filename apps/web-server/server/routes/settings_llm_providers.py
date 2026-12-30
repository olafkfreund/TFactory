"""Local-LLM / Ollama / OpenAI-compat settings endpoints — from settings.py (#360).

A focused sub-router for local-LLM provider detection + Ollama / OpenAI-compatible
model listing, pulling and connectivity tests, carved out of routes/settings.py.
Behaviour and paths unchanged; main.py mounts it under the same /api/settings
prefix. Shared helpers/models still live in routes/settings.py and are imported.

    GET  /api/settings/local-llm/detect | ollama/models | openai-compat/models
    POST /api/settings/openai-compat/test | ollama/pull | ollama/test
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from urllib.parse import urlparse

from factory_common.logsafe import sanitize_log
from factory_common.url_safety import assert_safe_outbound_url
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from server.database.engine import get_db
from server.error_ref import client_error
from server.routes.project_authz import guarded_by, project_guard

from .project_authz import ADMIN_ONLY, require_admin_principal
from .settings import get_settings_file

router = APIRouter()
logger = logging.getLogger(__name__)


# The keys of settings.json that hold an Ollama address.
OLLAMA_URL_KEYS = ("llmOllamaBaseUrl", "ollamaBaseUrl")


def _safe_local_base_url(base_url: str) -> str:
    """Validate a request-supplied local-provider base URL; return scheme://netloc.

    PERMISSIVE posture (``allow_private=True``). Every endpoint in this module
    exists to reach a server the operator runs themselves -- Ollama on
    ``localhost:11434``, LM Studio / vLLM / LocalAI on ``localhost:8080``, or one
    of those on a LAN or cluster-internal address. Refusing RFC-1918 here would
    not harden anything, it would delete the feature. So the guard keeps only
    what costs no legitimate use: an http(s) scheme, and a hard refusal of the
    cloud metadata addresses, which are never somebody's Ollama.

    Returning ``scheme://netloc`` drops any path/query/fragment, so the caller's
    appended ``/api/tags`` or ``/v1/models`` cannot be truncated with ``#`` or
    pointed at a different resource.

    Cloud API endpoints do NOT belong here -- those go through
    routes/settings_api_profiles.py, which uses the strict posture.
    """
    parsed = urlparse((base_url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Invalid base URL")
    normalized = f"{parsed.scheme}://{parsed.netloc}"
    try:
        assert_safe_outbound_url(normalized, allow_private=True)
    except ValueError as exc:
        # See routes/git.py: InputRejectedError passes through verbatim,
        # anything else gets a correlation id (#1073).
        raise HTTPException(
            status_code=400,
            detail=client_error(logger, "disallowed base URL", exc),
        ) from exc
    return normalized


@router.get("/local-llm/detect")
async def detect_local_llm_providers():
    """Detect locally installed/running LLM providers via CLI and process checks.

    Uses ``shutil.which`` for binary detection, ``subprocess`` for version
    and model list commands, and ``pgrep`` for running-process checks.
    No HTTP port probing — instant and avoids false positives.
    """
    import asyncio
    import shutil

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _run(cmd: list[str], timeout: float = 3.0) -> tuple[bool, str]:
        """Run *cmd* asynchronously, return (ok, stdout)."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return proc.returncode == 0, (stdout or b"").decode().strip()
        except Exception:
            return False, ""

    async def _is_process_running(name: str) -> bool:
        ok, _ = await _run(["pgrep", "-x", name], timeout=2.0)
        return ok

    # ------------------------------------------------------------------
    # Per-provider detection
    # ------------------------------------------------------------------

    async def detect_ollama() -> dict:
        result = {
            "id": "ollama",
            "name": "Ollama",
            "url": "http://localhost:11434",
            "detected": False,
            "installed": False,
            "running": False,
            "version": "",
            "modelCount": 0,
            "models": [],
        }
        if not shutil.which("ollama"):
            return result
        result["installed"] = True

        ok, out = await _run(["ollama", "--version"])
        if ok and out:
            # "ollama version is 0.14.3" → "0.14.3"
            result["version"] = out.split()[-1] if out else ""

        result["running"] = await _is_process_running("ollama")

        # `ollama list` works when the server is running
        ok, out = await _run(["ollama", "list"], timeout=5.0)
        if ok and out:
            lines = out.strip().splitlines()
            # First line is a header row
            model_lines = [line for line in lines[1:] if line.strip()]
            all_names = [line.split()[0] for line in model_lines if line.split()]
            # Filter out embedding/reranker models — only show chat LLMs
            _embed_kw = {"embed", "minilm", "bge", "gte", "e5", "rerank"}
            model_names = [
                n for n in all_names if not any(kw in n.lower() for kw in _embed_kw)
            ]
            result["models"] = model_names
            result["modelCount"] = len(model_names)
            if model_names:
                result["detected"] = True
                result["running"] = True  # list worked ⇒ server is up
        elif result["running"]:
            # Server is running but no models pulled yet
            result["detected"] = True

        return result

    async def detect_lmstudio() -> dict:
        result = {
            "id": "lmstudio",
            "name": "LM Studio",
            "url": "http://localhost:1234",
            "detected": False,
            "installed": False,
            "running": False,
            "version": "",
            "modelCount": 0,
            "models": [],
        }
        # LM Studio CLI
        if shutil.which("lms"):
            result["installed"] = True
            ok, out = await _run(["lms", "version"])
            if ok and out:
                result["version"] = out.strip()
            ok, out = await _run(["lms", "status"])
            if ok and "running" in out.lower():
                result["running"] = True
                result["detected"] = True
            ok, out = await _run(["lms", "ls"])
            if ok and out:
                lines = [line.strip() for line in out.splitlines() if line.strip()]
                result["models"] = lines
                result["modelCount"] = len(lines)
        # Fallback: check for running process
        if not result["installed"]:
            if await _is_process_running("lm-studio") or await _is_process_running(
                "lmstudio"
            ):
                result["detected"] = True
                result["running"] = True
        return result

    async def detect_localai() -> dict:
        result = {
            "id": "localai-llamacpp",
            "name": "LocalAI / llama.cpp",
            "url": "http://localhost:8080",
            "detected": False,
            "installed": False,
            "running": False,
            "version": "",
            "modelCount": 0,
            "models": [],
        }
        # LocalAI binary
        if shutil.which("local-ai"):
            result["installed"] = True
            ok, out = await _run(["local-ai", "--version"])
            if ok and out:
                result["version"] = out.strip()
            result["detected"] = True
        # llama-server (llama.cpp)
        elif shutil.which("llama-server") or shutil.which("llama-cpp-server"):
            result["installed"] = True
            result["detected"] = True
        # Process check
        for proc_name in ("local-ai", "llama-server", "llama-cpp-server"):
            if await _is_process_running(proc_name):
                result["running"] = True
                result["detected"] = True
                break
        return result

    async def detect_vllm() -> dict:
        result = {
            "id": "vllm",
            "name": "vLLM",
            "url": "http://localhost:8000",
            "detected": False,
            "installed": False,
            "running": False,
            "version": "",
            "modelCount": 0,
            "models": [],
        }
        # vLLM is a Python package
        ok, out = await _run(["python3", "-c", "import vllm; print(vllm.__version__)"])
        if ok and out:
            result["installed"] = True
            result["version"] = out.strip()
            result["detected"] = True
        # Process check
        if await _is_process_running("vllm"):
            result["running"] = True
            result["detected"] = True
        return result

    async def detect_jan() -> dict:
        result = {
            "id": "jan",
            "name": "Jan",
            "url": "http://localhost:1337",
            "detected": False,
            "installed": False,
            "running": False,
            "version": "",
            "modelCount": 0,
            "models": [],
        }
        # Jan is an Electron app
        if shutil.which("jan"):
            result["installed"] = True
            result["detected"] = True
        # Check common install locations
        jan_paths = [
            Path("/opt/jan/jan"),
            Path.home() / ".local" / "bin" / "jan",
            Path("/usr/bin/jan"),
        ]
        for p in jan_paths:
            if p.exists():
                result["installed"] = True
                result["detected"] = True
                break
        # Process check
        if await _is_process_running("jan"):
            result["running"] = True
            result["detected"] = True
        return result

    # ------------------------------------------------------------------
    # Run all detections concurrently
    # ------------------------------------------------------------------
    results = await asyncio.gather(
        detect_ollama(),
        detect_lmstudio(),
        detect_localai(),
        detect_vllm(),
        detect_jan(),
    )

    return {"providers": list(results)}


@project_guard
async def require_held_address(
    request: Request | None,
    db: AsyncSession,
    url: str | None,
    default: str,
    *keys: str,
) -> None:
    """403 unless ``url`` is the address the settings hold, or an administrator asks.

    The host connects to it, so choosing another one is the administrator's.
    """

    def origin(value: object) -> str:
        parsed = urlparse(str(value).strip())
        return f"{parsed.scheme}://{parsed.netloc}".lower()

    if not url or not url.strip():
        return
    try:
        saved = json.loads(get_settings_file().read_text())
    except (OSError, ValueError):
        saved = {}
    held = {origin(default)} | {origin(saved[k]) for k in keys if saved.get(k)}
    if origin(url) not in held:
        user = getattr(getattr(request, "state", None), "user", None)
        await require_admin_principal(user, db)


@router.get("/ollama/models")
@guarded_by(require_held_address)
async def list_ollama_models(
    request: Request,
    ollamaBaseUrl: str = Query(default="http://localhost:11434"),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """List available Ollama models."""
    await require_held_address(
        request, db, ollamaBaseUrl, "http://localhost:11434", *OLLAMA_URL_KEYS
    )
    # Guard outside the try: a rejected URL is a 400, not a generic failure.
    base = _safe_local_base_url(ollamaBaseUrl)
    try:
        import httpx

        # follow_redirects is httpx's default-off, stated explicitly because it
        # is load-bearing here: a 302 would leave the validated host behind.
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            response = await client.get(f"{base}/api/tags")
            response.raise_for_status()
            data = response.json()

            # Extract model list, filtering out embedding-only models
            embedding_keywords = {"embed", "minilm", "bge", "gte", "e5"}
            embedding_families = {"bert", "nomic-bert"}
            models = []
            for model in data.get("models", []):
                name_lower = model["name"].lower()
                details = model.get("details", {})
                families = {f.lower() for f in details.get("families", [])}

                # Skip embedding models (family is bert-based or name contains embedding keywords)
                if families & embedding_families:
                    continue
                if any(kw in name_lower for kw in embedding_keywords):
                    continue

                models.append(
                    {
                        "name": model["name"],
                        "size": model["size"],
                        "modified": model["modified_at"],
                        "details": details,
                    }
                )

            return {"models": models}
    except Exception:
        logger.exception("Failed to list Ollama models")
        return {"success": False, "error": "Failed to list Ollama models"}


@router.get("/openai-compat/models")
@guarded_by(require_held_address)
async def list_openai_compat_models(
    request: Request,
    baseUrl: str = Query(default="http://localhost:8080"),
    apiKey: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """List available models from an OpenAI-compatible server.

    Calls ``GET {baseUrl}/v1/models``, filters out embedding/reranker models,
    and returns ``{models: [{name: str}]}`` — the same envelope shape used by
    the Ollama models endpoint so callers can treat both identically.
    """
    await require_held_address(
        request, db, baseUrl, "http://localhost:8080", "llmOpenaiBaseUrl"
    )
    base = _safe_local_base_url(baseUrl)
    try:
        import httpx

        headers: dict[str, str] = {}
        if apiKey:
            headers["Authorization"] = f"Bearer {apiKey}"

        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            response = await client.get(f"{base}/v1/models", headers=headers)
            response.raise_for_status()
            data = response.json()

        # OpenAI-compatible /v1/models returns {"data": [{"id": "...", ...}, ...]}
        raw_models = data.get("data", [])

        # Filter out embedding / reranker models by common name keywords
        _embed_kw = {"embed", "embedding", "minilm", "bge", "gte", "e5", "rerank"}
        models = []
        for model in raw_models:
            model_id: str = model.get("id", "")
            name_lower = model_id.lower()
            if any(kw in name_lower for kw in _embed_kw):
                continue
            models.append({"name": model_id})

        return {"models": models}
    except Exception:
        logger.exception(
            "Failed to list OpenAI-compatible models from %s", sanitize_log(baseUrl)
        )
        return {"success": False, "error": "Failed to list models"}


class OpenAICompatTestRequest(BaseModel):
    """Request model for testing an OpenAI-compatible server connection."""

    baseUrl: str = Field(..., description="Base URL of the OpenAI-compatible server")
    apiKey: SecretStr | None = Field(
        None, description="Optional API key for authentication"
    )


@router.post("/openai-compat/test", dependencies=ADMIN_ONLY)
async def test_openai_compat_connection(request: OpenAICompatTestRequest):
    """Test connectivity to an OpenAI-compatible server.

    Sends ``GET {baseUrl}/v1/models`` with a 5-second timeout. Returns the
    number of (non-embedding) models available so the caller can confirm the
    server is reachable and serving models.
    """
    base = _safe_local_base_url(request.baseUrl)
    try:
        import httpx

        headers: dict[str, str] = {}
        if request.apiKey:
            headers["Authorization"] = f"Bearer {request.apiKey.get_secret_value()}"

        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
            response = await client.get(f"{base}/v1/models", headers=headers)
            response.raise_for_status()
            data = response.json()

        raw_models = data.get("data", [])

        # Filter out embedding / reranker models (same keywords as the list endpoint)
        _embed_kw = {"embed", "embedding", "minilm", "bge", "gte", "e5", "rerank"}
        model_count = sum(
            1
            for m in raw_models
            if not any(kw in m.get("id", "").lower() for kw in _embed_kw)
        )

        return {
            "success": True,
            "modelCount": model_count,
            "message": f"Connected successfully. {model_count} model(s) available.",
        }
    except Exception:
        logger.exception(
            "OpenAI-compatible connection test failed for %s",
            sanitize_log(request.baseUrl),
        )
        return {"success": False, "error": "Connection test failed"}


@router.post("/ollama/pull", dependencies=ADMIN_ONLY)
async def pull_ollama_model(
    modelName: str = Body(..., embed=True),
    ollamaBaseUrl: str = Body(default="http://localhost:11434", embed=True),
):
    """Pull (download) an Ollama model."""
    base = _safe_local_base_url(ollamaBaseUrl)
    try:
        import json

        import httpx

        # Stream the pull progress
        async with httpx.AsyncClient(timeout=300.0, follow_redirects=False) as client:
            async with client.stream(
                "POST", f"{base}/api/pull", json={"name": modelName}
            ) as response:
                response.raise_for_status()

                # Stream progress updates
                async for line in response.aiter_lines():
                    if line:
                        progress_data = json.loads(line)
                        # Could emit WebSocket progress here
                        logger.info(f"Pull progress: {progress_data}")

                return {
                    "success": True,
                    "message": f"Model {modelName} pulled successfully",
                }
    except Exception:
        logger.exception("Failed to pull Ollama model")
        return {"success": False, "error": "Failed to pull Ollama model"}


@router.post("/ollama/test", dependencies=ADMIN_ONLY)
async def test_ollama_connection(
    ollamaBaseUrl: str = Body(..., embed=True), modelName: str = Body(..., embed=True)
):
    """Test Ollama connection and model availability."""
    base = _safe_local_base_url(ollamaBaseUrl)
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            # Check if server is reachable
            response = await client.get(f"{base}/api/tags")
            response.raise_for_status()

            # Check if model exists
            data = response.json()
            models = [m["name"] for m in data.get("models", [])]

            if modelName not in models:
                return {
                    "success": False,
                    "error": f"Model '{modelName}' not found. Available models: {', '.join(models)}",
                }

            # Test model with simple query
            test_response = await client.post(
                f"{base}/v1/chat/completions",
                json={
                    "model": modelName,
                    "messages": [{"role": "user", "content": "Test"}],
                    "max_tokens": 10,
                },
                timeout=30.0,
            )
            test_response.raise_for_status()

            return {"success": True, "message": "Connection successful!"}
    except Exception:
        logger.exception("Ollama connection test failed")
        return {"success": False, "error": "Connection test failed"}
