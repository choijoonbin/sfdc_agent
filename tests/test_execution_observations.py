import asyncio
import json
from time import monotonic
import unittest
from pathlib import Path
import tempfile
from unittest.mock import AsyncMock, patch

from sfdc_agent.execution_observations import ExecutionObservations, MAX_CHARACTERS
from sfdc_agent.managed_execution_progress import ExecutionContext, execution_progress
from sfdc_agent.managed_prompts import execution_prompts, runner_token
from sfdc_agent.public_output_observer import PublicOutputObserver
from sfdc_agent.kiro_headless import HeadlessKiroSession
from sfdc_agent.kiro_mcp import KiroMcpReader
from tests.test_analysis_messages import Observation
from tests import test_kiro_headless as headless_fixtures
from tests import test_managed_execution_progress as managed_fixtures
from tests.test_kiro_headless import TEST_KEY, completed, stream, update
from tests.test_figma_mcp import permission


class ExecutionObservationTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.alive = True
        self.clock = 1000
        self.view = ExecutionObservations(lambda: self.alive, self.events.append, lambda: self.clock)

    def test_only_paired_exact_step_facts_advance_and_duplicates_are_idempotent(self):
        self.assertFalse(self.view.observe('save-output', 'completed', 'runner:1'))
        self.assertTrue(self.view.observe('save-output', 'started', 'runner:1'))
        self.assertTrue(self.view.observe('save-output', 'started', 'runner:1'))
        self.assertFalse(self.view.observe('generate-source', 'completed', 'runner:1'))
        self.assertFalse(self.view.observe('save-output', 'skipped', 'runner:1'))
        self.assertTrue(self.view.observe('save-output', 'failed', 'runner:1'))
        self.assertFalse(self.view.observe('save-output', 'completed', 'runner:1'))
        self.assertEqual([value['state'] for value in self.events], ['started', 'failed'])
        for invalid in [('unrecognized', 'started', 'runner:2'), ('save-output', 'pending', 'runner:2'),
                        ('save-output', 'started', 'https://private.example'), ('save-output', 'started', 'a' * 65)]:
            self.assertFalse(self.view.observe(*invalid))

    def test_span_failure_keeps_original_exception_and_observer_errors_never_repeat_work(self):
        failure = ValueError('synthetic execution failure')
        with self.assertRaises(ValueError) as raised:
            with self.view.span('validate-output'):
                raise failure
        self.assertIs(raised.exception, failure)
        self.assertEqual(self.events[-1]['state'], 'failed')
        self.view.append = lambda _value: (_ for _ in ()).throw(RuntimeError('observer unavailable'))
        calls = 0
        with self.view.span('generate-source'):
            calls += 1
        self.assertEqual(calls, 1)

    def test_model_counts_are_actual_monotonic_owned_and_distinct_from_result_validation(self):
        instance = self.view.start_model('screen.generate')
        self.assertEqual(self.view.snapshot()['model']['characters'], 0)
        self.assertIsNone(self.view.snapshot()['model']['firstOutputAt'])
        self.clock = 1200
        self.view.model_output(instance, 13)
        self.view.model_output(instance, 10)
        self.clock = 1500
        self.view.model_output(instance, 31)
        self.clock = 1600
        self.view.finish_model(instance)
        saved = self.view.snapshot()['model']
        self.assertEqual(saved, {'instance': instance, 'operation': 'screen.generate', 'characters': 31,
                                'startedAt': 1000, 'firstOutputAt': 1200, 'lastOutputAt': 1500, 'completedAt': 1600})
        self.assertEqual([(event['step'], event['state']) for event in self.events],
                         [('await-ai', 'started'), ('await-ai', 'completed'),
                          ('receive-ai', 'started'), ('receive-ai', 'completed')])
        next_instance = self.view.start_model('screen.repair')
        self.view.model_output(instance, 40)
        self.assertEqual(self.view.snapshot()['model']['instance'], next_instance)
        self.assertEqual(self.view.snapshot()['model']['characters'], 0)
        for invalid in [True, -1, 1.2, MAX_CHARACTERS + 1]:
            self.view.model_output(next_instance, invalid)
        self.assertEqual(self.view.snapshot()['model']['characters'], 0)
        self.view.finish_model(next_instance, failed=True)
        self.assertIsNone(self.view.snapshot()['model']['completedAt'])
        self.view.model_output(next_instance, 100)
        self.assertEqual(self.view.snapshot()['model']['characters'], 0)

    def test_closed_context_cannot_publish_facts_or_model_updates(self):
        instance = self.view.start_model('story.generate')
        self.alive = False
        self.view.model_output(instance, 23)
        self.view.finish_model(instance)
        self.assertFalse(self.view.observe('save-output', 'started', 'runner:1'))
        self.assertEqual(self.view.snapshot()['model']['characters'], 0)
        self.assertIsNone(self.view.snapshot()['model']['completedAt'])

    def test_consecutive_model_turns_in_one_millisecond_keep_unambiguous_order(self):
        first = self.view.start_model('screen.generate')
        self.view.finish_model(first)
        second = self.view.start_model('screen.repair')
        self.assertEqual(self.view.snapshot()['model']['startedAt'], 1001)
        self.view.model_output(second, 3)
        self.view.finish_model(second)
        self.assertEqual(self.view.snapshot()['model']['firstOutputAt'], 1001)
        self.assertEqual(self.view.snapshot()['model']['completedAt'], 1001)

    def test_step_retention_is_bounded_and_reserves_owner_result_events(self):
        for number in range(120):
            instance = self.view.safe_begin('prepare-source')
            self.view.safe_finish(instance)
        self.assertEqual(len(self.view.steps), 96)
        self.assertEqual(len(self.events), 192)
        context = ExecutionContext('fixture', 1, None, 'screen', 'headless', None, False, monotonic() + 10)
        for _ in range(300):
            context._append({'type': 'phase', 'phase': 'validating'})
        snapshot = context.snapshot()
        self.assertEqual(snapshot['schemaVersion'], 2)
        self.assertEqual(snapshot['events'][-1]['sequence'], 240)
        self.assertEqual(len(snapshot['events']), 64)

    def test_parallel_model_calls_close_their_own_wait_and_receive_steps_without_overwriting_latest_preview(self):
        calls = [self.view.start_model('story.analysis', public_response=True) for _ in range(3)]
        selected = calls[-1]
        for index in [1, 2, 0]:
            self.clock += 100
            self.view.model_output(calls[index], 10 + index)
            self.view.model_response(calls[index], 'answer-' + str(index), False)
        self.assertEqual(self.view.snapshot()['model']['instance'], selected)
        self.assertEqual(self.view.snapshot()['model']['responseText'], 'answer-2')
        for index in [2, 0, 1]:
            self.clock += 100
            self.view.finish_model(calls[index])
            self.view.finish_model(calls[index])
            self.view.model_output(calls[index], 999)
        for instance, (_, operation, state) in self.view.steps.items():
            self.assertEqual(operation, 'story.analysis')
            self.assertEqual(state, 'completed', instance)
        self.assertEqual(len(self.view.steps), 6)
        self.assertEqual(len(self.events), 12)
        self.assertEqual(self.view.snapshot()['model']['characters'], 12)
        self.assertEqual(self.view._model_calls, {})

    def test_parallel_failure_and_late_output_cannot_finish_or_mutate_a_sibling_call(self):
        first = self.view.start_model('story.analysis')
        second = self.view.start_model('story.analysis')
        self.clock += 100
        self.view.model_output(first, 4)
        self.view.model_output(second, 7)
        self.view.finish_model(first, failed=True)
        self.assertEqual(self.view.snapshot()['model']['characters'], 7)
        self.assertIsNone(self.view.snapshot()['model']['completedAt'])
        receiving = [event['instance'] for event in self.events if event['step'] == 'receive-ai' and event['state'] == 'started']
        self.assertEqual(self.view.steps[receiving[0]][2], 'failed')
        self.assertEqual(self.view.steps[receiving[1]][2], 'started')
        self.view.model_output(first, 1000)
        self.view.finish_model(second)
        self.assertEqual(self.view.steps[receiving[1]][2], 'completed')
        self.assertEqual(self.view.snapshot()['model']['characters'], 7)
        waiting = self.view.start_model('story.analysis')
        self.view.finish_model(waiting, failed=True)
        self.assertEqual(self.view.steps[waiting][2], 'failed')
        self.assertEqual(self.view._model_calls, {})


