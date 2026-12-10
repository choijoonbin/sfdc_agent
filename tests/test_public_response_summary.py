import asyncio
import copy
import json
from time import monotonic
import unittest
from unittest.mock import patch

from sfdc_agent.public_output_observer import PublicOutputObserver
from sfdc_agent.public_response_summary import PublicResponseSummary
from sfdc_agent.public_response_text import PublicResponseText, MAX_RESPONSE_TEXT, REDACTED
from sfdc_agent.managed_execution_progress import ExecutionContext
from sfdc_agent.kiro_headless import HeadlessKiroSession
from tests.test_analysis_messages import Observation
from tests import test_kiro_headless as fixtures
from tests.test_kiro_headless import TEST_KEY, stream, update, completed


def public(text):
    return update('agent_message_chunk', content={'type': 'text', 'text': text})


def parse(value, operation='story.generate', size=17):
    body = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    parser = PublicResponseSummary(operation)
    for at in range(0, len(body), size): parser.feed(body[at:at + size])
    return parser, parser.finish()


class SummaryParserTests(unittest.TestCase):
    def test_long_sources_are_not_retained_and_later_review_facts_survive_the_response_tail(self):
        source = '<template>' + 'NON_RETAINED_CODE_' * 4000 + '</template>'
        body = {'files': {'nextBssStory.html': source, 'nextBssStory.css': ':host{display:block}',
                          'nextBssStory.js': 'export default class Story {}'},
                'unresolved': [{'reason': '선택하지 않은 경우의 안내를 확인해 주세요.'}]}
        parser, summary = parse(body)
        self.assertFalse(summary['partial'])
        self.assertEqual(len(summary['files']), 3)
        self.assertTrue(all(file['complete'] for file in summary['files']))
        self.assertEqual(summary['facts'][0]['text'], '선택하지 않은 경우의 안내를 확인해 주세요.')
        self.assertNotIn('NON_RETAINED_CODE', repr(parser.__dict__))
        self.assertNotIn('content', repr(summary))
        saved = json.loads(json.dumps(summary))
        self.assertEqual(saved, summary, 'A durable snapshot needs no earlier raw prefix after refresh')
        preview = PublicResponseText(); preview.feed(json.dumps(body)); tail, truncated = preview.finish()
        self.assertTrue(truncated)
        self.assertEqual(len(tail), MAX_RESPONSE_TEXT)

    def test_file_receipts_follow_actual_json_value_boundaries(self):
        parser = PublicResponseSummary('screen.generate')
        parser.feed('{"html":')
        self.assertEqual(parser.snapshot()['files'], [])
        parser.feed('"<template>')
        self.assertFalse(parser.snapshot()['files'][0]['complete'])
        parser.feed('"}')
        self.assertTrue(parser.finish()['files'][0]['complete'])
        unfinished, summary = parse('{"html":"<template>')
        self.assertTrue(summary['partial'])
        self.assertFalse(summary['files'][0]['complete'])

    def test_string_contained_fake_fields_and_slash_keys_never_become_facts(self):
        body = {'files': {'nextBssStory.js': 'const fake = {"title":"가짜 제목","message":"가짜 안내"};'},
                'issues/0/message': '가짜 경로', 'nested': {'title': '중첩 가짜'}}
        self.assertEqual(parse(body)[1]['facts'], [])
        self.assertEqual(parse({'issues': {'0': {'message': '가짜 배열'}}}, 'screen.review-plan')[1]['facts'], [])
        self.assertEqual(parse('truncated code ... {"title":"가짜 꼬리"}', 'screen.generate')[1]['facts'], [])
        self.assertEqual(parse('const source = {"title":"가짜 소스"}', 'screen.generate')[1]['facts'], [])

    def test_analysis_envelope_result_is_supported_in_any_member_order_and_messages_are_separate(self):
        for envelope in [
            {'sfdcAnalysisStream': 1, 'messages': ['이전 안내'], 'result': {'mappings': [{'label': '고객명'}]}},
            {'messages': ['가짜 {"title":"중첩"}'], 'result': {'mappings': [{'label': '고객명'}]}, 'sfdcAnalysisStream': 1},
        ]:
            _, summary = parse(envelope, 'screen.review-plan', 1)
            self.assertFalse(summary['partial'])
            self.assertEqual(summary['facts'], [{'key': 'mappings/0/label', 'label': '구성 요소', 'text': '고객명', 'clipped': False}])
        for bad in [{'sfdcAnalysisStream': 2, 'messages': [], 'result': {'mappings': [{'label': '거절'}]}},
                    {'sfdcAnalysisStream': 1, 'messages': [], 'result': {'mappings': [{'label': '거절'}]}, 'extra': True}]:
            _, summary = parse(bad, 'screen.review-plan', 1)
            self.assertTrue(summary['partial'])
            self.assertEqual(summary['facts'], [])

    def test_known_paths_warning_priority_and_unicode_clipping_are_bounded(self):
        body = {'spec': [{'items': [{'requirement': '분석한 요구사항'} for _ in range(20)],
                          'gaps': [{'reason': '중요한 확인 사항 ' + '😀'.__mul__(400)}]}],
                'scenarios': [{'title': '조회 성공'}], 'dialogs': [{'message': '본문에 표시하지 않을 모달 문자열'}]}
        _, summary = parse(body, 'story.analysis', 1)
        self.assertEqual(len(summary['facts']), 8)
        self.assertEqual(summary['omitted'], 14)
        self.assertEqual(summary['facts'][0]['label'], '확인 필요 사항')
        self.assertEqual(len(summary['facts'][0]['text']), 360)
        self.assertTrue(summary['facts'][0]['clipped'])
        self.assertNotIn('모달 문자열', str(summary))

    def test_facts_receive_separate_credential_and_minimum_personal_data_sanitization(self):
        reason = r'앞 api\u005fkey="SyntheticOpaqueValue"; fixture@example.invalid; 010-1234-5678; 900101-1234567; 끝'
        _, summary = parse({'unresolved': [{'reason': reason}]}, size=1)
        self.assertEqual(len(summary['facts']), 1)
        visible = summary['facts'][0]['text']
        for secret in ['SyntheticOpaqueValue', 'fixture@example.invalid', '010-1234-5678', '900101-1234567']:
            self.assertNotIn(secret, visible)
        self.assertIn(REDACTED, visible)
        self.assertTrue(visible.startswith('앞 '))
        self.assertTrue(visible.endswith(' 끝'))

    def test_json_surrogate_pairs_and_crlf_are_safely_preserved_in_facts(self):
        text = 'a' * 63 + '\r\n조회 😀'
        _, summary = parse(json.dumps({'title': text}, ensure_ascii=True), 'screen.generate', 1)
        self.assertEqual(summary['facts'][0]['text'], text.replace('\r\n', '\n'))
        self.assertFalse(any(0xD800 <= ord(char) <= 0xDFFF for char in summary['facts'][0]['text']))

    def test_malformed_or_ambiguous_json_fails_closed_and_partial_input_is_explicit(self):
        for body in ['{"title":"첫 값","title":"중복"}', '{"title":"첫 값",}', '{"title":"첫 값","unknown":"\\q"}',
                     '{"title":"첫 값"} trailing', '```js\n{"title":"첫 값"}\n```']:
            _, summary = parse(body, 'screen.generate', 1)
            self.assertEqual(summary['facts'], [])
            self.assertTrue(summary['partial'])
        parser, summary = parse('```json\n{"title":"실제 값"}\n```', 'screen.generate', 1)
        self.assertEqual(summary['facts'][0]['text'], '실제 값')
        self.assertFalse(summary['partial'])
        self.assertEqual(parser.finish(), summary)

    def test_parser_bounds_stop_explicitly_without_retaining_unbounded_source_or_fabricating_completion(self):
        for constant, limit, body in [
            ('MAX_INPUT', 512, '{"title":"실제 값","html":"' + 'x' * 1000),
            ('MAX_DEPTH', 3, '{"title":"실제 값","data":' + '[' * 4),
            ('MAX_TOKENS', 12, '{"title":"실제 값","data":[' + ','.join(['0'] * 30) + ']}'),
        ]:
            with patch('sfdc_agent.public_response_summary.' + constant, limit):
                parser, summary = parse(body, 'screen.generate', 1)
            self.assertTrue(summary['partial'])
            self.assertEqual(summary['facts'][0]['text'], '실제 값')
            self.assertLess(len(repr(parser.__dict__)), 6000)
        _, summary = parse({'files': {f'nextBssPart{i}.html': '<template />' for i in range(10)}})
        self.assertEqual(len(summary['files']), 6)
        self.assertTrue(summary['partial'])


