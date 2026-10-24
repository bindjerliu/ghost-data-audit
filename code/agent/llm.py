"""Thin Claude client: structured JSON calls, disk cache, token/cost accounting.

* Credentials come from the environment (ANTHROPIC_API_KEY); nothing is hard-coded.
* Every response is cached on disk keyed by (model, prompt, payload hash), so
  re-running the pipeline is free and deterministic.
* Usage of every live call is recorded so evaluation/usage_report.md can be
  generated from the run that produced output.csv.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time

DEFAULT_MODEL = os.environ.get("AUDIT_MODEL", "claude-opus-5-5")
# USD per 1M tokens (input, output) - Anthropic first-party list prices.
PRICING = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-1": (10.00, 50.00),
}


class LLM:
    def __init__(self, cache_path: str, model: str = DEFAULT_MODEL, offline: bool = False):
        self.model = model
        self.cache_path = cache_path
        self.cache = {}
        if os.path.exists(cache_path):
            self.cache = json.load(open(cache_path, encoding="utf-8"))
        self.offline = offline
        self.client = None
        self.calls = []  # usage records of live calls in this run
        self.cache_hits = 0

    @property
    def available(self) -> bool:
        if self.offline:
            return False
        if self.client is None:
            if not os.environ.get("ANTHROPIC_API_KEY") and not os.environ.get("ANTHROPIC_AUTH_TOKEN"):
                return False
            try:
                import anthropic  # noqa: F401
            except ImportError:
                return False
            import anthropic
            self.client = anthropic.Anthropic(max_retries=4)
        return True

    def _key(self, purpose, system, content, schema):
        h = hashlib.sha256(json.dumps([self.model, purpose, system, content, schema], sort_keys=True,
                                      ensure_ascii=False).encode()).hexdigest()
        return f"{purpose}:{h[:24]}"

    def save(self):
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        tmp = self.cache_path + ".tmp"
        json.dump(self.cache, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, self.cache_path)

    def json_call(self, purpose: str, system: str, content: list, schema: dict,
                  effort: str = "low", max_tokens: int = 16000):
        """Return parsed JSON matching `schema`, or None when no model is reachable."""
        key = self._key(purpose, system, content, schema)
        if key in self.cache:
            self.cache_hits += 1
            return self.cache[key]["result"]
        if not self.available:
            return None
        import anthropic
        params = dict(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        )
        t0 = time.time()
        try:
            try:
                # Server-side refusal fallback keeps a policy false-positive from dropping a case.
                resp = self.client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                                        fallbacks="default", **params)
            except anthropic.BadRequestError as e:
                if "credit balance" in str(e).lower():
                    raise
                resp = self.client.messages.create(**params)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.BadRequestError) as e:
            # Account-level problems (no credit, bad key) will not fix themselves: go offline
            # for the rest of the run and let the deterministic fallbacks take over.
            print(f"[llm] API unavailable ({type(e).__name__}): {str(e)[:160]} -> continuing offline")
            self.offline = True
            return None
        except anthropic.APIError as e:
            print(f"[llm] call failed for {purpose} ({type(e).__name__}); using fallback for this item")
            return None
        if resp.stop_reason == "refusal":
            return None
        text = next(b.text for b in resp.content if b.type == "text")
        try:
            result = json.loads(text)
        except json.JSONDecodeError:
            return None
        u = resp.usage
        rec = {"purpose": purpose, "model": resp.model, "input_tokens": u.input_tokens,
               "output_tokens": u.output_tokens,
               "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
               "seconds": round(time.time() - t0, 2)}
        self.calls.append(rec)
        self.cache[key] = {"result": result, "usage": rec}
        self.save()
        return result

    # helpers for multimodal content blocks
    @staticmethod
    def image_block(path):
        data = base64.standard_b64encode(open(path, "rb").read()).decode()
        return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}

    @staticmethod
    def pdf_block(path):
        data = base64.standard_b64encode(open(path, "rb").read()).decode()
        return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}

    def usage_summary(self, include_cached=True):
        """Aggregate usage. Cached entries are counted as the cost of producing them."""
        recs = list(self.calls)
        if include_cached:
            seen = {id(r) for r in recs}
            for v in self.cache.values():
                if id(v["usage"]) not in seen and v.get("usage"):
                    recs.append(v["usage"])
        return recs


def cost(model, inp, out):
    pin, pout = PRICING.get(model.split("@")[0], PRICING["claude-opus-5-5"])
    return inp / 1e6 * pin + out / 1e6 * pout
