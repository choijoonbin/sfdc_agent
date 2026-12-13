"""Private runner confidence is independent from business work and lease ownership."""
from time import monotonic
import unittest
from unittest.mock import patch

from sfdc_agent.managed_execution_progress import ExecutionContext, execution_progress
from sfdc_agent.managed_prompts import execution_prompts, runner_token
from tests import test_managed_execution_progress as progress_fixtures
SERVICE=progress_fixtures.SERVICE

PATH='/internal/v1/executions/observation-health'
HEALTH={'channel':'runner','state':'open','partial':False}

class RunnerObservationHealthTests(unittest.IsolatedAsyncioTestCase):
    request=progress_fixtures.ManagedExecutionProgressTests.request
    setUp=progress_fixtures.ManagedExecutionProgressTests.setUp
    headers=progress_fixtures.ManagedExecutionProgressTests.headers

    async def test_health_is_private_strict_active_and_cannot_extend_an_execution_lease(self):
        self.assertEqual((await self.request('POST',PATH,HEALTH,extra_headers=SERVICE))[0],403)
        with execution_prompts(self.bundle):
            async with execution_progress(self.payload,runner_token(),90) as context:
                # A capability cannot invent a runner channel before its owner starts it.
                self.assertEqual((await self.request('POST',PATH,HEALTH,extra_headers=self.headers()))[0],422)
                context.expect_runner();expiry=context.expires;before=context.snapshot()
                for invalid in [dict(HEALTH,partial='false'),dict(HEALTH,partial=0),dict(HEALTH,channel='model'),
                                dict(HEALTH,state='waiting'),dict(HEALTH,extra='not allowed'),dict(HEALTH,state='closed')]:
                    self.assertGreaterEqual((await self.request('POST',PATH,invalid,extra_headers=self.headers()))[0],400)
                self.assertEqual((await self.request('POST',PATH,HEALTH,extra_headers=self.headers()))[0],204)
                self.assertEqual((await self.request('POST',PATH,HEALTH,extra_headers=self.headers()))[0],204)
                self.assertEqual(context.snapshot(),before)
                self.assertEqual(context.expires,expiry)
                self.assertEqual(context.view,{'status':'running','phase':'connecting'})
                self.assertEqual((await self.request('POST',PATH,dict(HEALTH,state='closed'),extra_headers=self.headers()))[0],204)
                # The close acknowledgement is idempotent if its HTTP response was lost.
                self.assertEqual((await self.request('POST',PATH,dict(HEALTH,state='closed'),extra_headers=self.headers()))[0],204)
                self.assertEqual((await self.request('POST',PATH,HEALTH,extra_headers=self.headers()))[0],422)
                self.assertEqual(context.snapshot()['observation']['coverage'],'complete')
            self.assertEqual((await self.request('POST',PATH,HEALTH,extra_headers=self.headers()))[0],403)

    async def test_reported_loss_is_sticky_and_never_completes_a_child_or_changes_the_work(self):
        with execution_prompts(self.bundle):
            async with execution_progress(self.payload,runner_token(),90) as context:
                context.expect_runner();step=context.observations.safe_begin('prepare-source')
                for partial in [True,False]:
                    self.assertEqual((await self.request('POST',PATH,dict(HEALTH,partial=partial),extra_headers=self.headers()))[0],204)
                state=context.snapshot()['observation']
                self.assertEqual(state['coverage'],'partial')
                self.assertEqual(state['stages'][0]['active'],1)
                self.assertEqual(context.observations.steps[step][2],'started')
                self.assertEqual(context.view['status'],'running')

    async def test_new_attempt_cannot_accept_the_old_runner_capability(self):
        with execution_prompts(self.bundle):
            old_headers=self.headers()
            async with execution_progress(self.payload,runner_token(),90) as old:
                old.expect_runner()
                self.assertEqual((await self.request('POST',PATH,HEALTH,extra_headers=old_headers))[0],204)
                with execution_prompts(self.bundle):
                    newer=self.payload.model_copy(update={'attempt':2})
                    async with execution_progress(newer,runner_token(),90) as current:
                        current.expect_runner();before=current.snapshot()
                        self.assertEqual((await self.request('POST',PATH,dict(HEALTH,partial=True),extra_headers=old_headers))[0],403)
                        self.assertEqual(current.snapshot(),before)
                        self.assertEqual((await self.request('POST',PATH,HEALTH,extra_headers=self.headers()))[0],204)
                        self.assertEqual((await self.request('POST',PATH,dict(HEALTH,state='closed'),extra_headers=self.headers()))[0],204)

    async def test_silent_channel_and_missing_close_downgrade_confidence_without_a_work_retry(self):
        context=ExecutionContext('fixture',1,None,'screen','headless',None,False,monotonic()+90)
        with patch('sfdc_agent.managed_execution_progress.monotonic',return_value=100):context.expect_runner()
        before=context.observations.state_snapshot();expiry=context.expires
        with patch('sfdc_agent.managed_execution_progress.monotonic',return_value=116):state=context.snapshot()['observation']
        self.assertEqual(state['coverage'],'partial');self.assertGreater(state['revision'],before['revision'])
        self.assertEqual(state['stages'],[]);self.assertEqual(state['calls'],[])
        self.assertEqual(context.expires,expiry)
        context.finish_runner();self.assertEqual(context.view['status'],'running')
        await context.close()

    async def test_healthy_lease_does_not_touch_work_revision_or_timestamps(self):
        context=ExecutionContext('fixture',1,None,'screen','headless',None,False,monotonic()+90)
        context.expect_runner();before=context.snapshot()['observation']
        for _ in range(4):self.assertTrue(context.runner_health('open',False))
        self.assertEqual(context.snapshot()['observation'],before)
        self.assertTrue(context.runner_health('closed',False));context.finish_runner()
        self.assertEqual(context.snapshot()['observation'],before)
        await context.close()

    async def test_checkpoint_output_is_an_analysis_substep_not_final_storage(self):
        context=ExecutionContext('fixture',1,None,'screen','headless',None,False,monotonic()+90)
        with context.observations.span('checkpoint-output'):pass
        state=context.snapshot()['observation']
        self.assertEqual([stage['key'] for stage in state['stages']],['analyze'])
        self.assertEqual(state['stages'][0]['completed'],1)
        await context.close()
