import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock, Mock
import httpx
from app.services import memory_readiness as readiness
from app.services.history_study import HistoryStudy, _state

ORG = 'dafa7ea5-08c4-44dd-886e-d58905fca38c'


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.settings = SimpleNamespace(OPENAI_API_KEY='synthetic', SUPABASE_SERVICE_ROLE_KEY='synthetic')
        p = patch.object(readiness, 'get_settings', return_value=self.settings)
        p.start(); self.addCleanup(p.stop)

    def test_missing_key_does_not_touch_budget_or_models(self):
        self.settings.OPENAI_API_KEY = 'stub'
        with patch('app.services.crm_memory_service.memory_budget_status') as budget:
            self.assertEqual(readiness.memory_readiness()['reason'], 'openai_not_configured')
            budget.assert_not_called()

    def test_empty_or_invalid_org_is_not_silently_ready(self):
        for value, reason in [('', 'no_organizations_configured'), ('invalid', 'invalid_organization_configuration')]:
            with patch.dict(os.environ, {'CRM_MEMORY_ORG_IDS': value}):
                self.assertEqual(readiness.memory_readiness()['reason'], reason)

    def test_budget_pause_and_scheduled_states_are_distinct(self):
        with patch.dict(os.environ, {'CRM_MEMORY_ORG_IDS': ORG}), patch('app.services.crm_memory_service.memory_budget_status') as budget:
            budget.return_value = {'allowed': False, 'reason': 'memory_monthly_limit'}
            self.assertEqual(readiness.memory_readiness()['state'], 'blocked')
            budget.return_value = {'allowed': True, 'reason': 'available'}
            result = readiness.memory_readiness()
            self.assertEqual(result['state'], 'scheduled')
            self.assertEqual(result['organization_count'], 1)
            self.assertNotIn(ORG, str(result))

    def test_unexpected_errors_never_expose_details(self):
        with patch.dict(os.environ, {'CRM_MEMORY_ORG_IDS': ORG}), patch('app.services.crm_memory_service.memory_budget_status', side_effect=RuntimeError('private value')):
            result = readiness.memory_readiness()
            self.assertEqual(result['reason'], 'memory_initialization_failed')
            self.assertNotIn('private', str(result))


class HistoricalPauseTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_pause_is_reported_without_resuming_or_charging(self):
        settings = SimpleNamespace(SUPABASE_URL='https://example.test', SUPABASE_SERVICE_ROLE_KEY='synthetic')
        budget, record = Mock(), Mock()
        async with httpx.AsyncClient(trust_env=False) as client:
            worker = HistoryStudy(client, settings, budget=budget, record=record, model='gpt-5-mini')
            worker.rpc = AsyncMock(return_value=None)
            worker.rows = AsyncMock(return_value=[{'enabled': False, 'status': 'paused', 'reason': 'paused_by_owner_to_stop_historical_ai_study_and_transcription_costs'}])
            worker.model_read = AsyncMock()
            with patch.dict(os.environ, {'CRM_MEMORY_ORG_IDS': ORG}):
                await worker.tick()
            self.assertEqual(_state['state'], 'paused')
            self.assertEqual(_state['reason'], 'paused_by_owner')
            worker.rpc.assert_awaited_once_with('claim')
            worker.model_read.assert_not_awaited()
            budget.assert_not_called(); record.assert_not_called()
            self.assertEqual(worker.rows.call_args.args[1]['org_id'], 'in.('+ORG+')')

    async def test_resumed_queue_does_not_keep_stale_pause_reason(self):
        settings = SimpleNamespace(SUPABASE_URL='https://example.test', SUPABASE_SERVICE_ROLE_KEY='synthetic')
        async with httpx.AsyncClient(trust_env=False) as client:
            worker = HistoryStudy(client, settings, budget=Mock(), record=Mock(), model='gpt-5-mini')
            worker.rows = AsyncMock(return_value=[{'enabled': True, 'status': 'running'}])
            with patch.dict(os.environ, {'CRM_MEMORY_ORG_IDS': ORG}):
                await worker.idle_status()
            self.assertEqual(_state['state'], 'idle')
            self.assertEqual(_state['reason'], 'awaiting_eligible_work')


if __name__ == '__main__':
    unittest.main()
