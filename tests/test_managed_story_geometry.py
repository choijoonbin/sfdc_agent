"""The Story runner hands private capture geometry between distinct worker attempts."""

import base64
from contextlib import asynccontextmanager
from copy import deepcopy
import gzip
from hashlib import sha256
from pathlib import Path
from time import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from fastapi import HTTPException

from sfdc_agent.execution_observations import ExecutionObservations
from sfdc_agent.managed_contracts import ExecutionRequest
from sfdc_agent.managed_execution import _execute
from sfdc_agent.managed_object_storage import ManagedObjectStorage
from sfdc_agent.strict_json import encode_json
from tests.test_managed_execution import EXECUTION
from tests.test_managed_object_storage import FakeS3


def digest(value):
    return sha256(value).hexdigest()


def wrap(record):
    raw = encode_json(record)
    return {'id': record['id'], 'digest': digest(raw), 'bytes': base64.b64encode(raw).decode('ascii')}


def story_payload(**fields):
    return {**EXECUTION, 'jobId': str(uuid4()), 'kind': 'STORY', 'sourceReference':
            'https://www.figma.com/design/FrameDocument?node-id=1-2&version-id=V1',
            'deadlineEpochSeconds': int(time()) + 20, **fields}


def story_record(payload, geometry):
    return {'id': str(uuid4()), 'source': {'fileKey': 'FrameDocument', 'version': 'V1', 'local': False},
            'standard': {'releaseId': payload['designReleaseId']},
            'storyGeometry': {'schemaVersion': 1, 'blob': {
                'schemaVersion': 1, **payload['executionScope'], 'sha256': digest(geometry), 'sizeBytes': len(geometry)}}}


def compact_story(record):
    raw = encode_json(record)
    packed = gzip.compress(raw, mtime=0)
    return {key: record[key] for key in ('id', 'source', 'storyGeometry')} | {
        'storyCheckpoint': {'schemaVersion': 1, 'gzip': base64.b64encode(packed).decode('ascii'),
                            'sha256': digest(raw), 'sizeBytes': len(raw)}}


class StoryGeometryCheckpointTests(unittest.TestCase):
    def test_new_story_receipt_is_bound_to_scope_and_source_without_changing_historical_story(self):
        request = story_payload(operation='GENERATE', analysisJobId=str(uuid4()), workflowId='fixture-workflow')
        blob_bytes = base64.b64encode(b'reviewed geometry')
        record = story_record(request, blob_bytes)
        blob = record['storyGeometry']['blob']
        for reviewed in (record, compact_story(record)):
            with self.subTest(compact='storyCheckpoint' in reviewed):
                checkpoint = wrap(reviewed)
                model = ExecutionRequest.model_validate({**request, 'analysis': checkpoint})
                self.assertEqual(model._story_geometry_blobs, (blob,))
                self.assertNotIn('_story_geometry_blobs', model.model_dump())
                corrupted = {**checkpoint, 'digest': '0' * 64}
                with self.assertRaisesRegex(ValueError, 'STORY_GEOMETRY_CHECKPOINT_INVALID'):
                    ExecutionRequest.model_validate({**request, 'analysis': corrupted})
                for key, change in {'fileKey': 'AnotherDesign', 'version': 'OtherRevision', 'local': True}.items():
                    altered = deepcopy(reviewed)
                    altered['source'][key] = change
                    with self.assertRaisesRegex(ValueError, 'STORY_GEOMETRY_CHECKPOINT_INVALID'):
                        ExecutionRequest.model_validate({**request, 'analysis': wrap(altered)})
                altered = deepcopy(reviewed)
                altered['storyGeometry']['blob']['workspaceId'] = str(uuid4())
                with self.assertRaisesRegex(ValueError, 'STORY_GEOMETRY_CHECKPOINT_INVALID'):
                    ExecutionRequest.model_validate({**request, 'analysis': wrap(altered)})
        for invalid in ([blob], [{**blob, 'sha256': 'b' * 64, 'tenantId': str(uuid4())}],
                        [{**blob, 'sha256': letter * 64} for letter in ('b', 'c', 'd', 'e', 'f')], None):
            with self.subTest(capture_descriptor=invalid):
                altered = deepcopy(record)
                altered['storyGeometry']['captureBlobs'] = invalid
                with self.assertRaisesRegex(ValueError, 'STORY_GEOMETRY_CHECKPOINT_INVALID'):
                    ExecutionRequest.model_validate({**request, 'analysis': wrap(altered)})
        for count in (3, 4):
            with self.subTest(capture_count=count):
                captures = [{**blob, 'sha256': letter * 64} for letter in 'bcde'[:count]]
                extended = deepcopy(record)
                extended['storyGeometry']['captureBlobs'] = captures
                model = ExecutionRequest.model_validate({**request, 'analysis': wrap(compact_story(extended))})
                self.assertEqual(model._story_geometry_blobs, (blob, *captures))
        legacy = {key: value for key, value in record.items() if key != 'storyGeometry'}
        historical = ExecutionRequest.model_validate({**request, 'analysis': wrap(legacy)})
        self.assertEqual(historical._story_geometry_blobs, ())


class StoryGeometryObjectTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_story_analysis_publishes_and_generation_cold_loads_blob_before_running_node(self):
        analyze = story_payload()
        values = [base64.b64encode(value) for value in (
            b'reviewed geometry', b'board capture', b'scrim capture', b'scrim supplement', b'vector capture')]
        document = story_record(analyze, values[0])
        blob = document['storyGeometry']['blob']
        captures = [{**blob, 'sha256': digest(value), 'sizeBytes': len(value)} for value in values[1:]]
        document['storyGeometry']['captureBlobs'] = captures
        checkpoint = wrap(compact_story(document))
        client = FakeS3()
        storage = ManagedObjectStorage(client, 'fixture-business-files', 'unit-test/')
        keys = ['/'.join(('analysis-checkpoints-v1', ref['tenantId'], ref['workspaceId'], ref['sha256']))
                for ref in (blob, *captures)]
        object_keys = [storage.object_key('figma-sources', key) for key in keys]
        scratches = []
        executions = []
        runner_lifecycles = []

        @asynccontextmanager
        async def progress(*_):
            steps = []
            executions.append(steps)
            lifecycle = []
            runner_lifecycles.append(lifecycle)
            def expect_runner():
                self.assertEqual(lifecycle, [])
                lifecycle.append('expect')
            def finish_runner():
                self.assertEqual(lifecycle, ['expect', 'run'])
                lifecycle.append('finish')
            yield SimpleNamespace(phase=lambda _phase: None, mode='headless',
                                  observations=ExecutionObservations(lambda: True, steps.append),
                                  expect_runner=expect_runner, finish_runner=finish_runner)

        async def run_node(_binary, _runner, scratch, _timeout, encoded, environment):
            self.assertEqual(runner_lifecycles[-1], ['expect'])
            runner_lifecycles[-1].append('run')
            self.assertNotIn(scratch, scratches)
            scratches.append(scratch)
            self.assertNotIn('AWS_ACCESS_KEY_ID', environment)
            locations = [Path(environment['SFDC_SCREEN_SOURCE_BLOB_ROOT']) / key for key in keys]
            if len(scratches) == 1:
                for location, value in zip(locations, values):
                    location.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    location.write_bytes(value)
                    location.chmod(0o600)
                return encode_json({'status': 'REVIEW_REQUIRED', 'title': 'Story source fixture', 'artifacts': [],
                                    'summary': {'analysisId': checkpoint['id']}, 'checkpoint': checkpoint,
                                    'analysisView': {'protocolVersion': 1, 'manifestSha256': 'a' * 64}})
            for location, value in zip(locations, values):
                self.assertEqual(location.read_bytes(), value)
                self.assertEqual(location.stat().st_mode & 0o777, 0o600)
            self.assertFalse(Path(scratches[0]).exists())
            return encode_json({'status': 'COMPLETED', 'title': 'Story result fixture', 'artifacts': [{
                'name': 'lwc/test/test.js', 'mediaType': 'application/octet-stream', 'base64': 'Y29kZQ=='}]})

        def publish_output(*_args, **_kwargs):
            self.assertEqual(runner_lifecycles[-1], ['expect', 'run', 'finish'])
            self.assertEqual([client.objects[key] for key in object_keys], values)
            self.assertTrue(verify.called)

        with (patch('sfdc_agent.managed_execution.ManagedObjectStorage.configured', return_value=storage),
              patch.object(storage, 'prepare', return_value={}),
              patch.object(storage, 'publish_output', side_effect=publish_output) as ingress,
              patch('sfdc_agent.managed_execution._runner_configuration', return_value=('node', Path('runner.mjs'), 60)),
              patch('sfdc_agent.managed_execution.execution_progress', side_effect=progress),
              patch('sfdc_agent.managed_execution._requires_remote_figma', return_value=False),
              patch('sfdc_agent.managed_execution.verify_analysis_output', new=Mock()) as verify,
              patch('sfdc_agent.managed_execution._run_process', new=AsyncMock(side_effect=run_node)) as runner):
            parsed = await _execute(ExecutionRequest.model_validate(analyze))
            ingress.assert_called_once()
            self.assertEqual(parsed.checkpoint, checkpoint)
            self.assertEqual(client.writes, object_keys)
            generate = story_payload(operation='GENERATE', analysisJobId=analyze['jobId'],
                                     analysis=parsed.checkpoint, workflowId='fixture-workflow')
            self.assertEqual((await _execute(ExecutionRequest.model_validate(generate))).status, 'COMPLETED')
            self.assertEqual(runner.await_count, 2)
            self.assertEqual(runner_lifecycles, [['expect', 'run', 'finish']] * 2)
            successful_steps = [{name: [step['state'] for step in events if step['step'] == name]
                                 for name in {step['step'] for step in events}} for events in executions]
            self.assertEqual(successful_steps, [
                {'prepare-source': ['started', 'completed'], 'validate-output': ['started', 'completed'] * 2,
                 'save-output': ['started', 'completed'] * 6},
                {'prepare-source': ['started', 'completed'], 'restore-analysis': ['started', 'completed'] * 5,
                 'validate-output': ['started', 'completed']},
            ])
            for key, unavailable in ((object_keys[1], b'X' * len(values[1])), (object_keys[2], None)):
                if unavailable is None:
                    del client.objects[key]
                else:
                    client.objects[key] = unavailable
                with self.assertRaises(HTTPException) as error:
                    await _execute(ExecutionRequest.model_validate(generate))
                self.assertEqual(error.exception.status_code, 502)
                self.assertEqual(error.exception.detail['code'], 'SOURCE_ACQUISITION_ARTIFACT_UNAVAILABLE')
                self.assertEqual(runner.await_count, 2)
                self.assertEqual(runner_lifecycles[-1], [])
                self.assertEqual(executions[-1][-1]['step'], 'restore-analysis')
                self.assertEqual(executions[-1][-1]['state'], 'failed')
                client.objects[key] = values[object_keys.index(key)]
