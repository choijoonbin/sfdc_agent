import base64
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import tempfile
from time import time
from uuid import uuid4
import unittest
from unittest.mock import patch

from pydantic import ValidationError
from sfdc_agent.managed_execution import ExecutionRequest, _requires_remote_figma, _check_component_library_configuration
from sfdc_agent.screen_analysis_contract import validate_checkpoint


def checkpoint(engine='NOVA', acquisition='REST_FIRST', actual='REST', archive=None):
    contract={'schemaVersion':1,'analysisEngine':engine,'sourceAcquisition':acquisition,'actualAcquisition':actual,
              'sourceDigest':'a'*64,'designReleaseId':'nextbss-1.9-'+'b'*64,'promptReleaseId':'prompts-v1','generatorSourceSha256':'c'*64}
    captured={'schemaVersion':1,'sourceAcquisition':acquisition,'actualAcquisition':actual,'sourceDigest':'a'*64,
              'sourceStorage':'mcp-evidence' if actual=='MCP' else 'nova-plan'}
    if actual!='MCP':
        contract['sceneSha256']='d'*64;captured['sceneSha256']='d'*64
    engines=['KIRO'] if actual=='MCP' else ['NOVA','KIRO']
    analysis={'id':str(uuid4()),'digest':'e'*64,'sourceDigest':'f'*64,'analysisMethod':engine.lower(),'contract':contract,
              'allowedGenerationEngines':engines,'generationOptions':[{'engine':value,'available':value in engines} for value in ('NOVA','KIRO')],
              'source':{'local':actual=='LOCAL_FILE','version':'local-'+archive if archive else 'fixture-version'}}
    source_input={'screenInput':captured}
    if actual=='MCP':source_input['mcpSource']={'snapshotId':'a'*64}
    else:source_input['plan']='opaque-protocol-fixture'
    return {'analysis':analysis,'input':source_input}


def encoded(record):
    raw=json.dumps(record,ensure_ascii=False,separators=(',',':')).encode()
    return {'id':record['analysis']['id'],'digest':sha256(raw).hexdigest(),'bytes':base64.b64encode(raw).decode()}


def request(record, engine='KIRO', acquisition='REST_FIRST', archive=None, measured=False):
    tenant,workspace=str(uuid4()),str(uuid4())
    payload={'jobId':str(uuid4()),'attempt':1,'executionScope':{'tenantId':tenant,'workspaceId':workspace,'actorUserId':str(uuid4())},
             'timeoutSeconds':90,'deadlineEpochSeconds':int(time())+91,'kind':'SCREEN','engine':engine,'operation':'GENERATE',
             'sourceReference':'https://www.figma.com/design/Fixture?node-id=1-2&page-id=1-1',
             'designReleaseId':'nextbss-1.9-'+'b'*64,'promptReleaseId':'prompts-v1','analysisJobId':str(uuid4()),
             'analysis':encoded(record),'sourceAcquisition':acquisition}
    if archive:
        payload['archive']={'tenantId':tenant,'workspaceId':workspace,'fileKey':'Fixture','sha256':archive}
        if measured:payload.update(inputMode='MEASURED',sourceVersion='local-'+archive)
        else:payload['sourceReference']='figma-local://Fixture/source?node-id=1-2&page-id=1-1'
    return payload


def direct_rest_analysis():
    record = checkpoint()
    source = record['analysis']['source']
    source.update(fileKey='Fixture', nodeId='1:2')
    record['analysis']['sourceEvidence'] = {
        'schemaVersion': 2, 'rawSnapshotSha256': 'a' * 64, 'sceneSha256': 'd' * 64,
        'identity': {'fileKey': 'Fixture', 'nodeId': '1:2', 'actualRevision': 'fixture-version', 'requestedRevision': 'fixture-version'},
        'provenance': {'kind': 'figma-rest', 'remoteRevisionLinked': True}}
    payload = request(record, engine='NOVA')
    payload.pop('analysis');payload.pop('analysisJobId')
    payload.update(operation='ANALYZE', renderNodeId='1:2')
    payload['sourceReference'] += '&version-id=fixture-version'
    return record, payload


