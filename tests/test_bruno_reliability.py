import ast
import base64
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.api.reset_router import router
from app.services import serasa_client as serasa
from app.services import operator_auth


class SerasaReliabilityTests(unittest.TestCase):
    def request(self, response=None, error=None):
        response = response or Mock(status_code=200)
        with patch.dict(serasa.HEADERS, {'cnpj': 'synthetic', 'key': 'synthetic', 'hash': 'synthetic'}), patch.object(serasa.requests, 'post', return_value=response, side_effect=error) as post:
            result = serasa._consultar_pj_sync('00000000000000', cidade='Joinville')
            self.assertEqual(post.call_count, 1)
            self.assertFalse(post.call_args.kwargs['allow_redirects'])
            return result

    def test_provider_failures_are_not_document_not_found_and_never_retried(self):
        for status in [401, 403, 429, 500, 302]:
            with self.subTest(status=status):
                self.assertEqual(self.request(Mock(status_code=status)), {'error': f'http_{status}'})

    def test_timeout_and_invalid_json_are_safe_errors(self):
        self.assertEqual(self.request(error=requests.Timeout('sensitive input')), {'error': 'provider_timeout'})
        response = Mock(status_code=200); response.json.side_effect = ValueError('secret body')
        self.assertEqual(self.request(response), {'error': 'provider_unavailable'})

    def test_top_level_error_and_empty_responses_are_not_success(self):
        for body in [{'ERROR': 'secret upstream error'}, {'error': 'unauthorized'}, {'reports': []}, None, []]:
            response = Mock(status_code=200); response.json.return_value = body
            self.assertIn('error', self.request(response))

    def test_real_not_found_is_distinct_and_not_retried(self):
        response = Mock(status_code=200); response.json.return_value = {'reports': [{'code': '404', 'message': 'DOCUMENT_NOT_FOUND'}]}
        self.assertEqual(self.request(response), {'error': 'cnpj_nao_encontrado'})

    def test_success_preserves_report_and_rejects_wrong_company(self):
        body = [{'identificationReport': {'companyName': 'Synthetic Co', 'documentNumber': '00000000000000'}, 'score': {'score': 2}}]
        response = Mock(status_code=200); response.json.return_value = body
        self.assertEqual(self.request(response), {'reports': body})
        body[0]['identificationReport']['documentNumber'] = '11111111111111'
        self.assertEqual(self.request(response), {'error': 'document_mismatch'})

    def test_missing_configuration_never_calls_provider(self):
        with patch.dict(serasa.HEADERS, {'key': ''}), patch.object(serasa.requests, 'post') as post:
            self.assertEqual(serasa._consultar_pj_sync('00000000000000'), {'error': 'serasa_not_configured'})
            post.assert_not_called()


class OperatorAccessTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI(); app.include_router(router)
        self.client = TestClient(app)
        self.settings_patch = patch.object(operator_auth, 'get_settings', return_value=SimpleNamespace(BRUNO_API_KEY='synthetic-operator-key'))
        self.settings_patch.start(); self.addCleanup(self.settings_patch.stop)

    def test_legacy_url_token_and_get_cannot_delete(self):
        with patch('app.api.reset_router.SessionLocal') as db:
            self.assertEqual(self.client.get('/reset/synthetic?token=doss2025').status_code, 405)
            self.assertEqual(self.client.post('/reset/synthetic?token=doss2025').status_code, 401)
            self.assertEqual(self.client.get('/lista-phones?token=doss2025').status_code, 401)
            db.assert_not_called()

    def test_basic_auth_cannot_execute_destructive_action(self):
        with patch('app.api.reset_router.SessionLocal') as db:
            self.assertEqual(self.client.post('/reset/synthetic', auth=('admin', 'synthetic-operator-key')).status_code, 401)
            db.assert_not_called()

    def test_authenticated_reset_preserves_operation_and_closes_db(self):
        with patch('app.api.reset_router.SessionLocal') as factory:
            response = self.client.post('/reset/synthetic', headers={'x-bruno-key': 'synthetic-operator-key'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(factory.return_value.query.call_count, 4)
            factory.return_value.commit.assert_called_once()
            factory.return_value.close.assert_called_once()

    def test_dashboard_routes_require_operator(self):
        source = ast.parse((Path(__file__).parents[1] / 'app/main.py').read_text())
        names = {'dashboard_data', 'usage_data'}
        protected = 0
        for node in source.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    text = ast.unparse(decorator)
                    if any('"'+p+'"' in text or "'"+p+"'" in text for p in ['/dashboard', '/monitor', '/api/dashboard-data', '/api/usage-data']):
                        self.assertIn('Depends(require_operator)', text)
                        protected += 1
        self.assertEqual(protected, 4)

    def test_missing_operator_secret_fails_closed(self):
        with patch.object(operator_auth, 'get_settings', return_value=SimpleNamespace(BRUNO_API_KEY='')):
            self.assertEqual(self.client.get('/lista-phones', headers={'x-bruno-key': ''}).status_code, 401)


if __name__ == '__main__':
    unittest.main()
