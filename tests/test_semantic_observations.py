import json
from time import monotonic
import unittest

from sfdc_agent.execution_observations import ExecutionObservations
from sfdc_agent.managed_execution_progress import ExecutionContext
from sfdc_agent.semantic_observations import MAX_ACTIVE_STEPS, MAX_CALLS, MAX_RECENT_STEPS


class SemanticObservationTests(unittest.TestCase):
    def setUp(self):
        self.clock = 1000
        self.events = []
        self.observer = ExecutionObservations(lambda: True, self.events.append, lambda: self.clock)

    def stage(self, key='analyze'):
        return next(stage for stage in self.observer.state_snapshot()['stages'] if stage['key'] == key)

    def assert_valid(self, state):
        self.assertLessEqual(len(state['stages']), 7)
        self.assertLessEqual(len(state['calls']), MAX_CALLS)
        for stage in state['stages']:
            self.assertEqual(stage['total'], sum(stage[key] for key in ('active', 'completed', 'failed', 'skipped')))
            self.assertGreaterEqual(stage['total'], 0)
            requests = stage['requests']
            self.assertLessEqual(sum(requests[key] for key in ('waiting', 'receiving', 'checking')), requests['started'])
            for count in [*requests.values(), *(stage[key] for key in ('total', 'active', 'completed', 'failed', 'skipped'))]:
                self.assertIs(type(count), int)
                self.assertGreaterEqual(count, 0)
            self.assertLessEqual(stage['updatedAt'], state['observedAt'])
        for call in state['calls']:
            self.assertLessEqual(call['startedAt'], state['observedAt'])
            for key in ('firstOutputAt', 'lastOutputAt', 'finishedAt'):
                if call[key] is not None:
                    self.assertGreaterEqual(call[key], call['startedAt'])
                    self.assertLessEqual(call[key], state['observedAt'])

    def test_bounded_history_cannot_complete_a_still_active_parallel_call(self):
        context = ExecutionContext('fixture', 1, None, 'story', 'headless', None, False, monotonic() + 30)
        observer = context.observations
        root = observer.safe_begin('analyze-source')
        slow = observer.start_model('story.analysis', public_response=True)
        for _ in range(4):
            context.phase('preparing-ai')
            observer.safe_finish(observer.safe_begin('prepare-ai', 'story.analysis'))
            observer.safe_finish(observer.safe_begin('authenticate-ai', 'story.analysis'))
            context.phase('analyzing')
            sibling = observer.start_model('story.analysis', public_response=True)
            observer.model_output(sibling, 100)
            for index in range(6):
                context.ai_message('실제 분석 안내 ' + str(index), 'story.analysis')
            observer.finish_model(sibling)
            observer.safe_finish(observer.safe_begin('validate-ai', 'story.analysis'))
            context.phase('validating')
        snapshot = context.snapshot()
        self.assertEqual(snapshot['schemaVersion'], 3)
        self.assertEqual(len(snapshot['events']), 64)
        self.assertFalse(any(event.get('instance') in {root, slow} for event in snapshot['events']))
        state = snapshot['observation']
        stage = next(stage for stage in state['stages'] if stage['key'] == 'analyze')
        self.assertEqual(stage['active'], 2)
        self.assertEqual(stage['requests'], {'started': 5, 'waiting': 1, 'receiving': 0, 'checking': 0})
        self.assertEqual(next(call for call in state['calls'] if call['instance'] == slow)['state'], 'waiting')
        self.assertEqual(state['coverage'], 'complete')
        self.assertTrue(state['journalLimited'])
        self.assert_valid(state)
        observer.finish_model(slow)
        observer.safe_finish(root)
        final = context.snapshot()['observation']
        self.assertEqual(final['stages'][0]['active'], 0)
        self.assertGreater(final['revision'], state['revision'])

    def test_state_and_model_updates_continue_beyond_240_events_and_96_lifetime_steps(self):
        context = ExecutionContext('fixture', 1, None, 'story', 'headless', None, False, monotonic() + 30)
        observer = context.observations
        for index in range(200):
            observer.safe_finish(observer.safe_begin('prepare-source'))
        before = context.snapshot()
        self.assertEqual(before['events'][-1]['sequence'], 240)
        self.assertEqual(before['observation']['stages'][0]['total'], 200)
        self.assertEqual(before['observation']['stages'][0]['completed'], 200)
        for index in range(80):
            instance = observer.start_model('story.analysis', public_response=True)
            observer.model_output(instance, index + 1)
            observer.finish_model(instance)
        final = context.snapshot()
        self.assertEqual(final['events'], before['events'])
        state = final['observation']
        self.assertGreater(state['revision'], before['observation']['revision'])
        self.assertEqual(state['coverage'], 'complete')
        self.assertTrue(state['journalLimited'])
        self.assertEqual(next(stage for stage in state['stages'] if stage['key'] == 'analyze')['requests']['started'], 80)
        self.assertEqual(len(state['calls']), 32)
        self.assertTrue(all(call['state'] == 'completed' for call in state['calls']))
        self.assertEqual(final['telemetry']['model']['characters'], 80)
        self.assert_valid(state)

    def test_old_duplicate_callbacks_cannot_recount_evicted_steps_or_advance_revision(self):
        first = None
        for _ in range(2000):
            instance = self.observer.safe_begin('prepare-source')
            first = first or instance
            self.observer.safe_finish(instance)
        state = self.observer.state_snapshot()
        self.assertEqual(len(self.observer.steps), MAX_RECENT_STEPS)
        self.assertNotIn(first, self.observer.steps)
        for status in ('started', 'completed', 'failed'):
            self.assertTrue(self.observer.observe('prepare-source', status, first))
        self.observer.safe_finish(first)
        self.assertEqual(self.observer.state_snapshot(), state)
        self.assertEqual(state['stages'][0]['total'], 2000)
        self.assertEqual(state['coverage'], 'complete')
        self.assertIsNone(self.observer.safe_begin('unknown-step'))
        for _ in range(3000):
            instance = self.observer.safe_begin('prepare-source')
            self.assertIsNotNone(instance)
            self.observer.safe_finish(instance)
        self.assertEqual(self.observer.state_snapshot()['stages'][0]['total'], 5000)

    def test_out_of_order_runner_starts_remain_exact_and_unknown_ends_are_explicitly_partial(self):
        for instance in ('runner:2', 'runner:1'):
            self.assertTrue(self.observer.observe('prepare-source', 'started', instance))
        self.assertTrue(self.observer.observe('prepare-source', 'completed', 'runner:1'))
        self.assertTrue(self.observer.observe('prepare-source', 'completed', 'runner:2'))
        state = self.observer.state_snapshot()
        self.assertEqual(state['stages'][0]['total'], 2)
        self.assertEqual(state['stages'][0]['completed'], 2)
        self.assertEqual(state['coverage'], 'complete')
        self.assertFalse(self.observer.observe('prepare-source', 'completed', 'runner:3'))
        partial = self.observer.state_snapshot()
        self.assertEqual(partial['coverage'], 'partial')
        self.assertEqual(partial['stages'][0], state['stages'][0])

    def test_active_steps_are_not_evicted_and_overflow_recovers_without_lifetime_freeze(self):
        active = [self.observer.safe_begin('prepare-source') for _ in range(MAX_ACTIVE_STEPS)]
        self.assertTrue(all(active))
        self.assertIsNone(self.observer.safe_begin('prepare-source'))
        state = self.observer.state_snapshot()
        self.assertEqual(state['coverage'], 'partial')
        self.assertEqual(state['stages'][0]['active'], MAX_ACTIVE_STEPS)
        for instance in active:
            self.observer.safe_finish(instance)
        for _ in range(3000):
            instance = self.observer.safe_begin('prepare-source')
            self.assertIsNotNone(instance)
            self.observer.safe_finish(instance)
        state = self.observer.state_snapshot()
        self.assertEqual(state['stages'][0]['total'], MAX_ACTIVE_STEPS + 3000)
        self.assertEqual(state['stages'][0]['active'], 0)
        self.assertLessEqual(len(self.observer.steps), MAX_RECENT_STEPS)
        self.assert_valid(state)

    def test_call_bound_preserves_all_active_calls_and_never_publishes_inconsistent_counts(self):
        active = [self.observer.start_model('story.analysis') for _ in range(MAX_CALLS)]
        self.assertTrue(all(active))
        self.assertIsNone(self.observer.start_model('story.analysis'))
        state = self.observer.state_snapshot()
        self.assertEqual({call['instance'] for call in state['calls']}, set(active))
        self.assertEqual(state['coverage'], 'partial')
        self.assertIsNone(self.observer.snapshot()['model'])
        # A protocol check from the deliberately untracked overflow request must
        # not make waiting+receiving+checking exceed observed request starts.
        check = self.observer.safe_begin('validate-ai', 'story.analysis')
        self.assert_valid(self.observer.state_snapshot())
        self.observer.safe_finish(check)
        self.observer.finish_model(active[0])
        latest = self.observer.start_model('story.analysis')
        self.assertIsNotNone(latest)
        state = self.observer.state_snapshot()
        self.assertNotIn(active[0], {call['instance'] for call in state['calls']})
        self.assertTrue(set(active[1:]).issubset({call['instance'] for call in state['calls']}))
        self.assert_valid(state)

    def test_snapshot_reads_do_not_advance_revision_and_same_millisecond_calls_have_consistent_times(self):
        first = self.observer.start_model('screen.generate')
        self.observer.finish_model(first)
        second = self.observer.start_model('screen.repair')
        self.observer.model_output(second, 3)
        self.observer.finish_model(second)
        state = self.observer.state_snapshot()
        self.assert_valid(state)
        self.clock = 3000
        for _ in range(5):
            self.assertEqual(self.observer.state_snapshot(), state)
            self.observer.snapshot()
        self.assertEqual(self.observer.state_snapshot(), state)

    def test_parallel_failed_call_and_late_callbacks_preserve_sibling_state_and_counts(self):
        first = self.observer.start_model('story.analysis')
        second = self.observer.start_model('story.analysis')
        self.clock += 100
        self.observer.model_output(first, 20)
        self.observer.finish_model(first, failed=True)
        state = self.observer.state_snapshot()
        self.assertEqual(self.stage()['requests'], {'started': 2, 'waiting': 1, 'receiving': 0, 'checking': 0})
        calls = {call['instance']: call for call in state['calls']}
        self.assertEqual(calls[first]['state'], 'failed')
        self.assertIsNotNone(calls[first]['finishedAt'])
        self.assertEqual(calls[second]['state'], 'waiting')
        self.assertIsNone(calls[second]['finishedAt'])
        self.observer.model_output(first, 999)
        self.observer.finish_model(first)
        self.assertEqual(self.observer.state_snapshot(), state)
        self.assert_valid(state)

    def test_summary_survives_tail_rollover_is_latest_call_fenced_and_resets_on_new_call(self):
        first = self.observer.start_model('screen.generate', public_response=True)
        self.observer.model_output(first, 100)
        summary = {'facts': [{'key': 'title', 'label': '화면명', 'text': '고객 조회', 'clipped': False}],
            'files': [{'key': 'html', 'name': 'html', 'title': '화면 구성', 'format': 'HTML', 'complete': True}],
            'omitted': 0, 'partial': False}
        self.assertTrue(self.observer.model_summary(first, summary))
        state = self.observer.state_snapshot()
        self.assertEqual(state['summary'], {'instance': first, 'operation': 'screen.generate', **summary})
        self.observer.model_response(first, '최근 원문 일부', True)
        self.assertEqual(self.observer.state_snapshot()['summary'], state['summary'])
        self.observer.finish_model(first)
        self.assertTrue(self.observer.model_summary(first, summary), 'An EOF summary may arrive after the same call finished')
        revision = self.observer.state_snapshot()['revision']
        self.assertTrue(self.observer.model_summary(first, summary))
        self.assertEqual(self.observer.state_snapshot()['revision'], revision)
        second = self.observer.start_model('screen.repair', public_response=True)
        self.assertIsNone(self.observer.state_snapshot()['summary'])
        self.assertFalse(self.observer.model_summary(first, summary))
        self.assertEqual(self.observer.snapshot()['model']['instance'], second)
        invalid = {**summary, 'facts': [dict(summary['facts'][0], text='x' * 361)]}
        self.assertFalse(self.observer.model_summary(second, invalid))
        self.assertEqual(self.observer.state_snapshot()['coverage'], 'complete', 'Optional summary failure is not missing call state')
        self.assertIsNone(self.observer.state_snapshot()['summary'])

    def test_semantic_frame_is_bounded_and_does_not_include_source_or_internal_step_ledger(self):
        for _ in range(100):
            instance = self.observer.start_model('story.generate', public_response=True)
            self.observer.model_output(instance, 1000)
            self.observer.model_response(instance, 'SOURCE-CODE-MUST-NOT-BE-IN-STATE', False)
            self.observer.finish_model(instance)
        state = self.observer.state_snapshot()
        encoded = json.dumps(state, ensure_ascii=False).encode()
        self.assertLess(len(encoded), 128 * 1024)
        self.assertNotIn(b'SOURCE-CODE', encoded)
        self.assertEqual(set(state), {'schemaVersion', 'revision', 'observedAt', 'coverage', 'journalLimited', 'stages', 'calls', 'summary'})
        self.assertEqual(set(state['calls'][0]), {'instance', 'operation', 'state', 'startedAt', 'firstOutputAt', 'lastOutputAt', 'finishedAt', 'characters'})
        self.assert_valid(state)

    def test_invalid_optional_summary_is_bounded_and_cannot_change_execution_coverage_or_revision(self):
        instance = self.observer.start_model('screen.generate', public_response=True)
        empty = {'facts': [], 'files': [], 'omitted': 0, 'partial': False}
        self.assertTrue(self.observer.model_summary(instance, empty))
        before = self.observer.state_snapshot()
        for value in [
            {**empty, 'instance': 'agent:999', 'operation': 'screen.generate'},
            {**empty, 'instance': instance, 'operation': 'screen.repair'},
            {**empty, 'omitted': True}, {**empty, 'content': 'source must never be stored'},
            {**empty, 'facts': [{'key': 'title', 'label': [], 'text': 'unsafe', 'clipped': False}]},
            {**empty, 'facts': [{'key': 'fake/title', 'label': '화면명', 'text': 'unsafe', 'clipped': False}]},
            {**empty, 'files': [{'key': [], 'name': 'html', 'title': '화면 구성', 'format': 'HTML', 'complete': True}]},
            {**empty, 'files': [{'key': 'files/../x.js', 'name': '../x.js', 'title': '사용자 동작', 'format': 'JavaScript', 'complete': True}]},
        ]:
            self.assertFalse(self.observer.model_summary(instance, value))
        self.assertEqual(self.observer.state_snapshot(), before)


