"""OpenAI-only text transport for Bruno's existing conversation contracts.

No Anthropic SDK, credentials, endpoints, or fallback provider. The small response
adapter preserves existing memory/lead parsing while all requests use Responses.
"""
from types import SimpleNamespace
import asyncio
import math
import httpx

PRICES = {"gpt-5-mini": (0.25, 0.025, 2.0), "gpt-5-nano": (0.05, 0.005, 0.40)}


class GenerationUnavailable(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def check_budget(estimated_usd):
    from app.services.usage_tracker import custo_anthropic_mes_atual, TETO_MENSAL_ANTHROPIC_USD
    used = custo_anthropic_mes_atual(usar_cache=False, falhar_em_erro=True)
    if not math.isfinite(used) or used + estimated_usd > TETO_MENSAL_ANTHROPIC_USD:
        raise GenerationUnavailable("monthly_budget_exhausted")


def record_usage(model, usage, agent, search_calls=0):
    from app.models.database import SessionLocal, UsageLog
    incoming = int(usage.get("input_tokens", 0))
    outgoing = int(usage.get("output_tokens", 0))
    cached = min(incoming, int((usage.get("input_tokens_details") or {}).get("cached_tokens", 0)))
    normal_price, cache_price, output_price = PRICES[model]
    cost = ((incoming - cached) * normal_price + cached * cache_price + outgoing * output_price) / 1_000_000
    # Web search: $10/1,000 calls, plus model tokens recorded above.
    cost += search_calls * 0.01
    db = SessionLocal()
    try:
        db.add(UsageLog(agente=agent, servico="openai", model=model,
                       input_tokens=incoming, output_tokens=outgoing,
                       cache_creation_tokens=0, cache_read_tokens=cached,
                       quantidade=search_calls, custo_usd=round(cost, 8)))
        db.commit()
    finally:
        db.close()


class OpenAITextClient:
    def __init__(self, api_key, agent="bruno", transport=None):
        self.api_key = api_key
        self.agent = agent
        self.transport = transport
        self.messages = self

    async def create(self, *, model, messages, max_tokens=1024, system="", temperature=None, tools=None):
        if model not in PRICES:
            raise GenerationUnavailable("unsupported_openai_model")
        if not self.api_key or self.api_key == "stub":
            raise GenerationUnavailable("openai_not_configured")
        if not isinstance(system, str):
            system = "\n".join(part["text"] for part in system)
        output_limit = max(2048, max_tokens * 4)
        payload = {"model": model, "store": False, "max_output_tokens": output_limit,
                   "reasoning": {"effort": "minimal"},
                   "input": [{"role": "system", "content": system}, *messages]}
        if tools:
            # Existing caller requests public technical search. Never silently
            # replace a grounded search with the model's unverified recollection.
            if any(t.get("name") != "web_search" for t in tools):
                raise GenerationUnavailable("unsupported_tool")
            payload.update(tools=[{"type": "web_search", "search_context_size": "low"}], max_tool_calls=2)
            payload["reasoning"] = {"effort": "low"}
        estimate = (len(str(payload)) * PRICES[model][0] + output_limit * PRICES[model][2]) / 1_000_000
        await asyncio.to_thread(check_budget, estimate + (0.02 if tools else 0))
        async with httpx.AsyncClient(transport=self.transport, timeout=25.0, follow_redirects=False) as client:
            response = await client.post("https://api.openai.com/v1/responses",
                                         headers={"Authorization": "Bearer " + self.api_key}, json=payload)
        if response.is_error:
            try:
                code = str(response.json().get("error", {}).get("code") or "provider_http_error")
            except (ValueError, AttributeError):
                code = "provider_http_error"
            # Never include credentials, input data or upstream error bodies in logs.
            raise GenerationUnavailable(code)
        data = response.json()
        usage = data.get("usage") or {}
        search_calls = sum(x.get("type") == "web_search_call" for x in data.get("output", []))
        await asyncio.to_thread(record_usage, model, usage, self.agent, search_calls)
        if data.get("status") != "completed":
            raise GenerationUnavailable("incomplete_response")
        text = "".join(part.get("text", "") for item in data.get("output", [])
                       if item.get("type") == "message" for part in item.get("content", [])
                       if part.get("type") == "output_text").strip()
        if not text:
            raise GenerationUnavailable("empty_or_refused_response")
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=usage.get("input_tokens", 0),
                                   output_tokens=usage.get("output_tokens", 0), cache_creation_input_tokens=0,
                                   cache_read_input_tokens=(usage.get("input_tokens_details") or {}).get("cached_tokens", 0)))