class ScreenAnalysisContractTests(unittest.TestCase):
    def test_private_source_blob_replaces_inline_plan_and_is_bound_to_the_execution_scope(self):
        record = checkpoint()
        payload = request(record)
        del record['input']['plan']
        blob = {'schemaVersion': 1, 'sha256': '1' * 64, 'sizeBytes': 1024,
                **{key: payload['executionScope'][key] for key in ('tenantId', 'workspaceId')}}
        record['input']['screenInput']['sourceBlob'] = blob
        payload['analysis'] = encoded(record)
        self.assertEqual(ExecutionRequest.model_validate(payload)._screen_contract['sourceBlob'], blob)

        for changed in ({'workspaceId': str(uuid4())}, {'tenantId': str(uuid4())}, {'sizeBytes': 18 * 1024 * 1024 + 4},
                        {'sizeBytes': 1}, {'path': '/untrusted'}, {'sha256': '../unknown'}, {'schemaVersion': True}):
            altered = deepcopy(record)
            altered['input']['screenInput']['sourceBlob'].update(changed)
            with self.subTest(changed=changed), self.assertRaises(ValidationError):
                ExecutionRequest.model_validate({**payload, 'analysis': encoded(altered)})
        record['input']['plan'] = 'simultaneous-opaque-plan'
        with self.assertRaises(ValidationError):
            ExecutionRequest.model_validate({**payload, 'analysis': encoded(record)})

    def test_direct_rest_frame_explicit_same_id_uses_the_real_analysis_request_and_output_shape(self):
        record, payload = direct_rest_analysis()
        actual = ExecutionRequest.model_validate(payload)
        result = validate_checkpoint(actual, encoded(record))
        self.assertEqual(result['contract']['actualAcquisition'], 'REST')
        self.assertNotIn('planningSelection', record['analysis'])
        self.assertNotIn('planningImageSource', result)
        # Live REST may omit a requested revision while proving its returned one.
        payload['sourceReference'] = payload['sourceReference'].replace('&version-id=fixture-version', '')
        record['analysis']['sourceEvidence']['identity']['requestedRevision'] = None
        validate_checkpoint(ExecutionRequest.model_validate(payload), encoded(record))

    def test_direct_rest_selection_never_authorizes_a_child_alias_missing_evidence_or_changed_pin(self):
        changes = [
            lambda r, p: p.update(renderNodeId='1:3'),
            lambda r, p: r['analysis']['source'].update(nodeId='1:3'),
            lambda r, p: r['analysis']['source'].update(fileKey='OtherFile'),
            lambda r, p: r['analysis']['source'].update(version='different-version'),
            lambda r, p: r['analysis']['source'].update(local=True),
            lambda r, p: r['analysis']['source'].update(local=None),
            lambda r, p: r['analysis']['source'].update(local=0),
            lambda r, p: r['analysis']['source'].update(local='false'),
            lambda r, p: r['analysis'].pop('sourceEvidence'),
            lambda r, p: r['analysis']['sourceEvidence'].update(schemaVersion=1),
            lambda r, p: r['analysis']['sourceEvidence'].update(schemaVersion=True),
            lambda r, p: r['analysis']['sourceEvidence']['identity'].update(nodeId='1:3'),
            lambda r, p: r['analysis']['sourceEvidence']['identity'].update(fileKey='OtherFile'),
            lambda r, p: r['analysis']['sourceEvidence']['identity'].update(actualRevision='different-version'),
            lambda r, p: r['analysis']['sourceEvidence']['identity'].update(requestedRevision=None),
            lambda r, p: r['analysis']['sourceEvidence']['provenance'].update(remoteRevisionLinked=False),
            lambda r, p: r['analysis']['sourceEvidence']['provenance'].update(remoteRevisionLinked=1),
            lambda r, p: r['analysis']['sourceEvidence']['provenance'].update(kind='figma-mcp'),
            lambda r, p: r['analysis']['sourceEvidence'].update(rawSnapshotSha256='0' * 64),
            lambda r, p: r['analysis']['sourceEvidence'].update(sceneSha256='0' * 64),
            lambda r, p: r['input']['screenInput'].update(sourceDigest='0' * 64),
            lambda r, p: r['input']['screenInput'].update(sceneSha256='0' * 64),
            lambda r, p: r['analysis']['contract'].update(planningSelectionSha256='0' * 64),
        ]
        for index, change in enumerate(changes):
            record, payload = direct_rest_analysis();change(record, payload)
            with self.subTest(change=index), self.assertRaisesRegex(ValueError, 'SCREEN_ANALYSIS_CONTRACT_INVALID'):
                validate_checkpoint(ExecutionRequest.model_validate(payload), encoded(record))

    def test_direct_selection_rejects_ambiguous_queries_foreign_origin_and_unverified_mcp(self):
        for suffix in ['&node-id=1-2', '&node-id=1-3', '&version-id=fixture-version', '&version=fixture-version']:
            record, payload = direct_rest_analysis();payload['sourceReference'] += suffix
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, 'SCREEN_ANALYSIS_CONTRACT_INVALID'):
                validate_checkpoint(ExecutionRequest.model_validate(payload), encoded(record))
        record, payload = direct_rest_analysis()
        for url in [payload['sourceReference'].replace('www.figma.com', 'untrusted.invalid'),
                    payload['sourceReference'].replace('https:', 'http:'),
                    payload['sourceReference'].replace('www.figma.com', 'user@www.figma.com'),
                    payload['sourceReference'].replace('www.figma.com', 'www.figma.com:8443'),
                    payload['sourceReference'].replace('/Fixture?', '/%46ixture?'),
                    payload['sourceReference'].replace('node-id=1-2', 'node-id=')]:
            changed = {**payload, 'sourceReference': url}
            # Some malformed URLs are already refused by the outer API schema.
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_checkpoint(ExecutionRequest.model_validate(changed), encoded(record))
        record, payload = direct_rest_analysis()
        record['analysis']['contract'].update(sourceAcquisition='MCP_ONLY', actualAcquisition='MCP')
        record['input']['screenInput'].update(sourceAcquisition='MCP_ONLY', actualAcquisition='MCP')
        payload['engine'] = 'KIRO';payload['sourceAcquisition'] = 'MCP_ONLY'
        record['analysis']['contract']['analysisEngine'] = 'KIRO';record['analysis']['analysisMethod'] = 'kiro'
        with self.assertRaisesRegex(ValueError, 'SCREEN_ANALYSIS_CONTRACT_INVALID'):
            validate_checkpoint(ExecutionRequest.model_validate(payload), encoded(record))

    def test_parent_and_render_selection_are_digest_bound_without_upgrading_legacy(self):
        record=checkpoint()
        selection={'schemaVersion':1,'requestedNodeId':'1:2','planningRootId':'1:2','renderNodeId':'1:3','sourceVersion':'fixture-version',
                   'planningSourceSha256':'1'*64,'renderSourceSha256':'2'*64,'evidenceSha256':'3'*64}
        digest=sha256(json.dumps(selection,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        record['analysis']['planningSelection']=selection
        record['analysis']['source']['nodeId']='1:3'
        record['analysis']['contract']['planningSelectionSha256']=digest
        record['input']['screenInput']['planningSelectionSha256']=digest
        checked=ExecutionRequest.model_validate(request(record))
        self.assertEqual(checked._screen_contract['contract']['planningSelectionSha256'],digest)
        for field,value in [('requestedNodeId','9:9'),('renderNodeId','9:9'),('sourceVersion','other'),('evidenceSha256','4'*64),('extra','forbidden')]:
            changed=deepcopy(record);changed['analysis']['planningSelection'][field]=value
            with self.subTest(field=field),self.assertRaises(ValidationError):ExecutionRequest.model_validate(request(changed))
        explicit=request(record);explicit['renderNodeId']='1:3'
        with self.assertRaises(ValidationError):ExecutionRequest.model_validate(explicit) # GENERATE cannot override.
        legacy=checkpoint();self.assertNotIn('planningSelection',ExecutionRequest.model_validate(request(legacy)).analysis)

    def test_render_node_is_a_bounded_screen_analysis_only_selection(self):
        payload=request(checkpoint());payload.pop('analysis');payload.pop('analysisJobId');payload['operation']='ANALYZE';payload['engine']='NOVA'
        self.assertEqual(ExecutionRequest.model_validate({**payload,'renderNodeId':'1:3'}).renderNodeId,'1:3')
        for value in ['1-3','../1:3','1:'+'3'*160,'']:
            with self.subTest(value=value),self.assertRaises(ValidationError):ExecutionRequest.model_validate({**payload,'renderNodeId':value})
        with self.assertRaises(ValidationError):ExecutionRequest.model_validate({**payload,'kind':'STORY','sourceAcquisition':None,'renderNodeId':'1:3'})

    def test_cross_engine_generation_uses_the_exact_source_and_does_not_require_remote_credentials(self):
        record=checkpoint()
        payload=ExecutionRequest.model_validate(request(record))
        self.assertEqual(payload._screen_contract['contract']['analysisEngine'],'NOVA')
        self.assertEqual(payload.engine,'KIRO')
        self.assertFalse(_requires_remote_figma(payload))
        self.assertNotIn('_screen_contract',payload.model_dump())
        self.assertEqual(payload.analysis,encoded(record))

    def test_api_only_analysis_uses_rest_with_kiro(self):
        payload=request(checkpoint(engine='KIRO',acquisition='REST_ONLY'),acquisition='REST_ONLY')
        payload.pop('analysis');payload.pop('analysisJobId');payload['operation']='ANALYZE'
        checked=ExecutionRequest.model_validate(payload)
        self.assertTrue(_requires_remote_figma(checked))

    def test_analysis_presets_reject_ambiguous_rest_fallback_but_generation_keeps_its_original_policy(self):
        for engine,acquisition in (('NOVA','REST_FIRST'),('KIRO','REST_ONLY'),('KIRO','MCP_ONLY')):
            payload=request(checkpoint(engine=engine,acquisition=acquisition),engine=engine,acquisition=acquisition)
            payload.pop('analysis');payload.pop('analysisJobId');payload['operation']='ANALYZE'
            with self.subTest(engine=engine,acquisition=acquisition):ExecutionRequest.model_validate(payload)
        for engine,acquisition in (('KIRO','REST_FIRST'),('NOVA','REST_ONLY'),('NOVA','MCP_ONLY')):
            payload=request(checkpoint(engine=engine,acquisition=acquisition),engine=engine,acquisition=acquisition)
            payload.pop('analysis');payload.pop('analysisJobId');payload['operation']='ANALYZE'
            with self.subTest(engine=engine,acquisition=acquisition),self.assertRaises(ValidationError):
                ExecutionRequest.model_validate(payload)
        cross_generation=ExecutionRequest.model_validate(request(checkpoint(),engine='KIRO',acquisition='REST_FIRST'))
        self.assertEqual(cross_generation.sourceAcquisition,'REST_FIRST')
        self.assertEqual(cross_generation.engine,'KIRO')

    def test_mcp_cannot_enable_a_deterministic_generator_or_a_fabricated_scene_hash(self):
        record=checkpoint(engine='KIRO',acquisition='MCP_ONLY',actual='MCP')
        self.assertIsNotNone(ExecutionRequest.model_validate(request(record,acquisition='MCP_ONLY'))._screen_contract)
        different_receipt=deepcopy(record);different_receipt['input']['mcpSource']['snapshotId']='0'*64
        with self.assertRaises(ValidationError):ExecutionRequest.model_validate(request(different_receipt,acquisition='MCP_ONLY'))
        with self.assertRaises(ValidationError):ExecutionRequest.model_validate(request(record,engine='NOVA',acquisition='MCP_ONLY'))
        record['analysis']['allowedGenerationEngines'].append('NOVA')
        record['analysis']['generationOptions'][0]['available']=True
        with self.assertRaises(ValidationError):ExecutionRequest.model_validate(request(record,engine='NOVA',acquisition='MCP_ONLY'))

    def test_rehashed_release_source_and_capability_changes_are_rejected(self):
        record=checkpoint()
        for field in ('promptReleaseId','designReleaseId','sourceDigest','analysisEngine','sourceAcquisition'):
            altered=deepcopy(record);altered['analysis']['contract'][field]='different'
            with self.subTest(field=field),self.assertRaises(ValidationError):
                ExecutionRequest.model_validate(request(altered))
        payload=request(record);payload['analysis']['digest']='0'*64
        with self.assertRaises(ValidationError):ExecutionRequest.model_validate(payload)

    def test_local_measured_source_keeps_its_origin_while_selecting_ai_generation(self):
        archive='a'*64
        record=checkpoint(acquisition='LOCAL_FILE',actual='LOCAL_FILE',archive=archive)
        payload=ExecutionRequest.model_validate(request(record,acquisition='LOCAL_FILE',archive=archive,measured=True))
        self.assertEqual(payload.inputMode,'MEASURED')
        self.assertEqual(payload.engine,'KIRO')
        self.assertFalse(_requires_remote_figma(payload))

    def test_unknown_contract_version_does_not_become_a_legacy_request(self):
        record=checkpoint();record['analysis']['contract']['schemaVersion']=2
        with self.assertRaises(ValidationError):ExecutionRequest.model_validate(request(record))

    def test_saved_contract_is_rejected_before_worker_work_when_runtime_does_not_support_it(self):
        payload=ExecutionRequest.model_validate(request(checkpoint()))
        with tempfile.TemporaryDirectory() as directory,patch('sfdc_agent.managed_execution.engine_root',return_value=Path(directory)):
            path=Path(directory)/'nextbss/engine/managed-runtime-capabilities.json';path.parent.mkdir(parents=True)
            caps={'schemaVersion':1,'generationFamilies':[],'sourceAcquisitionVersion':1,'sourceAcquisitions':['REST_FIRST'],
                  'screenPromptContextEncodingVersion':2}
            path.write_text(json.dumps(caps))
            with self.assertRaises(Exception) as failure:_check_component_library_configuration(payload)
            self.assertEqual(failure.exception.detail,'RELEASE_RUNTIME_INCOMPATIBLE')
            caps['screenAnalysisContractVersion']=1;path.write_text(json.dumps(caps))
            _check_component_library_configuration(payload)


if __name__=='__main__':unittest.main()
