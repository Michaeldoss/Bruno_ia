import hashlib
import json
import unittest
from unittest.mock import patch
import httpx
from app.services.knowledge_evidence import evidence_is_current
from app.services.saved_audio_context import saved_audio_sources
from app.services import company_knowledge as knowledge
from app.services import crm_inbox_client as inbox
from app.services.memory_context import format_memory_context

ORG = "10000000-0000-0000-0000-000000000001"
CONV = "20000000-0000-0000-0000-000000000002"
MID = "30000000-0000-0000-0000-000000000003"
TID = "40000000-0000-0000-0000-000000000004"
TEXT = "O prazo pedido ainda nao foi aprovado."


class SavedKnowledgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_subject_filter_precedes_database_limit(self):
        value = knowledge.subject_filter('máquina preço),org_id.neq.alheio')
        self.assertIn('title.ilike.*máquina*', value)
        self.assertIn('title.ilike.*maquina*', value)
        self.assertNotIn('org_id.neq', value)
        self.assertIsNone(knowledge.subject_filter('como você pode'))
        row = {'id': TID, 'org_id': ORG, 'title': 'Máquina: instalação',
               'content': 'Confirmar instalação.', 'source_type': 'manual', 'tags': ['maquina']}
        def handler(req):
            self.assertEqual(req.url.params['limit'], '30')
            self.assertIn('title.ilike.*máquina*', req.url.params['or'])
            self.assertEqual(req.url.params['org_id'], 'eq.'+ORG)
            return httpx.Response(200, json=[row])
        factory = httpx.AsyncClient
        with patch.object(knowledge, 'SUPABASE_KEY', 'synthetic'), patch.object(
            knowledge.httpx, 'AsyncClient', side_effect=lambda **kw: factory(transport=httpx.MockTransport(handler), **kw)):
            self.assertIn(row['title'], await knowledge.approved_knowledge_context('Preciso máquina', org_id=ORG))

    async def test_saved_study_audio_is_verified_without_transcribing(self):
        for mode in ('ok', 'changed', 'media_changed', 'deleted', 'wrong_message', 'duplicate', 'missing_proof'):
            with self.subTest(mode=mode):
                source = {'version': 3, 'org_id': ORG, 'conversation_id': CONV,
                          'evidence': [{'id': MID, 'sha256': hashlib.sha256(b'[audio]').hexdigest()}],
                          'study_review': {'study_id': TID, 'job_id': TID, 'evidence': [{
                              'message_id': MID, 'sha256': hashlib.sha256(TEXT.encode()).hexdigest(),
                              'media_sha256': hashlib.sha256(b'https://test/audio.ogg').hexdigest()}]}}
                if mode == 'missing_proof':
                    source['study_review']['evidence'] = []
                row = {'org_id': ORG, 'source_type': 'conversation_candidate', 'source_reference': json.dumps(source)}
                def handler(req):
                    p = req.url.params
                    self.assertEqual(p['org_id'], 'eq.'+ORG)
                    if req.url.path.endswith('conversations'):
                        data = [{'id': CONV}]
                    elif req.url.path.endswith('crm_history_study_sources'):
                        self.assertEqual(p['conversation_id'], 'eq.'+CONV)
                        self.assertEqual(p['study_id'], 'eq.'+TID)
                        self.assertEqual(p['job_id'], 'eq.'+TID)
                        self.assertEqual(p['status'], 'eq.read')
                        self.assertEqual(p['kind'], 'eq.audio')
                        data = [{'message_id': CONV if mode == 'wrong_message' else MID,
                                 'source_text': 'alterado' if mode == 'changed' else TEXT}]
                        if mode == 'duplicate':
                            data *= 2
                    elif p['select'] == 'id,media_url':
                        self.assertEqual(p['deleted_at'], 'is.null')
                        self.assertEqual(p['is_internal_note'], 'eq.false')
                        data = [] if mode == 'deleted' else [{'id': MID, 'media_url':
                            'https://test/changed' if mode == 'media_changed' else 'https://test/audio.ogg'}]
                    else:
                        data = [{'id': MID, 'content': '[audio]'}]
                    return httpx.Response(200, json=data)
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    self.assertEqual(await evidence_is_current(client, 'https://test', {}, row, org_id=ORG), mode == 'ok')

    async def test_audio_evidence_rechecks_hash_retention_and_tenant(self):
        for mode in ("ok", "changed", "deleted", "wrong_message"):
            with self.subTest(mode=mode):
                source = {"version": 2, "org_id": ORG, "conversation_id": CONV,
                          "evidence": [{"id": MID, "sha256": hashlib.sha256(b"[audio]").hexdigest()}],
                          "audio_review": {"evidence": [{"id": TID, "message_id": MID,
                             "sha256": hashlib.sha256(TEXT.encode()).hexdigest()}]}}
                row = {"org_id": ORG, "source_type": "conversation_candidate",
                       "source_reference": json.dumps(source)}
                def handler(req):
                    p = req.url.params
                    self.assertEqual(p["org_id"], "eq."+ORG)
                    if req.url.path.endswith("conversations"):
                        data = [{"id": CONV}]
                    elif req.url.path.endswith("messages"):
                        self.assertEqual(p["deleted_at"], "is.null")
                        self.assertEqual(p["is_internal_note"], "eq.false")
                        data = [] if mode == "deleted" else [{"id": MID, "content": "[audio]"}]
                    else:
                        self.assertEqual(p["status"], "eq.completed")
                        data = [{"id": TID, "message_id": CONV if mode == "wrong_message" else MID,
                                 "transcription": TEXT+"altered" if mode == "changed" else TEXT}]
                    return httpx.Response(200, json=data)
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    self.assertEqual(await evidence_is_current(client, "https://test", {}, row, org_id=ORG),
                                     mode == "ok")

    async def test_version_two_requires_audio_proof(self):
        row = {"org_id": ORG, "source_type": "conversation_candidate",
               "source_reference": json.dumps({"version": 2, "org_id": ORG,
                   "conversation_id": CONV, "evidence": [{"id": MID, "sha256": "0"*64}]})}
        self.assertFalse(await evidence_is_current(None, "", {}, row, org_id=ORG))

    async def audio(self, *, deleted=False, foreign=False, long=False):
        def handler(req):
            self.assertEqual(req.method, "GET")
            self.assertEqual(req.url.params["org_id"], "eq."+ORG)
            self.assertEqual(req.url.params["conversation_id"], "in.("+CONV+")")
            if req.url.path.endswith("audio_transcriptions"):
                data = [{"id": TID, "org_id": CONV if foreign else ORG, "conversation_id": CONV,
                         "message_id": MID, "transcription": "x"*2001 if long else TEXT}]
            else:
                self.assertEqual(req.url.params["deleted_at"], "is.null")
                self.assertEqual(req.url.params["is_internal_note"], "eq.false")
                data = [] if deleted else [{"id": MID, "conversation_id": CONV,
                         "is_from_contact": True, "created_at": "2026-11-20"}]
            return httpx.Response(200, json=data)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await saved_audio_sources(client, "https://test", {}, org_id=ORG, conversation_ids=[CONV])

    async def test_saved_audio_is_read_only_and_attributed(self):
        sources = await self.audio()
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["transcript"], TEXT)
        self.assertEqual(sources[0]["speaker"], "customer")
        self.assertFalse(sources[0]["coverage"]["complete"])

    async def test_deleted_foreign_and_oversized_audio_are_omitted(self):
        for kwargs in ({"deleted": True}, {"foreign": True}, {"long": True}):
            self.assertEqual(await self.audio(**kwargs), [])

    async def test_unrelated_question_does_not_load_commercial_reference(self):
        row = {"id": TID, "org_id": ORG, "title": "Negociacao prazo pagamento",
               "product": "tinta branca", "content": "Nao reutilize dados de outro cadastro.",
               "source_type": "manual", "tags": ["boleto", "parcelamento"]}
        def handler(req):
            self.assertEqual(req.url.params["approval_status"], "eq.approved")
            self.assertEqual(req.url.params["is_active"], "eq.true")
            return httpx.Response(200, json=[row])
        factory = httpx.AsyncClient
        with patch.object(knowledge, "SUPABASE_KEY", "synthetic"), patch.object(
            knowledge.httpx, "AsyncClient", side_effect=lambda **kw: factory(transport=httpx.MockTransport(handler), **kw)):
            self.assertEqual(await knowledge.approved_knowledge_context(
                "Quero cancelar meu cadastro e apagar meus dados", org_id=ORG), "")
            self.assertIn("Negociacao", await knowledge.approved_knowledge_context(
                "Qual o prazo de pagamento no boleto?", org_id=ORG))

    async def test_audio_available_when_supervisor_has_no_analysis(self):
        def handler(req):
            self.assertEqual(req.url.params["org_id"], "eq."+ORG)
            table = req.url.path.split("/")[-1]
            data = {"contacts": [{"id": TID}], "conversations": [{"id": CONV}],
                    "audio_transcriptions": [{"id": TID, "org_id": ORG, "conversation_id": CONV,
                       "message_id": MID, "transcription": TEXT}],
                    "messages": [{"id": MID, "conversation_id": CONV, "is_from_contact": True,
                       "created_at": "2026-11-20"}], "conversation_ai_memory": []}[table]
            return httpx.Response(200, json=data)
        factory = httpx.AsyncClient
        with patch.object(inbox, "SUPABASE_KEY", "synthetic"), patch.object(
            inbox.httpx, "AsyncClient", side_effect=lambda **kw: factory(transport=httpx.MockTransport(handler), **kw)):
            result = await inbox.buscar_memoria_ia("5547999999999", org_id=ORG)
        self.assertEqual(result["sources"][0]["transcript"], TEXT)
        self.assertFalse(result["retrieval_complete"])
        self.assertIn("insistencia", format_memory_context(result))

    def test_audio_keeps_space_when_summary_budget_is_full(self):
        result = format_memory_context({"sources": [{"summary": "x"*11900},
            {"source_type": "saved_audio_transcript", "transcript": TEXT}]})
        self.assertIn(TEXT, result)


if __name__ == "__main__":
    unittest.main()
