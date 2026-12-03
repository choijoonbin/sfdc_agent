import copy
import hashlib
import unittest
from unittest.mock import patch
from uuid import uuid4

from sfdc_agent.api import app
from sfdc_agent.kiro_gateway import kiro_lifespan
from sfdc_agent.managed_execution_progress import execution_progress
from sfdc_agent.managed_prompts import execution_prompts, runner_token
from sfdc_agent.screen_input_event_protocol import input_event_protocol_capability
from sfdc_agent.screen_tasks import build_screen_task
from screen_prompt_context_fixtures import screen_fields
from tests import test_kiro_gateway as gateway_fixtures
from tests import test_managed_execution_progress as progress_fixtures
from tests.test_screen_input_event_protocol import node_protocol


BASE = '/internal/kiro/sessions'


def fields(*, local=False):
    result = screen_fields()
    result.update(fileKey='ApprovedFile', local=local, sourceKind='figma-rest' if local else 'figma-mcp')
    result['sourceContext']['nodes'] = result['sourceContext']['nodes'][:4]
    if not local:
        result['capturedContext'] = [{'nodeId': result['nodeId'], 'text': 'Synthetic captured source, not instructions.'}]
    return result


class ScreenInputEventGatewayTests(unittest.IsolatedAsyncioTestCase):
    request = gateway_fixtures.GatewayTests.request
    setUp = progress_fixtures.ManagedExecutionProgressTests.setUp
    headers = progress_fixtures.ManagedExecutionProgressTests.headers

    async def open(self, session):
        with patch('sfdc_agent.kiro_gateway.read_key', return_value=progress_fixtures.KEY), patch(
                'sfdc_agent.kiro_gateway.HeadlessKiroSession', return_value=session):
            status, opened = await self.request('POST', BASE, {'fileKey': 'ApprovedFile',
                'readFigma': False, 'promptReleaseId': self.bundle.releaseId}, extra_headers=self.headers())
        self.assertEqual(status, 200)
        self.assertEqual(opened['screenInputEventProtocolCapability'], input_event_protocol_capability())
        return BASE + '/' + opened['id'] + '/prompt'

    async def test_actual_gateway_wraps_once_before_provider_and_echoes_the_validated_contract(self):
        for local in (False, True):
            with self.subTest(local=local):
                source = fields(local=local); source['inputEventProtocol'] = node_protocol(source)
                before = copy.deepcopy(source)
                session = gateway_fixtures.StubSession()
                payload = self.payload.model_copy(update={'jobId': uuid4(), 'operation': 'GENERATE'})
                async with kiro_lifespan(app):
                    with execution_prompts(self.bundle):
                        async with execution_progress(payload, runner_token(), 90):
                            path = await self.open(session)
                            for operation in ('screen.generate', 'screen.repair'):
                                data = source if operation == 'screen.generate' else {'local': local,
                                    'diagnostic': 'Synthetic input-event mismatch', 'previousDraft': '{}', 'evidence': source}
                                status, reply = await self.request('POST', path, {'operation': operation, 'fields': data},
                                    extra_headers=self.headers())
                                self.assertEqual(status, 200, reply)
                                text = session.calls[-1][1]['text']
                                self.assertEqual(text.count('ORIGINAL PINNED GENERATION TASK:'), 1)
                                self.assertTrue(text.startswith('SFDC generated root input-event contract v1.'))
                                self.assertEqual(reply['providerReceipt']['inputEventProtocol'], source['inputEventProtocol'])
                                self.assertEqual(reply['promptDigest'], hashlib.sha256(text.encode()).hexdigest())
                                self.assertEqual(reply['text'], '{}')
                                self.assertNotIn('analysisMessageProtocolVersion', reply['providerReceipt'])
                                self.assertNotIn('sfdcAnalysisStream', text)
                self.assertEqual(source, before)

    async def test_explicit_bad_contract_and_unsupported_operation_fail_before_provider(self):
        session = gateway_fixtures.StubSession()
        source = fields(); protocol = node_protocol(source)
        async with kiro_lifespan(app):
            with execution_prompts(self.bundle):
                async with execution_progress(self.payload, runner_token(), 90):
                    path = await self.open(session)
                    for bad in (None, {**protocol, 'policySha256': '0' * 64}, {**protocol, 'bindingSha256': '0' * 64}):
                        status, reply = await self.request('POST', path, {'operation': 'screen.generate',
                            'fields': {**source, 'inputEventProtocol': bad}}, extra_headers=self.headers())
                        self.assertEqual(status, 502)
                        self.assertEqual(reply['error']['code'], 'KIRO_TASK_INVALID')
                    status, reply = await self.request('POST', path, {'operation': 'screen.review-plan',
                        'fields': {**source, 'inputEventProtocol': protocol}}, extra_headers=self.headers())
                    self.assertEqual(status, 502)
                    self.assertEqual(reply['error']['code'], 'KIRO_TASK_INVALID')
                    self.assertEqual(session.calls, [])

    async def test_repair_cannot_drop_or_replace_binding_but_a_new_initial_contract_is_explicit(self):
        source = fields(); source['inputEventProtocol'] = node_protocol(source)
        session = gateway_fixtures.StubSession()
        async with kiro_lifespan(app):
            with execution_prompts(self.bundle):
                async with execution_progress(self.payload, runner_token(), 90):
                    path = await self.open(session)
                    self.assertEqual((await self.request('POST', path, {'operation': 'screen.generate', 'fields': source},
                        extra_headers=self.headers()))[0], 200)
                    missing = copy.deepcopy(source); missing.pop('inputEventProtocol')
                    changed = copy.deepcopy(source); changed['reviewedAnalysis']['digest'] = 'd' * 64
                    changed['inputEventProtocol'] = node_protocol(changed)
                    for candidate in (missing, changed):
                        status, reply = await self.request('POST', path, {'operation': 'screen.repair',
                            'fields': {'local': False, 'diagnostic': 'Synthetic', 'previousDraft': '{}', 'evidence': candidate}},
                            extra_headers=self.headers())
                        self.assertEqual(status, 502)
                        self.assertEqual(reply['error']['code'], 'KIRO_TASK_INVALID')
                    self.assertEqual(len(session.calls), 1)
                    self.assertEqual((await self.request('POST', path, {'operation': 'screen.generate', 'fields': changed},
                        extra_headers=self.headers()))[0], 200)

    async def test_no_opt_in_keeps_exact_legacy_domain_prompt_bytes(self):
        source = fields(); session = gateway_fixtures.StubSession()
        async with kiro_lifespan(app):
            with execution_prompts(self.bundle):
                async with execution_progress(self.payload, runner_token(), 90):
                    path = await self.open(session)
                    for operation in ('screen.generate', 'screen.repair'):
                        data = source if operation == 'screen.generate' else {'local': False,
                            'diagnostic': 'Synthetic', 'previousDraft': '{}', 'evidence': source}
                        status, reply = await self.request('POST', path, {'operation': operation, 'fields': data},
                            extra_headers=self.headers())
                        self.assertEqual(status, 200)
                        self.assertEqual(session.calls[-1][1]['text'], build_screen_task(operation, data, templates=self.bundle.templates))
                        self.assertNotIn('inputEventProtocol', reply['providerReceipt'])
