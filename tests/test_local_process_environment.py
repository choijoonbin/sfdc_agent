"""Only a trusted local archive analysis can read the operator's process profile."""

import json
import os
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError

from sfdc_agent.managed_contracts import ExecutionRequest
from sfdc_agent.managed_execution import _local_process_environment
from sfdc_agent.managed_runtime import run_process


KEY = 'SFDC_PROCESS_PROFILE_ROOT'


class LocalProcessEnvironmentTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory())).resolve(strict=True)
        self.root = self.tmp / 'profile'
        self.root.mkdir()
        self.enterContext(patch.dict(os.environ, {KEY: str(self.root), 'PATH': os.environ['PATH']}, clear=True))
        scope = {'tenantId': str(uuid4()), 'workspaceId': str(uuid4())}
        file_key = 'local' + uuid4().hex
        self.payload = ExecutionRequest.model_validate({
            'jobId': str(uuid4()), 'attempt': 1, 'executionScope': scope, 'timeoutSeconds': 15,
            'deadlineEpochSeconds': int(time()) + 15, 'kind': 'SCREEN', 'engine': 'NOVA',
            'sourceReference': f'figma-local://{file_key}/source?page-id=1-2&node-id=1-3',
            'sourceAcquisition': 'LOCAL_FILE', 'designReleaseId': 'nextbss-1.9-' + 'b' * 64,
            'promptReleaseId': 'prompts-v1', 'archive': {**scope, 'fileKey': file_key, 'sha256': 'a' * 64},
        })

    def test_setting_belongs_to_operator_and_is_disabled_when_absent(self):
        with self.assertRaises(ValidationError):
            ExecutionRequest.model_validate({**self.payload.model_dump(exclude_none=True), KEY: str(self.root)})
        for kind in ('SCREEN', 'STORY'):
            req = self.payload.model_copy(update={'kind': kind})
            self.assertEqual(_local_process_environment(req, None), {KEY: str(self.root)})
        os.environ.pop(KEY)
        self.assertEqual(_local_process_environment(self.payload, None), {})

    def test_only_explicit_local_analysis_reads_the_setting(self):
        os.environ[KEY] = 'invalid-even-if-opened'
        for change in ({'operation': 'GENERATE'}, {'engine': 'KIRO'}, {'sourceAcquisition': None},
                       {'sourceAcquisition': 'LEGACY'}, {'archive': None}, {'inputMode': 'MEASURED'},
                       {'sourceReference': 'https://www.figma.com/design/Fixture?node-id=1-2'}):
            with self.subTest(change):
                self.assertEqual(_local_process_environment(self.payload.model_copy(update=change), None), {})
        self.assertEqual(_local_process_environment(self.payload, object()), {})
        for setting in ({'SFDC_AGENT_SERVER_MODE': '1'}, {'SFDC_STORAGE_PROVIDER': 's3'}):
            with patch.dict(os.environ, setting):
                self.assertEqual(_local_process_environment(self.payload, None), {})

    def test_noncanonical_root_fails_before_worker_without_path_disclosure(self):
        alias = self.tmp / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        (self.root / 'inside').mkdir()
        file = self.tmp / 'file'
        file.touch()
        for value in (alias, alias / 'inside', file, self.tmp / 'missing', 'relative-path', self.root / '..' / 'profile'):
            with self.subTest(value), patch.dict(os.environ, {KEY: str(value)}):
                with self.assertRaises(HTTPException) as error:
                    _local_process_environment(self.payload, None)
                self.assertEqual(error.exception.status_code, 503)
                self.assertEqual(error.exception.detail, 'EXECUTION_PROCESS_PROFILE_ROOT_INVALID')

    async def test_ambient_setting_never_leaks_into_generic_subprocesses(self):
        node = which('node')
        if not node:
            self.skipTest('Node is required for the managed runner.')
        runner = self.tmp / 'runner.mjs'
        runner.write_text("process.stdin.resume(); process.stdout.write(JSON.stringify(process.env.SFDC_PROCESS_PROFILE_ROOT ?? null))")
        for overrides, expected in ((None, None), (_local_process_environment(self.payload, None), str(self.root)),
                                    (_local_process_environment(self.payload.model_copy(update={'operation': 'GENERATE'}), None), None)):
            actual = await run_process(node, runner, str(self.tmp), 10, b'{}', overrides)
            self.assertEqual(json.loads(actual), expected)