class SummaryObserverTests(unittest.TestCase):
    def test_public_only_summary_is_coalesced_with_preview_and_eof_flushes_the_last_actual_state(self):
        time = [10.0]; summaries = []; previews = []; counts = []
        underlying = Observation()
        observer = PublicOutputObserver(underlying, counts.append, operation='screen.generate', on_summary=summaries.append,
            on_response=lambda *value: previews.append(value), clock=lambda: time[0])
        parts = ['{"title":"조회",', '"html":"<template>', '내용', '</template>"}']
        wire = stream(update('agent_thought_chunk', content={'type': 'text', 'text': '{"title":"PRIVATE"}'}),
                      update('tool_call_update', content={'type': 'text', 'text': '{"title":"TOOL"}'}))
        observer.feed(wire)
        for part in parts:
            chunk = stream(public(part)); wire += chunk; observer.feed(chunk); time[0] += .001
        self.assertEqual(len(summaries), 1)
        observer.finish()
        self.assertEqual(summaries[-1]['facts'][0]['text'], '조회')
        self.assertTrue(summaries[-1]['files'][0]['complete'])
        self.assertNotIn('PRIVATE', str(summaries))
        self.assertEqual(bytes(underlying.data), wire)
        self.assertEqual(counts[-1], len(''.join(parts)))
        self.assertEqual(previews[-1][0], ''.join(parts))
        before = len(summaries); observer.finish(); self.assertEqual(len(summaries), before)

    def test_summary_callback_failure_isolated_from_public_text_counts_and_canonical_bytes(self):
        calls = []; previews = []; counts = []; underlying = Observation()
        def fail(_summary): calls.append(1); raise RuntimeError('optional summary unavailable')
        observer = PublicOutputObserver(underlying, counts.append, operation='screen.generate', on_summary=fail,
            on_response=lambda *value: previews.append(value))
        body = '{"title":"조회","html":"<template />"}'
        wire = stream(public(body), completed(finalText=body))
        observer.feed(wire); observer.finish()
        self.assertEqual(calls, [1])
        self.assertEqual(counts, [len(body)])
        self.assertEqual(previews[-1][0], body)
        self.assertEqual(bytes(underlying.data), wire)
        self.assertFalse(observer.disabled)


