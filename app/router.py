"""Task classification and benchmark-based model selection."""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

BENCHMARKS_PATH = Path(__file__).resolve().parent.parent / "benchmarks.json"

# Keyword/pattern signals for the heuristic classifier. Each hit adds its
# weight to the category's score; the highest-scoring category wins.
CATEGORY_SIGNALS: dict[str, list[tuple[str, float]]] = {
    "coding": [
        (r"\b(code|coding|program|script|function|class|method|bug|debug|refactor|compile|stack trace|traceback|exception|unit test|regex|algorithm|api endpoint|pull request|repo|repository)\b", 2.0),
        (r"\b(python|javascript|typescript|java|c\+\+|c#|rust|golang|\bgo\b|sql|html|css|react|node|django|flask|fastapi|kubernetes|docker|git)\b", 2.0),
        (r"```", 3.0),
        (r"\b(implement|fix|optimi[sz]e|write)\b.*\b(function|code|script|program|query|test)\b", 2.5),
    ],
    "math": [
        (r"\b(math|equation|integral|derivative|calculus|algebra|geometry|theorem|proof|prove|probability|statistics|matrix|vector|polynomial|prime|factorial)\b", 2.5),
        (r"\b(solve|calculate|compute|evaluate)\b", 1.5),
        (r"[0-9]+\s*[\+\-\*/\^=]\s*[0-9]+", 2.0),
        (r"\b(sum|product|limit|converge|infinite series)\b", 1.5),
    ],
    "reasoning": [
        (r"\b(why|explain|analy[sz]e|compare|evaluate|reason|logic|logical|deduce|infer|implication|trade-?offs?|pros and cons)\b", 1.5),
        (r"\b(step[- ]by[- ]step|think through|puzzle|riddle|strategy|decision|hypothesis)\b", 2.0),
        (r"\b(physics|chemistry|biology|philosophy|economics)\b", 1.5),
        # Speculative / future / hypothetical questions need reasoning, not a
        # quick-lookup model.
        (r"\b(predict|predictions?|forecast|speculat\w+|hypothetical(ly)?|scenario)\b", 2.5),
        (r"\b(what (would|will|might|could) happen|what if|suppose|imagine if)\b", 2.5),
        (r"\b(who|what|which|when)\b.{0,40}\b(will|would|might|could)\b.{0,40}\b(win|happen|become|change|look like|be next)\b", 2.5),
        (r"\b(in|by) (the )?(future|next (decade|century|year)|20[3-9][0-9])\b", 2.0),
    ],
    "creative_writing": [
        (r"\b(story|poem|poetry|haiku|novel|fiction|essay|blog post|article|screenplay|lyrics|joke|creative|imagine)\b", 2.5),
        (r"\b(write|compose|draft)\b.*\b(story|poem|song|letter|speech|caption|tagline|copy|post)\b", 3.0),
        (r"\b(tone|voice|style|witty|funny|emotional|persuasive)\b", 1.5),
    ],
    "summarization": [
        (r"\b(summari[sz]e|summary|tl;?dr|condense|shorten|key points|main ideas|extract|bullet points?)\b", 3.0),
        (r"\b(rewrite|paraphrase|simplify)\b", 2.0),
    ],
    "long_context": [
        (r"\b(entire (book|codebase|document|repo)|long document|hundreds of pages|whole file|transcript|full report)\b", 3.0),
    ],
    "vision": [
        (r"\b(image|photo|picture|screenshot|diagram|chart|graph|figure|logo|drawing)\b", 2.5),
        (r"\b(look at|describe|what('s| is) in|read) (this|the) (image|photo|picture|screenshot|chart)\b", 3.0),
    ],
    "simple_fast": [
        (r"^\s*(hi|hello|hey|thanks|thank you)\b", 3.0),
        (r"\b(what is|who is|when did|where is|define|meaning of)\b", 1.5),
        (r"\b(quick question|briefly|one word|yes or no)\b", 2.0),
    ],
}

LONG_PROMPT_CHARS = 12_000  # very long input is itself a long-context signal
SHORT_PROMPT_CHARS = 80     # very short input nudges toward simple_fast

# Only generally-available model generations are routing candidates.
# "limited" (invite-only) and superseded ("legacy"/"previous") models in
# benchmarks.json are kept for reference but skipped here.
ROUTABLE_STATUSES = {"current", "preview"}

# Budget levels: how many effective-score points the most expensive candidate
# loses relative to the cheapest. Costs are log-normalized because prices span
# ~$0.25 to $50 per MTok. Weighted on the view that capability gaps between
# frontier models are smaller than the (often 10-40x) price gaps — so cost
# counts heavily everywhere except "best".
BUDGET_WEIGHTS = {
    "best": 0.0,       # pure capability, ignore cost
    "premium": 10.0,   # frontier quality, but a big price gap can flip near-peers
    "balanced": 35.0,  # cost weighs roughly as much as typical capability spread
    "economy": 60.0,   # cheapest capable model wins almost always
}

# Blended $/MTok assuming a typical 3:1 input:output token ratio.
def blended_cost(model: dict) -> float | None:
    cost = model.get("cost") or {}
    inp, out = cost.get("input"), cost.get("output")
    if inp is None or out is None:
        return None
    return (3 * inp + out) / 4


