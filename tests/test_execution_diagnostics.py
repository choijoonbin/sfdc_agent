import json
import asyncio
import os
import signal
from importlib.resources import files
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from sfdc_agent.execution_diagnostics import decode_worker_failure, safe_diagnostic
import test_managed_execution as fixtures
from sfdc_agent.kiro_processes import _snapshot


DIAGNOSTIC = {'schemaVersion': 1, 'code': 'FIGMA_RATE_LIMITED', 'stage': 'source-preparation', 'retryAfterSeconds': 282454}


def packet(value=DIAGNOSTIC):
    return json.dumps({'protocolVersion': 1, 'status': 'FAILED', 'error': value}).encode()


class DiagnosticContractTests(unittest.TestCase):
    def test_reference_handoff_and_bundle_validation_keep_safe_specific_stages(self):
        for code, stage in [('KIRO_IMAGE_DELIVERY_UNVERIFIED', 'provider-input'),
                            ('KIRO_HEADLESS_INVALID', 'provider-response'),
                            ('KIRO_HEADLESS_INCOMPLETE', 'provider-response'),
                            ('SOURCE_REFERENCE_CHANGED', 'output-validation'),
                            ('KIRO_INVALID_BUNDLE', 'generation'), ('KIRO_INVALID_LWC_TEMPLATE', 'generation'),
                            ('KIRO_INVALID_LWC_CSS', 'generation'), ('KIRO_INVALID_LWC_JS', 'generation'),
                            ('KIRO_INVALID_NOVA_BINDING', 'generation'), ('KIRO_INVALID_NOVA_EVENT', 'generation'),
                            ('KIRO_INVALID_NOVA_PROPERTY', 'generation'), ('KIRO_UNKNOWN_LWC_COMPONENT', 'generation'),
                            ('KIRO_FIGMA_CONTEXT_UNAVAILABLE', 'source-preparation'),
                            ('KIRO_FIGMA_CONTEXT_UNVERIFIED', 'source-preparation'),
                            ('KIRO_FIGMA_SOURCE_MISMATCH', 'source-preparation')]:
            value = {'schemaVersion': 1, 'code': code, 'stage': stage}
            self.assertEqual(decode_worker_failure(packet(value)), value)
            for extra in ({'message': 'private-source'}, {'png': 'private-image'}, {'retryAfterSeconds': 1}):
                self.assertIsNone(decode_worker_failure(packet({**value, **extra})))
            self.assertIsNone(safe_diagnostic({**value, 'stage': 'analysis'}))

    def test_checkpoint_capacity_keeps_the_declared_preparation_code_without_new_wire_fields(self):
        value = {'schemaVersion': 1, 'code': 'SCREEN_ANALYSIS_TOO_LARGE', 'stage': 'source-preparation'}
        self.assertEqual(safe_diagnostic(value), value)
        self.assertEqual(decode_worker_failure(packet(value)), value)
        self.assertIsNone(safe_diagnostic({**value, 'stage': 'analysis'}))
        self.assertIsNone(safe_diagnostic({**value, 'message': 'private-provider-value'}))
        self.assertIsNone(safe_diagnostic({**value, 'retryAfterSeconds': 1}))

    def test_oversize_source_context_preserves_only_its_declared_safe_code_and_phase(self):
        for code in ('KIRO_REST_CONTEXT_TOO_LARGE', 'KIRO_LOCAL_CONTEXT_TOO_LARGE'):
            value = {'schemaVersion': 1, 'code': code, 'stage': 'source-preparation'}
            with self.subTest(code=code):
                self.assertEqual(safe_diagnostic(value), value)
                self.assertEqual(decode_worker_failure(packet(value)), value)
                self.assertIsNone(safe_diagnostic({**value, 'stage': 'generation'}))
                self.assertIsNone(safe_diagnostic({**value, 'message': 'private-provider-value'}))
                self.assertIsNone(safe_diagnostic({**value, 'contextBytes': 625664}))
                self.assertIsNone(safe_diagnostic({**value, 'scopeMemberId': '50:2'}))
                self.assertIsNone(safe_diagnostic({**value, 'retryAfterSeconds': 1}))

    def test_planning_and_scope_selection_descriptors_remain_bounded_source_preparation_errors(self):
        for code in ('SCREEN_SCOPE_SELECTION_REQUIRED', 'SCREEN_RENDER_ROOT_AMBIGUOUS', 'SCREEN_RENDER_ROOT_INVALID',
                     'SCREEN_PLANNING_STRUCTURE_INVALID', 'SCREEN_PLANNING_EVIDENCE_TOO_LARGE', 'SCREEN_PLANNING_SOURCE_CHANGED'):
            value={'schemaVersion':1,'code':code,'stage':'source-preparation'}
            self.assertEqual(safe_diagnostic(value),value)
            self.assertEqual(decode_worker_failure(packet(value)),value)
            self.assertIsNone(safe_diagnostic({**value,'stage':'generation'}))
            self.assertIsNone(safe_diagnostic({**value,'rawSource':'private-provider-value'}))
        self.assertIsNone(safe_diagnostic({'schemaVersion':1,'code':'SCREEN_SCOPE_SELECTION_REQUIRED_OTHER','stage':'source-preparation'}))

    def test_logical_scope_descriptors_preserve_only_the_declared_safe_phase(self):
        expected = {
            'SCREEN_SCOPE_SOURCE_CHANGED': ('analysis', 'generation'),
            'SCREEN_SCOPE_SOURCE_UNVERIFIED': ('source-preparation',),
            'SCREEN_SCOPE_CAPTURE_LIMIT': ('source-preparation',),
            'SCREEN_SCOPE_REVIEW_REQUIRED': ('generation',),
            'SCREEN_SCOPE_REVIEW_INVALID': ('generation',),
            'SCREEN_SCOPE_REVIEW_CHANGED': ('generation',),
            'SCREEN_SCOPE_SURFACE_UNAVAILABLE': ('generation',),
            'SCREEN_SCOPE_STANDARD_REQUIRED': ('runtime',),
            'SCREEN_SCOPE_ASYNC_GENERATION_REQUIRED': ('generation',),
            'EXECUTION_LOGICAL_SCOPE_INVALID': ('output-validation',),
            'LOGICAL_SURFACE_BUNDLE_INVALID': ('generation',),
            'KIRO_INVALID_LOGICAL_CHILD_EVENT': ('generation',),
        }
        for code, stages in expected.items():
            for stage in stages:
                value = {'schemaVersion': 1, 'code': code, 'stage': stage}
                with self.subTest(code=code, stage=stage):
                    self.assertEqual(safe_diagnostic(value), value)
                    self.assertEqual(decode_worker_failure(packet(value)), value)
                    self.assertIsNone(safe_diagnostic({**value, 'message': 'private-provider-value'}))
                    self.assertIsNone(safe_diagnostic({**value, 'credential': 'private-provider-value'}))
                    self.assertIsNone(safe_diagnostic({**value, 'stage': 'untrusted-provider-stage'}))
        self.assertIsNone(safe_diagnostic({'schemaVersion': 1, 'code': 'SCREEN_SCOPE_REVIEW_UNKNOWN', 'stage': 'generation'}))

    def test_quota_hint_survives_without_raw_worker_or_provider_text(self):
        self.assertEqual(decode_worker_failure(packet()), DIAGNOSTIC)
        self.assertEqual(safe_diagnostic(DIAGNOSTIC), DIAGNOSTIC)

    def test_unknown_ambiguous_or_unbounded_metadata_is_rejected(self):
        invalid = [
            {**DIAGNOSTIC, 'message': 'private-provider-value'},
            {**DIAGNOSTIC, 'code': 'private-provider-value'},
            {**DIAGNOSTIC, 'schemaVersion': True},
            {**DIAGNOSTIC, 'stage': 'generation'},
            *[{**DIAGNOSTIC, 'retryAfterSeconds': value} for value in [True, -1, 0, 604801, '5']],
        ]
        for value in invalid:
            with self.subTest(value=value):
                self.assertIsNone(decode_worker_failure(packet(value)))
        for raw in [b'private-provider-value', packet() + b'{}',
                    packet().replace(b'"schemaVersion": 1', b'"schemaVersion":1,"schemaVersion":1'),
                    packet() + b' ' * 1025]:
            self.assertIsNone(decode_worker_failure(raw))

    def test_packaged_policy_matches_declared_canonical_engine(self):
        self.assertIn('SFDC_MANAGED_ENGINE_ROOT', os.environ, 'Declare the approved Node runtime for the policy contract.')
        root = Path(os.environ['SFDC_MANAGED_ENGINE_ROOT'])
        self.assertTrue(root.is_absolute(), 'The declared Node runtime must be an absolute path.')
        canonical = (root/'nextbss/shared/execution-diagnostics-policy.json').read_bytes()
        self.assertEqual(canonical, files('sfdc_agent').joinpath('execution_diagnostics_policy.json').read_bytes())
        # BACK checks its actual packaged JAR policy in its artifact delivery gate.


class ActualWorkerDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ManagedExecutionTests.setUp
    request = fixtures.ManagedExecutionTests.request
    write_runner = fixtures.ManagedExecutionTests.write_runner

    async def test_direct_rest_selector_is_accepted_only_for_the_bound_source_on_the_actual_http_route(self):
        capabilities = Path(self.directory) / 'nextbss/engine/managed-runtime-capabilities.json'
        value = json.loads(capabilities.read_text())
        value.update(sourceAcquisitionVersion=1, sourceAcquisitions=['REST_FIRST'])
        capabilities.write_text(json.dumps(value))
        replacement = """
analysis.source.version = 'fixture-version';
analysis.analysisMethod = 'nova'; analysis.sourceDigest = 'f'.repeat(64); analysis.digest = 'e'.repeat(64);
analysis.contract = {schemaVersion:1,analysisEngine:'NOVA',sourceAcquisition:'REST_FIRST',actualAcquisition:'REST',
  sourceDigest:'a'.repeat(64),sceneSha256:'d'.repeat(64),designReleaseId:request.designReleaseId,
  promptReleaseId:request.promptReleaseId,generatorSourceSha256:'c'.repeat(64)};
analysis.allowedGenerationEngines = ['NOVA','KIRO'];
analysis.generationOptions = [{engine:'NOVA',available:true},{engine:'KIRO',available:true}];
analysis.sourceEvidence = {schemaVersion:2,rawSnapshotSha256:'a'.repeat(64),sceneSha256:'d'.repeat(64),
  identity:{fileKey:'FrameDocument',nodeId:'1:2',actualRevision:'fixture-version',requestedRevision:'fixture-version'},
  provenance:{kind:'figma-rest',remoteRevisionLinked:true}};
const raw = Buffer.from(JSON.stringify({analysis,input:{request,plan:'opaque-protocol-fixture',screenInput:{schemaVersion:1,
  sourceAcquisition:'REST_FIRST',actualAcquisition:'REST',sourceDigest:'a'.repeat(64),sceneSha256:'d'.repeat(64),sourceStorage:'nova-plan'}}}));
"""
        original = "const raw = Buffer.from(JSON.stringify(request.kind === 'STORY' ? analysis : {analysis,input:{request}}));"
        self.assertIn(original, fixtures.ANALYSIS_SCRIPT)
        self.write_runner(fixtures.ANALYSIS_SCRIPT.replace(original, replacement))
        payload = {**fixtures.EXECUTION, 'sourceAcquisition': 'REST_FIRST', 'renderNodeId': '1:2',
                   'sourceReference': 'https://www.figma.com/design/FrameDocument?node-id=1-2&version-id=fixture-version'}
        status, body, _ = await self.request(payload)
        self.assertEqual(status, 200)
        self.assertEqual(body['status'], 'REVIEW_REQUIRED')
        for render in ['1:3', '9:9']:
            with self.subTest(render=render):
                status, body, _ = await self.request({**payload, 'renderNodeId': render})
                self.assertEqual(status, 502)
                self.assertEqual(body, {'schemaVersion': 1, 'code': 'EXECUTION_OUTPUT_INVALID', 'stage': 'output-validation'})

    async def test_export_validation_failure_uses_existing_output_diagnostic_without_private_exception(self):
        self.write_runner(fixtures.ANALYSIS_SCRIPT.replace("producerRuntimeSha256:'b'.repeat(64)",
                                                         "producerRuntimeSha256:'c'.repeat(64)"))
        status, body, _ = await self.request(fixtures.EXECUTION)
        self.assertEqual(status, 502)
        self.assertEqual(body, {'schemaVersion': 1, 'code': 'EXECUTION_OUTPUT_INVALID', 'stage': 'output-validation'})
        self.assertNotIn('ANALYSIS_OUTPUT_INVALID', json.dumps(body))
        self.assertNotIn(self.directory, json.dumps(body))

    async def test_storage_publication_failure_is_not_misclassified_as_output_validation(self):
        storage = Mock()
        storage.prepare.return_value = {}
        storage.publish_output.side_effect = ValueError('private-storage-diagnostic')
        self.write_runner(fixtures.ANALYSIS_SCRIPT)
        with patch('sfdc_agent.managed_execution.ManagedObjectStorage.configured', return_value=storage):
            status, body, _ = await self.request(fixtures.EXECUTION)
        self.assertEqual(status, 502)
        self.assertEqual(body, {'detail': 'Managed execution did not return a usable result.'})
        self.assertNotIn('private-storage-diagnostic', json.dumps(body))
        storage.publish_output.assert_called_once()

    async def test_zero_exit_does_not_hide_invalid_output_or_trust_a_failure_packet(self):
        diagnostic = {'schemaVersion': 1, 'code': 'EXECUTION_OUTPUT_INVALID', 'stage': 'output-validation'}
        bad = [b'private-worker-output', b'[]', b'{"status":"COMPLETED","title":"private-worker-output"}', packet()]
        for output in bad:
            self.write_runner('process.stdout.write(' + repr(output.decode()) + ');')
            with self.subTest(output=bad.index(output)):
                status, body, _ = await self.request(fixtures.GENERATION)
                self.assertEqual(status, 502)
                self.assertEqual(body, diagnostic)
                self.assertNotIn('private-worker-output', json.dumps(body))
        self.write_runner(fixtures.GENERATION_SCRIPT)
        status, body, _ = await self.request(fixtures.GENERATION)
        self.assertEqual(status, 200)
        self.assertEqual(body['status'], 'COMPLETED')

    async def test_compile_failure_packet_keeps_its_existing_specific_code(self):
        for code in ['KIRO_LWC_COMPILE', 'KIRO_INVALID_LWC_TEMPLATE', 'KIRO_INVALID_LWC_CSS', 'KIRO_INVALID_LWC_JS',
                     'NOVA_GENERATED_JS_INVALID', 'NOVA_MODULE_IMPORT_UNVERIFIED',
                     'KIRO_INVALID_NOVA_PROPERTY', 'MISSING_COMPONENT_SOURCE']:
            diagnostic = {'schemaVersion': 1, 'code': code, 'stage': 'generation'}
            self.write_runner('process.stdout.write(' + repr(packet(diagnostic).decode()) + ');process.exitCode=1;')
            status, body, _ = await self.request(fixtures.GENERATION)
            self.assertEqual(status, 502)
            self.assertEqual(body, diagnostic)

    async def test_reference_handoff_failure_reaches_service_with_output_validation_code(self):
        value = {'schemaVersion': 1, 'code': 'SOURCE_REFERENCE_CHANGED', 'stage': 'output-validation'}
        self.write_runner("process.stderr.write('private-png-and-provider-response'); process.stdout.write(" + repr(packet(value).decode()) + "); process.exitCode=1;")
        status, body, _ = await self.request(fixtures.EXECUTION)
        self.assertEqual(status, 502)
        self.assertEqual(body, value)

    async def test_node_nonzero_exit_reaches_service_as_safe_failure_and_keeps_stderr_private(self):
        self.write_runner("process.stderr.write('private-provider-value'); process.stdout.write(" + repr(packet().decode()) + "); process.exitCode=4;")
        status, body, _ = await self.request(fixtures.EXECUTION)
        self.assertEqual(status, 502)
        self.assertEqual(body, DIAGNOSTIC)
        self.assertNotIn('private-provider-value', json.dumps(body))

    async def test_success_or_spoofed_unstructured_output_never_becomes_a_safe_failure(self):
        for output in [packet({**DIAGNOSTIC, 'message': 'private-provider-value'}), b'private-provider-value']:
            self.write_runner('process.stdout.write(' + repr(output.decode()) + '); process.exitCode=2;')
            status, body, _ = await self.request(fixtures.EXECUTION)
            self.assertEqual(status, 502)
            self.assertNotIn('private-provider-value', json.dumps(body))
            self.assertNotIn('code', body)

    @unittest.skipUnless(os.name == 'posix', 'Process-group cleanup requires POSIX')
    async def test_failed_exited_worker_cannot_leave_a_closed_stdout_child_running(self):
        marker=Path(self.directory)/'owned-child.json'
        self.write_runner("import {spawn} from 'node:child_process'; import {writeFileSync} from 'node:fs';\n"
            "const child=spawn(process.execPath,['-e','setInterval(()=>{},1000)'],{stdio:'ignore'});child.unref();\n"
            "writeFileSync("+json.dumps(str(marker))+",JSON.stringify({child:child.pid,parent:process.pid}));\n"
            "process.stdout.write("+repr(packet().decode())+");process.exitCode=2;")
        child=None
        try:
            status,body,_=await self.request(fixtures.EXECUTION)
            self.assertEqual(status,502);self.assertEqual(body,DIAGNOSTIC)
            child=json.loads(marker.read_text())['child']
            for _ in range(40):
                if not any(row.pid==child and not row.state.startswith('Z') for row in _snapshot()):
                    break
                await asyncio.sleep(0.025)
            self.assertFalse(any(row.pid==child and not row.state.startswith('Z') for row in _snapshot()))
        finally:
            if child is not None:
                try:os.kill(child,signal.SIGKILL)
                except ProcessLookupError:pass
