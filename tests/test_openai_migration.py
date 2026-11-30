import ast
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import httpx

from app.services.openai_provider import OpenAITextClient, GenerationUnavailable, record_usage
from app.services.ai_failure import failure_reply, FAILURE_REPLY
from app.models.database import Base, Conversation, UsageLog


def completed(text="Olá! Qual tinta você procura?"):
    return {"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 30,
            "input_tokens_details": {"cached_tokens": 20}},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, response, status=200, **kwargs):
        requests = []
        def handler(request):
            requests.append(request)
            return httpx.Response(status, json=response)
        client = OpenAITextClient("test-openai", transport=httpx.MockTransport(handler))
        with patch("app.services.openai_provider.check_budget") as guard, patch("app.services.openai_provider.record_usage") as meter:
            result = await client.messages.create(model="gpt-5-mini", system="Regras da Doss",
                messages=[{"role":"user", "content":"Oi"}, {"role":"assistant", "content":"Olá"},
                          {"role":"user", "content":"Tinta DTF branca"}], **kwargs)
        return result, requests, guard, meter

    async def test_preserves_history_and_uses_only_openai(self):
        result, requests, guard, meter = await self.request(completed())
        self.assertEqual(len(requests), 1)
        self.assertEqual(str(requests[0].url), "https://api.openai.com/v1/responses")
        body = json.loads(requests[0].content)
        self.assertFalse(body["store"])
        self.assertEqual([x["role"] for x in body["input"]], ["system","user","assistant","user"])
        self.assertEqual(body["input"][-1]["content"], "Tinta DTF branca")
        self.assertNotIn("temperature", body)
        self.assertEqual(result.content[0].text, "Olá! Qual tinta você procura?")
        guard.assert_called_once()
        meter.assert_called_once()

    async def test_quota_does_not_retry_or_switch_provider(self):
        with self.assertRaises(GenerationUnavailable) as error:
            await self.request({"error":{"code":"insufficient_quota","message":"secret upstream details"}},429)
        self.assertEqual(str(error.exception), "insufficient_quota")

    async def test_rejects_truncation_and_refusal(self):
        for data in [dict(completed(),status="incomplete"), completed("")]:
            with self.subTest(data=data), self.assertRaises(GenerationUnavailable):
                await self.request(data)

    async def test_public_search_stays_grounded(self):
        _, requests, _, _ = await self.request(completed(),tools=[{"name":"web_search"}])
        body=json.loads(requests[0].content)
        self.assertEqual(body["tools"][0]["type"],"web_search")
        self.assertEqual(body["max_tool_calls"],2)
        self.assertEqual(body["reasoning"]["effort"],"low")

    async def test_budget_failure_prevents_network(self):
        def forbidden(request):
            self.fail("budget exhaustion must not call the provider")
        client=OpenAITextClient("test",transport=httpx.MockTransport(forbidden))
        with patch("app.services.openai_provider.check_budget",side_effect=GenerationUnavailable("monthly_budget_exhausted")):
            with self.assertRaises(GenerationUnavailable):
                await client.create(model="gpt-5-mini",messages=[])


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.engine=create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.factory=sessionmaker(bind=self.engine)

    def tearDown(self):
        self.engine.dispose()

    def test_fallback_survives_new_sessions_and_resets_after_recovery(self):
        with self.factory() as db:
            self.assertEqual(failure_reply(db,"customer-a"),[FAILURE_REPLY])
        with self.factory() as db:
            self.assertEqual(failure_reply(db,"customer-a"),[])
            self.assertEqual(failure_reply(db,"customer-b"),[FAILURE_REPLY])
            db.add(Conversation(phone="customer-a",role="assistant",content="Resposta real"))
            db.commit()
            self.assertEqual(failure_reply(db,"customer-a"),[FAILURE_REPLY])

    def test_openai_cost_is_not_logged_as_anthropic(self):
        with patch("app.models.database.SessionLocal",self.factory):
            record_usage("gpt-5-mini",completed()["usage"],"bruno",1)
        with self.factory() as db:
            row=db.query(UsageLog).one()
            self.assertEqual(row.servico,"openai")
            self.assertEqual(row.cache_read_tokens,20)
            self.assertAlmostEqual(row.custo_usd, .0100805)

    def test_no_anthropic_sdk_in_runtime(self):
        root=Path(__file__).parents[1]
        for path in (root/"app").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node,ast.ImportFrom):
                    self.assertNotEqual(node.module,"anthropic",str(path))
                if isinstance(node,ast.Import):
                    self.assertNotIn("anthropic",[x.name for x in node.names],str(path))
        self.assertNotIn("anthropic==",(root/"requirements.txt").read_text())