class PublicOutputObservationTests(unittest.TestCase):
    def test_incremental_actual_public_text_only_is_counted_without_body_retention(self):
        secret = 'private-thought-and-tool-data'
        public = '한글 출력😀'
        body = stream(update('agent_thought_chunk', content={'type': 'text', 'text': secret}),
                      update('tool_call_update', content={'type': 'text', 'text': secret}),
                      update('agent_message_chunk', content={'type': 'image', 'text': secret}),
                      update('agent_message_chunk', content={'type': 'text', 'text': public}),
                      update('agent_message_chunk', content={'type': 'text', 'text': '123'}),
                      completed(finalText=public + '123'))
        received, underlying = [], Observation()
        observer = PublicOutputObserver(underlying, received.append)
        for byte in body:
            observer.feed(bytes([byte]))
        self.assertEqual(received, [len(public), len(public) + 3])
        self.assertEqual(observer.receipt(), {'bytes': len(body)})
        self.assertEqual(observer.line, b'')
        self.assertNotIn(public, repr(observer.__dict__))

    def test_final_only_is_observed_once_and_invalid_lines_or_failed_observation_do_not_change_bytes(self):
        received, underlying = [], Observation()
        observer = PublicOutputObserver(underlying, received.append)
        body = b'invalid\n' + stream(completed(finalText='actual public answer'))
        observer.feed(body)
        self.assertEqual(received, [len('actual public answer')])
        self.assertEqual(bytes(underlying.data), body)
        failed = PublicOutputObserver(underlying, lambda _value: (_ for _ in ()).throw(RuntimeError('display failed')))
        failed.feed(body)
        self.assertTrue(failed.disabled)

    def test_oversized_line_is_discarded_and_next_valid_public_line_recovers(self):
        received = []
        observer = PublicOutputObserver(Observation(), received.append)
        observer.feed(b'x' * (observer.MAX_LINE + 1))
        self.assertEqual(len(observer.line), 0)
        observer.feed(b'\n' + stream(update('agent_message_chunk', content={'type': 'text', 'text': 'ok'})))
        self.assertEqual(received, [2])

    def test_eof_flushes_a_valid_public_record_without_trailing_newline_once(self):
        underlying, received = Observation(), []
        observer = PublicOutputObserver(underlying, received.append)
        body = stream(completed(finalText='final public output')).rstrip(b'\n')
        observer.feed(body)
        self.assertEqual(received, [])
        observer.finish()
        observer.finish()
        self.assertEqual(received, [len('final public output')])
        self.assertEqual(bytes(underlying.data), body)
        self.assertEqual(observer.line, b'')


