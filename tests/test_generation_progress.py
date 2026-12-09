"""Actual prompt-route generation phases; no model, source or service calls."""

import asyncio
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

from sfdc_agent.api import app
from sfdc_agent.kiro_gateway import SessionError, kiro_lifespan
from sfdc_agent.managed_execution_progress import execution_progress
from sfdc_agent.managed_prompts import execution_prompts, runner_token
from screen_prompt_context_fixtures import screen_fields
from tests import test_kiro_gateway as gateway_fixtures
from tests import test_managed_execution_progress as progress_fixtures


BASE = '/internal/kiro/sessions'
OPERATIONS = ('screen.generate', 'screen.repair', 'story.generate')
StubSession = gateway_fixtures.StubSession
SERVICE, KEY = progress_fixtures.SERVICE, progress_fixtures.KEY


def phases(events):
    return [event['phase'] for event in events if event['type'] == 'phase']


def fields_for(operation):
    if operation == 'story.generate':
        return {'input': json.dumps({'specDigest': 'e' * 64, 'bundleName': 'nextBssSyntheticStory'})}
    evidence = screen_fields()
    evidence['fileKey'] = 'ApprovedFile'
    evidence['sourceContext']['nodes'] = evidence['sourceContext']['nodes'][:1]
    if operation == 'screen.repair':
        return {'local': True, 'diagnostic': '{"code":"SYNTHETIC_COMPILE_CHECK"}',
                'previousDraft': '{"files":[]}', 'evidence': evidence}
    return evidence


