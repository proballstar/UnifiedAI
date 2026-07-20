"""FastAPI app: routes a text prompt to the benchmark-best model.

BYOK deployment model: API keys live in the visitor's browser (localStorage)
and are sent with each request. The server uses them for that request only —
they are never stored, logged, or read from server environment variables.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict

from fastapi import FastAPI
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import providers, router

ROOT = Path(__file__).resolve().parent.parent

MODEL_PROVIDERS = ("anthropic", "openai", "google")

app = FastAPI(title="Model Router", version="0.2.0")


class RouteRequest(BaseModel):
    prompt: str
    budget: str = "best"           # best | premium | balanced | economy
    search: bool = False           # prepend live web-search findings
    only_available: bool = False   # rank only providers the user has keys for
    # BYOK: {"anthropic": "...", "openai": "...", "google": "...",
    #        "tavily": "...", "brave": "..."} — used per-request, never stored.
    keys: Dict[str, str] = {}


def _model_keys(keys: Dict[str, str]) -> set:
    return {p for p in MODEL_PROVIDERS if (keys.get(p) or "").strip()}


def _decide(req: RouteRequest):
    """Route, applying the missing-key fallback. Returns (decision, extras)."""
    available = _model_keys(req.keys)
    allowed = available if (req.only_available and available) else None
    decision = router.route(req.prompt, budget=req.budget, allowed_providers=allowed)

    fallback_from = None
    if available and decision.provider not in available:
        winner = decision
        decision = router.route(
            req.prompt, budget=req.budget, allowed_providers=available
        )
        decision.ranking = winner.ranking  # keep the full ranking visible
        fallback_from = {
            "model_name": winner.model_name,
            "provider": winner.provider,
        }
    return decision, available, fallback_from


@app.post("/api/route")
def route_prompt(req: RouteRequest):
    decision, available, fallback_from = _decide(req)
    return {
        "decision": decision.to_dict(),
        "available_providers": sorted(available),
        "fallback_from": fallback_from,
    }


@app.post("/api/execute")
def execute_prompt(req: RouteRequest):
    """SSE stream: a `meta` event (routing decision, pipeline), then `delta`
    events with response text, then `done` (or `error`)."""
    decision, available, fallback_from = _decide(req)

    def sse(obj) -> str:
        return f"data: {json.dumps(obj)}\n\n"

    def event_stream():
        pipeline = None
        exec_prompt = req.prompt

        if not available:
            yield sse({"type": "meta", "decision": decision.to_dict(),
                       "fallback_from": fallback_from, "pipeline": None})
            yield sse({"type": "error", "message":
                       "No model API keys provided. Add at least one key "
                       "(Anthropic, OpenAI, or Google) in the API keys panel — "
                       "keys stay in your browser."})
            return

        if req.search:
            try:
                findings, backend = providers.web_search(req.prompt, req.keys)
                exec_prompt = providers.augment_with_findings(req.prompt, findings)
                pipeline = f"{backend} → {decision.model_name}"
            except providers.ProviderError as e:
                yield sse({"type": "meta", "decision": decision.to_dict(),
                           "fallback_from": fallback_from, "pipeline": None})
                yield sse({"type": "error", "message": f"Search failed: {e}"})
                return

        yield sse({"type": "meta", "decision": decision.to_dict(),
                   "fallback_from": fallback_from, "pipeline": pipeline})

        try:
            api_key = (req.keys.get(decision.provider) or "").strip()
            for chunk in providers.execute_stream(
                decision.provider, decision.model_id, exec_prompt, api_key
            ):
                yield sse({"type": "delta", "text": chunk})
            yield sse({"type": "done"})
        except providers.ProviderError as e:
            yield sse({"type": "error", "message": str(e)})
        except Exception as e:
            yield sse({"type": "error", "message": f"{type(e).__name__}: {e}"})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/benchmarks")
def get_benchmarks():
    return router.load_benchmarks()


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
