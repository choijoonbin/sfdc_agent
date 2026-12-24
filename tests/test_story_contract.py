"""The second contract of a Story: what a reviewer decided reaches the engine unchanged."""

import json
from pathlib import Path
import unittest

from pydantic import ValidationError

from sfdc_agent.execution_diagnostics import safe_diagnostic
from sfdc_agent.managed_contracts import ExecutionRequest, STORY_REVIEW_BYTES
from tests import test_managed_execution as fixtures

EXECUTION, GENERATION = fixtures.EXECUTION, fixtures.GENERATION
KEY = 'local' + '1' * 32
ARCHIVE = {**EXECUTION['executionScope'], 'fileKey': KEY, 'sha256': 'c' * 64}
ANALYZE = {**EXECUTION, 'deadlineEpochSeconds': 1, 'kind': 'STORY', 'operation': 'ANALYZE', 'archive': ARCHIVE,
           'sourceReference': f'figma-local://{KEY}/source?node-id=1-2', 'storyContractVersion': 2}
REVIEW = {'schemaVersion': 1, 'workflowId': 'order-flow', 'reviewDigest': 'd' * 64, 'startScreenId': 'scr-' + '1' * 24,
          'decisions': [{'itemId': 'req-' + '2' * 24, 'action': 'fill', 'fill': {'message': '  두 칸 들여 쓴 문구\n'}, 'note': ' 메모 '}],
          'addedLinks': [], 'remaining': {'action': 'defer', 'count': 0}}
GENERATE = {**GENERATION, 'deadlineEpochSeconds': 1, 'kind': 'STORY', 'storyReview': REVIEW}
# Echoes what the worker received, so that a field that was dropped or altered on the way shows.
ECHO = """
import { readFileSync } from 'node:fs';
const request = JSON.parse(readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify({ status: 'COMPLETED', title: '결과', summary: { review: request.storyReview ?? null },
  artifacts: [{ name: 'lwc/bundle.js', mediaType: 'application/octet-stream', base64: request.analysis.bytes }] }));
"""


class StoryContractTests(unittest.TestCase):
    def worker_input(self, value):
        return ExecutionRequest.model_validate(value).model_dump(mode='json', exclude_none=True, exclude={'figmaConnection'})

    def test_analysis_fields_reach_the_worker_and_stay_away_when_absent(self):
        form = {'screen': '1:3', 'notes': '1:4'}
        sent = self.worker_input({**ANALYZE, 'storyForm': form})
        self.assertEqual((sent['storyContractVersion'], sent['storyForm']), (2, form))
        # Spring writes the fields a job does not have as null.
        older = self.worker_input({**ANALYZE, 'storyContractVersion': None, 'storyForm': None, 'storyReview': None})
        self.assertFalse({'storyContractVersion', 'storyForm', 'storyReview'} & older.keys())

    def test_the_text_of_a_reviewer_is_not_trimmed(self):
        self.assertEqual(self.worker_input(GENERATE)['storyReview'], REVIEW)

    def test_fields_outside_their_job_are_refused(self):
        form = {'screen': '1:3', 'notes': '1:4'}
        for name, value in {
            'unknown version': {**ANALYZE, 'storyContractVersion': 3}, 'version as text': {**ANALYZE, 'storyContractVersion': '2'}, 'version as flag': {**ANALYZE, 'storyContractVersion': True},
            'screen': {**ANALYZE, 'kind': 'SCREEN'}, 'kiro': {**ANALYZE, 'engine': 'KIRO'}, 'no file': {**ANALYZE, 'archive': None},
            'form without contract': {**ANALYZE, 'storyContractVersion': None, 'storyForm': form}, 'form with more': {**ANALYZE, 'storyForm': {**form, 'other': '1:5'}}, 'form of text': {**ANALYZE, 'storyForm': {**form, 'notes': 'x'}},
            'review of an analysis': {**ANALYZE, 'storyReview': REVIEW}, 'contract of a generation': {**GENERATE, 'storyContractVersion': 2}, 'review of a screen': {**GENERATE, 'kind': 'SCREEN'},
            'review of another workflow': {**GENERATE, 'workflowId': 'other'}, 'review without workflow': {**GENERATE, 'workflowId': None}, 'review by kiro': {**GENERATE, 'engine': 'KIRO'},
            'too large': {**GENERATE, 'storyReview': {**REVIEW, 'x': 'a' * STORY_REVIEW_BYTES}},
        }.items():
            with self.subTest(name), self.assertRaises(ValidationError):
                ExecutionRequest.model_validate(value)

    def test_the_failures_of_a_review_keep_their_code_and_stage(self):
        for code, stage in {'STORY_REVIEW_CHANGED': 'generation', 'STORY_REVIEW_INVALID': 'generation', 'WORKFLOW_REQUIRED': 'generation', 'STORY_LOCAL_FILE_REQUIRED': 'source-preparation',
                            'STORY_CONTRACT_UNSUPPORTED': 'runtime', 'EXECUTION_QUALITY_INVALID': 'output-validation', 'STORY_ANALYSIS_TIMEOUT': 'analysis'}.items():
            value = {'schemaVersion': 1, 'code': code, 'stage': stage}
            with self.subTest(code):
                self.assertEqual(safe_diagnostic(value), value)


class StoryContractRouteTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ManagedExecutionTests.setUp
    request = fixtures.ManagedExecutionTests.request
    write_runner = fixtures.ManagedExecutionTests.write_runner

    def capabilities(self, versions):
        path = Path(self.directory) / 'nextbss/engine/managed-runtime-capabilities.json'
        value = json.loads(path.read_text())
        value.pop('storyContractVersions', None)
        path.write_text(json.dumps({**value, **({} if versions is None else {'storyContractVersions': versions})}))

    async def test_a_review_passes_the_real_route_only_to_an_engine_that_knows_it(self):
        self.write_runner(ECHO)
        payload = {**GENERATION, 'kind': 'STORY', 'storyReview': REVIEW}
        self.capabilities([1, 2])
        status, reply, _ = await self.request(payload)
        self.assertEqual((status, reply['summary']['review']), (200, REVIEW))
        for versions in (None, [1], [True, '2'], 2):
            self.capabilities(versions)
            with self.subTest(versions=versions):
                status, reply, _ = await self.request(payload)
                self.assertEqual((status, reply), (409, {'code': 'RELEASE_RUNTIME_INCOMPATIBLE'}))
        # A job without the new fields does not ask for them.
        status, reply, _ = await self.request({**GENERATION, 'kind': 'STORY'})
        self.assertEqual((status, reply['summary']['review']), (200, None))


if __name__ == '__main__':
    unittest.main()