class ClosingSemanticObservationTests(unittest.IsolatedAsyncioTestCase):
    async def test_closed_active_context_discloses_unconfirmed_ends_without_inventing_completion(self):
        context = ExecutionContext('fixture', 1, None, 'story', 'headless', None, False, monotonic() + 30)
        instance = context.observations.start_model('story.analysis')
        await context.close()
        snapshot = context.snapshot()
        self.assertEqual(snapshot['observation']['coverage'], 'partial')
        self.assertEqual(snapshot['observation']['stages'][0]['active'], 1)
        self.assertEqual(snapshot['observation']['calls'][0]['state'], 'waiting')
        self.assertIsNone(snapshot['observation']['calls'][0]['finishedAt'])
        context.observations.model_output(instance, 3)
        context.observations.finish_model(instance)
        await context.close()
        self.assertEqual(context.snapshot(), snapshot)

    async def test_fully_paired_context_keeps_complete_coverage_when_closed(self):
        context = ExecutionContext('fixture', 1, None, 'story', 'headless', None, False, monotonic() + 30)
        instance = context.observations.start_model('story.analysis')
        context.observations.model_output(instance, 10)
        context.observations.finish_model(instance)
        before = context.snapshot()['observation']
        await context.close()
        self.assertEqual(context.snapshot()['observation'], before)
        self.assertEqual(before['coverage'], 'complete')


if __name__ == '__main__':
    unittest.main()