@dataclass
class RoutingDecision:
    category: str
    category_description: str
    category_benchmarks: list[str]
    model_id: str
    model_name: str
    provider: str
    score: float
    effective_score: float
    budget: str
    classifier: str  # "heuristic" or "llm"
    ranking: list[dict] = field(default_factory=list)
    signals: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "category": self.category,
            "category_description": self.category_description,
            "category_benchmarks": self.category_benchmarks,
            "model_id": self.model_id,
            "model_name": self.model_name,
            "provider": self.provider,
            "score": self.score,
            "effective_score": self.effective_score,
            "budget": self.budget,
            "classifier": self.classifier,
            "ranking": self.ranking,
            "signals": self.signals,
        }


def load_benchmarks() -> dict:
    with open(BENCHMARKS_PATH) as f:
        return json.load(f)


def classify_heuristic(prompt: str) -> tuple[str, dict[str, float]]:
    """Score the prompt against each category's keyword signals."""
    text = prompt.lower()
    scores: dict[str, float] = {cat: 0.0 for cat in CATEGORY_SIGNALS}

    for category, signals in CATEGORY_SIGNALS.items():
        for pattern, weight in signals:
            hits = len(re.findall(pattern, text))
            if hits:
                # First hit counts fully; repeats add diminishing extra weight
                scores[category] += weight + 0.5 * weight * min(hits - 1, 3)

    if len(prompt) > LONG_PROMPT_CHARS:
        scores["long_context"] += 4.0
    if len(prompt) < SHORT_PROMPT_CHARS and max(scores.values()) < 2.0:
        scores["simple_fast"] += 2.0

    best = max(scores, key=lambda c: scores[c])
    if scores[best] == 0.0:
        best = "reasoning"  # sensible general-purpose default
    return best, {k: round(v, 2) for k, v in scores.items() if v > 0}


def classify_llm(prompt: str) -> str | None:
    """Optional higher-accuracy classifier using the Claude API.

    Enabled with USE_LLM_CLASSIFIER=1 and Anthropic credentials.
    Returns None on any failure so the caller falls back to heuristics.
    """
    if os.environ.get("USE_LLM_CLASSIFIER") != "1":
        return None
    try:
        import anthropic

        client = anthropic.Anthropic()
        categories = list(CATEGORY_SIGNALS.keys())
        response = client.messages.create(
            model="claude-opus-4-8",
            max_tokens=16000,
            output_config={"effort": "low"},
            system=(
                "You classify user prompts into exactly one task category. "
                f"Categories: {', '.join(categories)}. "
                "Respond with only the category name."
            ),
            messages=[{"role": "user", "content": prompt[:4000]}],
        )
        text = next(
            (b.text for b in response.content if b.type == "text"), ""
        ).strip().lower()
        return text if text in CATEGORY_SIGNALS else None
    except Exception:
        return None


def route(
    prompt: str,
    budget: str = "best",
    allowed_providers: set[str] | None = None,
) -> RoutingDecision:
    """Classify the prompt, then pick the best model for that task at the
    given budget level (capability score minus a cost penalty)."""
    data = load_benchmarks()

    category, signals = classify_heuristic(prompt)
    classifier = "heuristic"
    llm_category = classify_llm(prompt)
    if llm_category:
        category, classifier = llm_category, "llm"

    models = [
        m for m in data["models"]
        if m.get("status", "current") in ROUTABLE_STATUSES
    ]
    if allowed_providers:
        usable = [m for m in models if m["provider"] in allowed_providers]
        if usable:
            models = usable

    weight = BUDGET_WEIGHTS.get(budget, 0.0)
    costs = {m["id"]: blended_cost(m) for m in models}
    priced = [c for c in costs.values() if c]
    if weight > 0 and priced:
        lo, hi = math.log(min(priced)), math.log(max(priced))
        span = (hi - lo) or 1.0

        def cost_norm(c: float | None) -> float:
            # Unknown cost gets a neutral mid-range penalty
            return 0.5 if c is None else (math.log(c) - lo) / span
    else:
        def cost_norm(c: float | None) -> float:
            return 0.0

    rows = []
    for m in models:
        raw = m["scores"].get(category, 0)
        cost = m.get("cost") or {}
        rows.append(
            {
                "model_id": m["id"],
                "model_name": m["name"],
                "provider": m["provider"],
                "score": raw,
                "effective_score": round(raw - weight * cost_norm(costs[m["id"]]), 1),
                "cost_input": cost.get("input"),
                "cost_output": cost.get("output"),
            }
        )
    ranking = sorted(rows, key=lambda r: r["effective_score"], reverse=True)
    winner = ranking[0]
    cat_info = data["categories"][category]

    return RoutingDecision(
        category=category,
        category_description=cat_info["description"],
        category_benchmarks=cat_info["benchmarks"],
        model_id=winner["model_id"],
        model_name=winner["model_name"],
        provider=winner["provider"],
        score=winner["score"],
        effective_score=winner["effective_score"],
        budget=budget,
        classifier=classifier,
        ranking=ranking,
        signals=signals,
    )