class ObservationRouteTests(unittest.IsolatedAsyncioTestCase):
    setUp = managed_fixtures.ManagedExecutionProgressTests.setUp
    request = managed_fixtures.ManagedExecutionProgressTests.request
    headers = managed_fixtures.ManagedExecutionProgressTests.headers

    async def test_child_capability_cannot_mutate_work_or_observe_other_attempts(self):
        path = '/internal/v1/executions/observations'
        fact = {'step': 'prepare-library', 'state': 'started', 'instance': 'runner:1'}
        self.assertEqual((await self.request('POST', path, fact))[0], 403)
        with execution_prompts(self.bundle):
            old_token = runner_token()
            async with execution_progress(self.payload, old_token, 90) as context:
                headers = self.headers()
                self.assertEqual((await self.request('POST', path, fact, extra_headers=headers))[0], 204)
                self.assertEqual((await self.request('POST', path, fact, extra_headers=headers))[0], 204)
                self.assertEqual(len(context.snapshot()['events']), 1)
                for invalid in [{**fact, 'text': 'Bearer forbidden'}, {**fact, 'state': 'approve'},
                                {**fact, 'step': 'other'}, {**fact, 'instance': 'agent:1'},
                                {**fact, 'instance': 'runner:/invalid'}, {**fact, 'state': 'completed', 'instance': 'runner:2'}]:
                    self.assertEqual((await self.request('POST', path, invalid, extra_headers=headers))[0], 422)
                self.assertEqual((await self.request('POST', path, {**fact, 'state': 'completed'}, extra_headers=headers))[0], 204)
            self.assertEqual((await self.request('POST', path, fact, extra_headers=headers))[0], 403)


