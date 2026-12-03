import copy
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest

from sfdc_agent.config import ui_root
from sfdc_agent.screen_input_event_protocol import (POLICY_SHA256, InputEventProtocol,
    bind_session_input_event_protocol, input_event_protocol_capability, input_event_protocol_for_fields,
    input_event_protocol_receipt, input_event_source_node_ids, render_input_event_protocol,
    validate_input_event_protocol)


def evidence():
    return {'fileKey': 'SyntheticFile', 'nodeId': '1:1', 'name': 'nextBssSyntheticInput',
            'reviewedAnalysis': {'id': 'synthetic-analysis', 'digest': 'a' * 64, 'sourceDigest': 'b' * 64},
            'designReleaseId': 'nextbss-1.9-' + 'c' * 64,
            'sourceContext': {'nodes': [{'id': '1:2'}, {'id': '1:1'}, {'id': '1:2'}]},
            'sourceSections': [{'nodeId': '9:9', 'text': '<input data-node-id="9:9" />'}],
            'actions': [{'nodeId': '8:8'}], 'mcpObservations': {'facts': [{'nodeId': '7:7'}]}}


def node_protocol(fields):
    module = ui_root() / 'nextbss/server/kiro-input-event-contract.mjs'
    code = ('import {createInputEventProtocol,screenInputEventProtocolCapability} from '
            + json.dumps(module.as_uri()) + ';let raw="";for await(const c of process.stdin)raw+=c;'
            'process.stdout.write(JSON.stringify(createInputEventProtocol(JSON.parse(raw),screenInputEventProtocolCapability)));')
    result = subprocess.run(['node', '--input-type=module', '-e', code],
                            input=json.dumps(fields, ensure_ascii=False).encode(), stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=10, check=True)
    return json.loads(result.stdout)


class ScreenInputEventProtocolTests(unittest.TestCase):
    def test_cross_language_policy_and_source_binding_match_without_mutating_raw_evidence(self):
        for change in ({}, {'componentLibrary': {'schemaVersion': 1, 'family': 'NOVA_PUBLIC',
                'libraryVersion': '1.0.0', 'descriptorSha256': 'd' * 64, 'contractSha256': 'e' * 64,
                'moduleManifestSha256': 'f' * 64, 'tokenCssSha256': '0' * 64}},
                {'reviewedAnalysis': {'id': 'synthetic-분석-😀', 'digest': 'a' * 64}}):
            fields = {**evidence(), **change}
            before = copy.deepcopy(fields)
            protocol = node_protocol(fields)
            self.assertEqual(protocol['policySha256'], POLICY_SHA256)
            self.assertEqual(validate_input_event_protocol(protocol, fields, 'screen.generate'), protocol)
            self.assertEqual(input_event_source_node_ids(fields), ['1:1', '1:2'])
            self.assertEqual(fields, before)
            self.assertEqual(input_event_protocol_receipt(protocol), protocol)

    def test_unadvertised_legacy_prompt_bytes_and_response_schema_remain_unchanged(self):
        original = 'EXACT PINNED TASK\n{"source":"합성"}\n'
        self.assertEqual(render_input_event_protocol(original, None, 'screen.generate'), original)
        self.assertIsNone(input_event_protocol_for_fields('screen.generate', evidence()))
        fields = evidence(); fields['inputEventProtocol'] = node_protocol(fields)
        wrapped = render_input_event_protocol(original, fields['inputEventProtocol'], 'screen.generate')
        self.assertTrue(wrapped.endswith(original))
        self.assertEqual(wrapped.count('ORIGINAL PINNED GENERATION TASK:'), 1)
        self.assertNotIn('sfdcAnalysisStream', wrapped)
        self.assertIn('no event telemetry or extra envelope', wrapped)

    def test_explicit_null_wrong_policy_scope_or_review_digest_are_rejected(self):
        fields = evidence(); protocol = node_protocol(fields)
        for bad in (None, {}, {**protocol, 'policySha256': '0' * 64},
                    {**protocol, 'sourceScopeSha256': '0' * 64}, {**protocol, 'bindingSha256': '0' * 64},
                    {**protocol, 'value': 'untrusted'}, {**protocol, 'schemaVersion': True}):
            with self.subTest(kind=type(bad).__name__), self.assertRaises(ValueError):
                validate_input_event_protocol(bad, fields, 'screen.generate')
        for mutate in ('digest', 'sourceDigest'):
            changed = copy.deepcopy(fields); changed['reviewedAnalysis'][mutate] = '0' * 64
            with self.assertRaises(ValueError): validate_input_event_protocol(protocol, changed, 'screen.generate')
        with self.assertRaises(ValueError): validate_input_event_protocol(protocol, fields, 'screen.review-plan')
        with self.assertRaises(ValueError):
            input_event_source_node_ids({**fields, 'sourceContext': {'nodes': [{'id': '1:2'}]}})
        with self.assertRaises(ValueError): input_event_source_node_ids({**fields, 'sourceContext': 'invalid'})

    def test_repair_keeps_exact_opted_in_binding_and_legacy_never_silently_drops_it(self):
        fields = evidence(); fields['inputEventProtocol'] = node_protocol(fields)
        session = SimpleNamespace()
        first = bind_session_input_event_protocol(session, 'screen.generate', fields)
        repair = {'local': True, 'diagnostic': 'synthetic', 'evidence': fields, 'previousDraft': '{}'}
        self.assertEqual(bind_session_input_event_protocol(session, 'screen.repair', repair), first)
        missing = copy.deepcopy(fields); missing.pop('inputEventProtocol')
        with self.assertRaises(ValueError):
            bind_session_input_event_protocol(session, 'screen.repair', {**repair, 'evidence': missing})
        changed = copy.deepcopy(fields); changed['reviewedAnalysis']['sourceDigest'] = 'd' * 64
        changed['inputEventProtocol'] = node_protocol(changed)
        with self.assertRaises(ValueError):
            bind_session_input_event_protocol(session, 'screen.repair', {**repair, 'evidence': changed})
        self.assertEqual(bind_session_input_event_protocol(session, 'screen.generate', changed), changed['inputEventProtocol'])
        with self.assertRaises(ValueError):
            bind_session_input_event_protocol(session, 'screen.repair', repair)
        child = copy.deepcopy(fields); child['name'] = 'nextBssSyntheticChild'
        child['inputEventProtocol'] = node_protocol(child)
        self.assertIsNotNone(bind_session_input_event_protocol(session, 'screen.generate', child))
        legacy = SimpleNamespace()
        self.assertIsNone(bind_session_input_event_protocol(legacy, 'screen.generate', missing))
        self.assertFalse(hasattr(legacy, '_input_event_protocols'))
        with self.assertRaises(ValueError):
            bind_session_input_event_protocol(SimpleNamespace(), 'screen.review-plan', fields)

    def test_contract_is_closed_and_pinned_to_the_reviewed_generation_not_an_ai_response(self):
        capability = input_event_protocol_capability()
        self.assertEqual(set(capability), {'schemaVersion', 'policyVersion', 'policySha256'})
        self.assertEqual(POLICY_SHA256, '33f43b03477a029aef286c882c4b08f3efd91a8fbc735627e611f9e434787ef6')
        fields = evidence(); protocol = node_protocol(fields)
        self.assertEqual(set(InputEventProtocol.model_validate(protocol).model_dump()),
            {'schemaVersion', 'policyVersion', 'policySha256', 'sourceScopeSha256', 'bindingSha256'})
        with self.assertRaises(ValueError):
            render_input_event_protocol('task', {**protocol, 'policySha256': 'f' * 64}, 'screen.repair')