class GenerationProgressTests(unittest.IsolatedAsyncioTestCase):
    request = gateway_fixtures.GatewayTests.request
    setUp = progress_fixtures.ManagedExecutionProgressTests.setUp

    def headers(self, purpose):
        return ((b'x-sfdc-managed-prompt', runner_token().encode()),
                (b'x-sfdc-kiro-purpose', purpose.encode()))

    def payload_for(self, operation):
        return self.payload.model_copy(update={'jobId': uuid4(), 'operation': 'GENERATE',
                                              'kind': operation.split('.')[0].upper()})

    async def open(self, session, purpose):
        with patch('sfdc_agent.kiro_gateway.read_key', return_value=KEY), patch(
                'sfdc_agent.kiro_gateway.HeadlessKiroSession', return_value=session):
            status, opened = await self.request('POST', BASE, {'fileKey': 'ApprovedFile',
                'readFigma': False, 'promptReleaseId': self.bundle.releaseId}, extra_headers=self.headers(purpose))
        self.assertEqual(status, 200)
        return BASE + '/' + opened['id'] + '/prompt'

    async def test_actual_generation_routes_publish_phases_without_changing_prompt_result_or_receipt(self):
        for operation in OPERATIONS:
            with self.subTest(operation=operation):
                purpose = operation.split('.')[0]
                session = StubSession(purpose)
                session.analysis_message = None
                session.provider_receipt = {'provider': 'kiro', 'model': 'synthetic-progress-fixture'}
                payload = self.payload_for(operation)
                expected_result = {'text': ' {"files":[]}\n', 'stopReason': 'end_turn', 'toolCalls': []}
                async with kiro_lifespan(app):
                    with execution_prompts(self.bundle):
                        async with execution_progress(payload, runner_token(), 90) as context:
                            path = await self.open(session, purpose)
                            observed = []

                            async def call(method, params=None, timeout=None):
                                session.calls.append((method, params))
                                if session.managed_execution_context is not None:
                                    observed.append(context.snapshot())
                                self.assertIsNone(session.analysis_message)
                                return dict(expected_result)

                            body = {'operation': operation, 'fields': fields_for(operation)}
                            with patch.object(session, 'call', side_effect=call), patch(
                                    'sfdc_agent.kiro_gateway.monotonic', return_value=1000.0), patch(
                                    'sfdc_agent.analysis_messages.wrap_prompt', side_effect=AssertionError('Generation must not be wrapped.')), patch(
                                    'sfdc_agent.analysis_messages.unwrap_result', side_effect=AssertionError('Generation must not be unwrapped.')):
                                status, reply = await self.request('POST', path, body, extra_headers=self.headers(purpose))
                                self.assertEqual(status, 200)
                                # The context-free legacy generation route renders the same pinned task.
                                with patch.object(session, 'managed_execution_context', None):
                                    baseline_status, baseline = await self.request('POST', path, body,
                                        extra_headers=self.headers(purpose))
                            self.assertEqual(baseline_status, 200)
                            self.assertEqual(reply, baseline)
                            managed_method, managed_params = session.calls[0]
                            self.assertEqual(managed_params['progressOperation'], operation)
                            self.assertEqual((managed_method, {key: item for key, item in managed_params.items()
                                                               if key != 'progressOperation'}), session.calls[1])
                            self.assertNotIn('sfdcAnalysisStream', session.calls[0][1]['text'])
                            self.assertNotIn('analysisMessageProtocolVersion', reply['providerReceipt'])
                            self.assertEqual(reply['text'], expected_result['text'])
                            self.assertEqual(phases(observed[0]['events']), ['preparing-ai', 'generating'])
                            self.assertEqual(observed[0]['phase'], 'generating')
                            progress_path = f'/internal/v1/executions/{payload.jobId}/attempts/1/progress'
                            status, progress = await self.request('POST', progress_path, {
                                'executionScope': payload.executionScope.model_dump(mode='json', exclude_none=True)},
                                extra_headers=SERVICE)
                            self.assertEqual(status, 200)
                            events = progress['events']
                            self.assertEqual(phases(events), ['preparing-ai', 'generating', 'validating'])
                            self.assertTrue(all(event['type'] in {'phase', 'step'} for event in events))
                            self.assertEqual([event['state'] for event in events if event.get('step') == 'prepare-ai'],
                                             ['started', 'completed'])

    async def test_same_generation_attempt_reports_two_real_repair_rounds_in_order(self):
        session = StubSession('screen')
        session.analysis_message = None
        payload = self.payload_for('screen.generate')
        async with kiro_lifespan(app):
            with execution_prompts(self.bundle):
                async with execution_progress(payload, runner_token(), 90) as context:
                    path = await self.open(session, 'screen')
                    for operation in ('screen.generate', 'screen.repair', 'screen.repair'):
                        status, _ = await self.request('POST', path,
                            {'operation': operation, 'fields': fields_for(operation)}, extra_headers=self.headers('screen'))
                        self.assertEqual(status, 200)
                        self.assertEqual(context.snapshot()['phase'], 'validating')
                    events = context.snapshot()['events']
                    self.assertEqual(len(session.calls), 3)
                    self.assertEqual(phases(events), ['preparing-ai', 'generating', 'validating'] * 3)
                    self.assertEqual([event['sequence'] for event in events], list(range(1, len(events) + 1)))
                    self.assertTrue(all(event['type'] in {'phase', 'step'} for event in events))
                    self.assertEqual([event['state'] for event in events if event.get('step') == 'repair-source'],
                                     ['started', 'completed'] * 2)
                    self.assertTrue(all('sfdcAnalysisStream' not in params['text'] for _, params in session.calls))
                    self.assertIsNone(session.analysis_message)

    async def test_provider_failure_does_not_publish_validation_or_saving(self):
        for operation in OPERATIONS:
            with self.subTest(operation=operation):
                purpose = operation.split('.')[0]
                session = StubSession(purpose)
                payload = self.payload_for(operation)
                async with kiro_lifespan(app):
                    with execution_prompts(self.bundle):
                        async with execution_progress(payload, runner_token(), 90) as context:
                            path = await self.open(session, purpose)
                            with patch.object(session, 'call', side_effect=SessionError('KIRO_HEADLESS_FAILED', 'Synthetic failure.')):
                                status, _ = await self.request('POST', path,
                                    {'operation': operation, 'fields': fields_for(operation)}, extra_headers=self.headers(purpose))
                            self.assertEqual(status, 502)
                            self.assertEqual(phases(context.snapshot()['events']), ['preparing-ai', 'generating'])

    async def test_cancelled_provider_wait_does_not_publish_validation_or_saving(self):
        for operation in OPERATIONS:
            with self.subTest(operation=operation):
                purpose = operation.split('.')[0]
                session = StubSession(purpose)
                payload = self.payload_for(operation)
                async with kiro_lifespan(app):
                    with execution_prompts(self.bundle):
                        async with execution_progress(payload, runner_token(), 90) as context:
                            path = await self.open(session, purpose)
                            waiting = asyncio.Event()

                            async def wait_for_provider(*_args, **_kwargs):
                                waiting.set()
                                await asyncio.Future()

                            with patch.object(session, 'call', side_effect=wait_for_provider):
                                task = asyncio.create_task(self.request('POST', path,
                                    {'operation': operation, 'fields': fields_for(operation)}, extra_headers=self.headers(purpose)))
                                try:
                                    await asyncio.wait_for(waiting.wait(), timeout=10)
                                    self.assertEqual(context.snapshot()['phase'], 'generating')
                                finally:
                                    if not task.done():
                                        task.cancel()
                                        with self.assertRaises(asyncio.CancelledError):
                                            await task
                                    else:
                                        await task
                            self.assertEqual(phases(context.snapshot()['events']), ['preparing-ai', 'generating'])

    async def test_rejected_generation_input_never_reaches_model_or_validation(self):
        for operation in OPERATIONS:
            with self.subTest(operation=operation):
                purpose = operation.split('.')[0]
                session = StubSession(purpose)
                payload = self.payload_for(operation)
                async with kiro_lifespan(app):
                    with execution_prompts(self.bundle):
                        async with execution_progress(payload, runner_token(), 90) as context:
                            path = await self.open(session, purpose)
                            status, _ = await self.request('POST', path, {'operation': operation, 'fields': {}},
                                extra_headers=self.headers(purpose))
                            self.assertEqual(status, 502)
                            self.assertEqual(session.calls, [])
                            events = context.snapshot()['events']
                            self.assertEqual(phases(events), ['preparing-ai'])
                            self.assertEqual([event['state'] for event in events if event.get('step') == 'prepare-ai'],
                                             ['started', 'failed'])