class ActualSummaryCallbackTests(unittest.IsolatedAsyncioTestCase):
    fake_cli = fixtures.HeadlessProcessTests.fake_cli

    async def test_same_cli_preserves_prompt_and_answer_and_publishes_durable_summary_after_50k_source(self):
        body = json.dumps({'files': {'nextBssStory.html': '<template>' + 'source-code-' * 5000 + '</template>'},
                           'unresolved': [{'reason': '조회 버튼 동작을 확인해 주세요.'}]}, ensure_ascii=False)
        first, remainder = body[:15000], body[15000:]
        one, two, end = [stream(event).decode() for event in [public(first), public(remainder), completed(finalText=body)]]
        self.fake_cli(f'''\
            import sys,time
            if sys.argv[1] == 'whoami': print('Authenticated with API key')
            else:
                assert sys.stdin.read() == 'unchanged pinned task'
                sys.stdout.write({one!r});sys.stdout.flush();time.sleep(0.2)
                sys.stdout.write({two!r});sys.stdout.write({end!r});sys.stdout.flush()
            ''')
        context = ExecutionContext('fixture', 1, None, 'story', 'headless', None, False, monotonic() + 10)
        session = HeadlessKiroSession(TEST_KEY); session.managed_execution_context = context
        try:
            result = await session.call('prompt', {'text': 'unchanged pinned task', 'png': None, 'progressOperation': 'story.generate'}, timeout=5)
            self.assertEqual(result['text'], body)
            snapshot = context.observations.state_snapshot()
            summary = snapshot['summary']
            self.assertEqual(summary['operation'], 'story.generate')
            self.assertEqual(summary['facts'][0]['text'], '조회 버튼 동작을 확인해 주세요.')
            self.assertTrue(summary['files'][0]['complete'])
            self.assertNotIn('source-code-', str(summary))
            self.assertTrue(context.snapshot()['telemetry']['model']['responseTruncated'])
            self.assertEqual(json.loads(json.dumps(summary)), summary)
        finally:
            await session.close()