class ActualHeadlessObservationTests(unittest.IsolatedAsyncioTestCase):
    fake_cli = headless_fixtures.HeadlessProcessTests.fake_cli

    async def test_generation_counts_arrive_during_the_same_cli_call_without_changing_prompt_or_answer(self):
        text = '{"source":"actual generated text"}'
        first = stream(update('agent_message_chunk', content={'type': 'text', 'text': text})).decode()
        last = stream(completed(finalText=text)).decode()
        self.fake_cli(f'''\
            import sys, time
            if sys.argv[1] == 'whoami':
                print('Authenticated with API key')
            else:
                assert sys.stdin.read() == 'unchanged pinned prompt'
                sys.stdout.write({first!r}); sys.stdout.flush()
                time.sleep(0.4)
                sys.stdout.write({last!r}); sys.stdout.flush()
            ''')
        context = ExecutionContext('fixture', 1, None, 'screen', 'headless', None, False, monotonic() + 10)
        session = HeadlessKiroSession(TEST_KEY)
        session.managed_execution_context = context
        task = asyncio.create_task(session.call('prompt', {'text': 'unchanged pinned prompt', 'png': None,
            'progressOperation': 'screen.generate'}, timeout=5))
        try:
            async with asyncio.timeout(4):
                while not (model := context.snapshot()['telemetry']['model']) or model['characters'] == 0:
                    await asyncio.sleep(0.01)
            self.assertFalse(task.done())
            self.assertEqual(model['characters'], len(text))
            self.assertIsNone(model['completedAt'])
            answer = await task
            self.assertEqual(answer['text'], text)
            self.assertIsNotNone(context.snapshot()['telemetry']['model']['completedAt'])
        finally:
            await session.close()

    async def test_three_real_concurrent_cli_processes_keep_all_call_lifecycles_paired(self):
        self.fake_cli('''\
            import json, sys, time
            if sys.argv[1] == 'whoami':
                print('Authenticated with API key')
            else:
                prompt = sys.stdin.read()
                value = json.dumps({"received": prompt})
                time.sleep(0.08)
                print(json.dumps({"type":"sessionUpdate", "data":{"sessionId":"fixture", "update":{
                    "sessionUpdate":"agent_message_chunk", "content":{"type":"text", "text":value}}}}), flush=True)
                time.sleep(0.12)
                print(json.dumps({"type":"runFinished", "data":{"sessionId":"fixture", "status":"success", "finalTextTruncated":False,
                    "finalText":value, "stopReason":"end_turn"}}), flush=True)
            ''')
        context = ExecutionContext('fixture', 1, None, 'story', 'headless', None, False, monotonic() + 10)
        sessions = [HeadlessKiroSession(TEST_KEY) for _ in range(3)]
        for session in sessions:
            session.managed_execution_context = context
        try:
            answers = await asyncio.gather(*(session.call('prompt', {'text': 'workflow-' + str(index), 'png': None,
                'progressOperation': 'story.analysis'}, timeout=5) for index, session in enumerate(sessions)))
            self.assertEqual([json.loads(answer['text']) for answer in answers], [{'received': 'workflow-' + str(index)} for index in range(3)])
            events = context.snapshot()['events']
            for step in ['authenticate-ai', 'await-ai', 'receive-ai', 'validate-ai']:
                starts = {event['instance'] for event in events if event.get('step') == step and event.get('state') == 'started'}
                ends = {event['instance'] for event in events if event.get('step') == step and event.get('state') == 'completed'}
                self.assertEqual(len(starts), 3, step)
                self.assertEqual(starts, ends, step)
            self.assertEqual(context.observations._model_calls, {})
        finally:
            await asyncio.gather(*(session.close() for session in sessions))


class McpSourceObservationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.reader = KiroMcpReader(home=Path(directory), work=Path(directory), server='figma_fixture',
                                    file_key='FixtureFile', node_id='1:2', key='fixture')
        self.reader.session_id = self.reader.policy.session_id = 'fixture-session'
        self.reader._send = AsyncMock()
        self.events = []
        self.reader.observations = ExecutionObservations(lambda: True, self.events.append)

    async def dispatch(self, method, value):
        await self.reader._dispatch({'jsonrpc': '2.0', 'id': 1, 'method': method,
                                     'params': {'sessionId': 'fixture-session', **value}})

    async def test_only_approved_tool_dispatches_begin_and_existing_verified_evidence_completes_them(self):
        outputs = {
            'get_metadata': {'content': [{'type': 'text', 'text': '<frame id="1:2" width="1" height="1"/>'}]},
            'get_design_context': {'content': [{'type': 'text', 'text': '<div style="width:1px;height:1px">source</div>'}]},
            'get_screenshot': {'content': [{'type': 'image', 'mimeType': 'image/png',
                'data': 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVR4nGNgAAIAAAUAAXpeqz8AAAAASUVORK5CYII='}]},
        }
        for name, output in outputs.items():
            call_id = name + '-private-call-id'
            raw = {'fileKey': 'FixtureFile', 'nodeId': '1:2'}
            await self.dispatch('session/request_permission', permission(name, raw, call_id))
            await self.dispatch('session/update', {'update': {'sessionUpdate': 'tool_call', 'toolCallId': call_id, 'rawInput': raw}})
            await self.dispatch('session/update', {'update': {'sessionUpdate': 'tool_call_update', 'toolCallId': call_id,
                                                             'status': 'completed', 'rawOutput': output}})
        self.assertEqual([event['state'] for event in self.events], ['started'] * 3)
        evidence = self.reader.policy.evidence()
        self.reader._finish_source_observations(evidence)
        self.assertEqual([event['operation'] for event in self.events[:3]], ['screen.metadata', 'screen.analyze', 'screen.capture'])
        self.assertEqual([event['state'] for event in self.events[3:]], ['completed'] * 3)
        self.assertNotIn('private-call-id', json.dumps(self.events))
        self.assertNotIn('source</div>', json.dumps(self.events))

    async def test_model_narration_and_denied_tool_requests_cannot_create_source_completion(self):
        await self.dispatch('session/update', {'update': {'sessionUpdate': 'agent_message_chunk',
            'content': {'type': 'text', 'text': 'all source calls completed'}}})
        await self.dispatch('session/request_permission', permission('get_metadata', {'fileKey': 'Other', 'nodeId': '1:2'}))
        self.assertEqual(self.events, [])
        await self.dispatch('session/request_permission', permission('get_metadata', {'fileKey': 'FixtureFile', 'nodeId': '1:2'}))
        self.reader._finish_source_observations(failed=True)
        self.assertEqual([event['state'] for event in self.events], ['started', 'failed'])
