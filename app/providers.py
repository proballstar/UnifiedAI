"""Provider adapters — stream responses from the model the router chose.

BYOK: every function takes the API key as an argument (sent per-request by
the browser). Keys are never read from server env and never stored.
"""

from __future__ import annotations

import json

import httpx


class ProviderError(Exception):
    pass


# ---------------------------------------------------------------------------
# Model execution (streaming generators yielding text chunks)
# ---------------------------------------------------------------------------

def stream_anthropic(model_id: str, prompt: str, api_key: str):
    import anthropic

    client = anthropic.Anthropic(api_key=api_key)
    with client.messages.stream(
        model=model_id,
        max_tokens=64000,
        thinking={"type": "adaptive"},
        messages=[{"role": "user", "content": prompt}],
    ) as stream:
        for text in stream.text_stream:
            yield text
        message = stream.get_final_message()
    if message.stop_reason == "refusal":
        raise ProviderError("The model declined this request (refusal).")


def stream_openai(model_id: str, prompt: str, api_key: str):
    with httpx.stream(
        "POST",
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": model_id,
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
        },
        timeout=300,
    ) as resp:
        if resp.status_code != 200:
            resp.read()
            raise ProviderError(
                f"OpenAI API error {resp.status_code}: {resp.text[:300]}"
            )
        for line in resp.iter_lines():
            if not line.startswith("data: "):
                continue
            payload = line[6:].strip()
            if payload == "[DONE]":
                break
            try:
                delta = json.loads(payload)["choices"][0].get("delta", {})
            except (json.JSONDecodeError, KeyError, IndexError):
                continue
            if delta.get("content"):
                yield delta["content"]


def stream_google(model_id: str, prompt: str, api_key: str):
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model_id}:streamGenerateContent?alt=sse"
    )
    with httpx.stream(
        "POST",
        url,
        headers={"x-goog-api-key": api_key},
        json={"contents": [{"parts": [{"text": prompt}]}]},
        timeout=300,
    ) as resp:
        if resp.status_code != 200:
            resp.read()
            raise ProviderError(
                f"Gemini API error {resp.status_code}: {resp.text[:300]}"
            )
        for line in resp.iter_lines():
            if not line.startswith("data: "):
                continue
            try:
                chunk = json.loads(line[6:])
                parts = chunk["candidates"][0]["content"]["parts"]
            except (json.JSONDecodeError, KeyError, IndexError):
                continue
            for part in parts:
                if part.get("text"):
                    yield part["text"]


STREAMERS = {
    "anthropic": stream_anthropic,
    "openai": stream_openai,
    "google": stream_google,
}


def execute_stream(provider: str, model_id: str, prompt: str, api_key: str):
    fn = STREAMERS.get(provider)
    if fn is None:
        raise ProviderError(f"Unknown provider: {provider}")
    if not api_key:
        raise ProviderError(f"No API key provided for {provider}.")
    return fn(model_id, prompt, api_key)


# ---------------------------------------------------------------------------
# Web search (Tavily -> Brave -> DuckDuckGo)
# ---------------------------------------------------------------------------

def tavily_search(query: str, api_key: str) -> str:
    """Tavily — a search API built for LLM consumption."""
    resp = httpx.post(
        "https://api.tavily.com/search",
        json={"api_key": api_key, "query": query, "max_results": 8},
        timeout=30,
    )
    if resp.status_code != 200:
        raise ProviderError(f"Tavily error {resp.status_code}: {resp.text[:300]}")
    results = resp.json().get("results") or []
    if not results:
        raise ProviderError("Tavily returned no results.")
    return "\n".join(
        f"- {r.get('title', '')}\n  {r.get('url', '')}\n  {r.get('content', '')[:400]}"
        for r in results
    )


def brave_search(query: str, api_key: str) -> str:
    resp = httpx.get(
        "https://api.search.brave.com/res/v1/web/search",
        params={"q": query, "count": 8},
        headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
        timeout=30,
    )
    if resp.status_code != 200:
        raise ProviderError(
            f"Brave Search error {resp.status_code}: {resp.text[:300]}"
        )
    results = (resp.json().get("web") or {}).get("results") or []
    if not results:
        raise ProviderError("Brave Search returned no results.")
    lines = []
    for r in results:
        age = f" ({r['age']})" if r.get("age") else ""
        lines.append(
            f"- {r.get('title', '')}{age}\n  {r.get('url', '')}\n  {r.get('description', '')}"
        )
    return "\n".join(lines)


def ddg_search(query: str) -> str:
    """Keyless search via DuckDuckGo (ddgs library) — the zero-setup default.
    May be rate-limited on shared serverless egress IPs; keyed backends above
    are preferred in production."""
    from ddgs import DDGS

    results = DDGS().text(query, max_results=8)
    if not results:
        raise ProviderError("DuckDuckGo returned no results.")
    return "\n".join(
        f"- {r.get('title', '')}\n  {r.get('href', '')}\n  {r.get('body', '')[:400]}"
        for r in results
    )


def web_search(query: str, keys: dict) -> tuple:
    """Try search backends in order of quality: Tavily (if keyed) -> Brave
    (if keyed) -> DuckDuckGo (keyless). Returns (findings, backend_label)."""
    chain = []
    if keys.get("tavily"):
        chain.append((lambda q: tavily_search(q, keys["tavily"]), "Tavily search"))
    if keys.get("brave"):
        chain.append((lambda q: brave_search(q, keys["brave"]), "Brave Search"))
    chain.append((ddg_search, "DuckDuckGo search"))

    errors = []
    for fn, label in chain:
        try:
            return fn(query), label
        except Exception as e:
            errors.append(f"{label}: {e}")
    raise ProviderError("All search backends failed — " + " | ".join(errors)[:500])


def augment_with_findings(prompt: str, findings: str) -> str:
    return (
        f"{prompt}\n\n"
        "<web_search_findings>\n"
        f"{findings}\n"
        "</web_search_findings>\n\n"
        "Answer using the web search findings above where relevant; cite "
        "their sources. If the findings are insufficient, say what's missing."
    )
