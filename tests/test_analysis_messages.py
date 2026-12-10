import json
from time import monotonic
import unittest

from sfdc_agent.analysis_messages import AnalysisMessageObserver, public_text, unwrap_result, wrap_prompt
from sfdc_agent.managed_execution_progress import ExecutionContext
from tests.test_kiro_headless import completed, stream, update


class Observation:
    def __init__(self):
        self.data = bytearray()

    def feed(self, data):
        self.data.extend(data)

    def receipt(self):
        return {'bytes': len(self.data)}


def envelope(messages, result=None):
    return json.dumps({'sfdcAnalysisStream': 1, 'messages': messages, 'result': result or {'title': '다운로드 화면'}}, ensure_ascii=False)


class AnalysisMessageTests(unittest.TestCase):
    def test_incremental_utf8_and_escaped_strings_arrive_before_result_once(self):
        notes = ['파일 형식 선택 항목을 확인했습니다.', '"다운로드" 버튼과 줄바꿈 옵션이 있습니다.']
        text = envelope(notes)
        prefix, result = text.split(', "result":', 1)
        raw = stream(*(update('agent_message_chunk', content={'type': 'text', 'text': char}) for char in prefix))
        metrics, observed = Observation(), []
        observer = AnalysisMessageObserver(metrics, observed.append)
        for byte in raw:
            observer.feed(bytes([byte]))
        self.assertEqual(observed, notes)
        observer.feed(stream(update('agent_message_chunk', content={'type': 'text', 'text': ', "result":' + result}), completed(finalText=text)))
        self.assertEqual(observed, notes)
        self.assertEqual(observer.receipt(), metrics.receipt())
        self.assertEqual(json.loads(unwrap_result(text)), {'title': '다운로드 화면'})

    def test_thoughts_tools_and_arbitrary_stdout_never_become_public_messages(self):
        secret = envelope(['비공개 내용'])
        metrics, observed = Observation(), []
        observer = AnalysisMessageObserver(metrics, observed.append)
        observer.feed(b'not-json\n' + stream(
            update('agent_thought_chunk', content={'type': 'text', 'text': secret}),
            update('tool_call_update', content={'type': 'text', 'text': secret}),
            update('agent_message_chunk', content={'type': 'image', 'text': secret}),
            completed(finalText=envelope(['화면에 라디오 버튼이 있습니다.'])),
        ))
        self.assertEqual(observed, ['화면에 라디오 버튼이 있습니다.'])

    def test_invalid_notes_are_not_displayed_and_do_not_reject_the_business_result(self):
        for note in ['Bearer synthetic-secret', 'api_key=fixture', 'ksk_synthetic_fixture', 'a' * 361, '줄\n바꿈', {}, '']:
            with self.subTest(note=type(note).__name__):
                observed = []
                observer = AnalysisMessageObserver(Observation(), observed.append)
                text = envelope([note])
                observer.feed(stream(completed(finalText=text)))
                self.assertEqual(observed, [])
                self.assertEqual(json.loads(unwrap_result(text)), {'title': '다운로드 화면'})

    def test_callback_failure_and_large_prefix_are_optional_display_failures(self):
        def fail(_):
            raise RuntimeError('display unavailable')
        observer = AnalysisMessageObserver(Observation(), fail)
        text = envelope(['파일명 입력이 있습니다.'])
        observer.feed(stream(completed(finalText=text)))
        self.assertTrue(observer.done)
        self.assertIn('title', json.loads(unwrap_result(text)))
        observed = []
        observer = AnalysisMessageObserver(Observation(), observed.append)
        observer.feed(stream(update('agent_message_chunk', content={'type': 'text', 'text': 'x' * 65537})))
        self.assertTrue(observer.done)
        self.assertEqual(observed, [])

    def test_result_keeps_legacy_json_and_strictly_rejects_invalid_envelopes(self):
        original = '{"rows": [], "verified": false}'
        self.assertEqual(unwrap_result(original), original)
        legacy_fence = '```json\n' + original + '\n```'
        self.assertEqual(unwrap_result(legacy_fence), legacy_fence)
        self.assertTrue(wrap_prompt(original).endswith(original))
        for value in [
            {'sfdcAnalysisStream': True, 'messages': [], 'result': {}},
            {'sfdcAnalysisStream': 2, 'messages': [], 'result': {}},
            {'sfdcAnalysisStream': 1, 'messages': [], 'result': []},
            {'sfdcAnalysisStream': 1, 'messages': [], 'result': {}, 'mutate': True},
        ]:
            with self.assertRaises(ValueError):
                unwrap_result(json.dumps(value))
        with self.assertRaises(ValueError):
            unwrap_result('{"sfdcAnalysisStream":1,"messages":[],"result":{},"result":{}}')
        self.assertTrue(public_text('실제 AI의 관찰 내용입니다.'))

    def test_message_count_is_bounded(self):
        observed = []
        observer = AnalysisMessageObserver(Observation(), observed.append)
        observer.feed(stream(completed(finalText=envelope(['항목을 확인했습니다.'] * 100))))
        self.assertEqual(len(observed), 12)

    def test_notes_share_preview_credential_and_personal_data_inspection_without_rewriting_the_result(self):
        unsafe = [r'api\u005fkey="SyntheticOpaqueValue"', 'Basic SyntheticOpaqueValue',
                  'gho_SyntheticOpaqueValue', '-----BEGIN PRIVATE KEY----- SyntheticOpaqueValue',
                  'fixture.name@example.invalid', '010-1234-5678', '+82 10 1234 5678',
                  '900101-1234567', r'Bearer\nSyntheticOpaqueValue']
        for note in unsafe:
            with self.subTest(note=note[:24]):
                self.assertFalse(public_text(note))
                result = {'source': 'unchanged literal ' + note}
                text = envelope([note], result)
                canonical = text.encode()
                underlying, observed = Observation(), []
                observer = AnalysisMessageObserver(underlying, observed.append)
                raw = stream(*(update('agent_message_chunk', content={'type': 'text', 'text': char}) for char in text),
                             completed(finalText=text))
                for at in range(0, len(raw), 7): observer.feed(raw[at:at + 7])
                self.assertEqual(observed, [])
                self.assertEqual(bytes(underlying.data), raw)
                self.assertEqual(text.encode(), canonical)
                self.assertEqual(json.loads(unwrap_result(text)), result)

    def test_safe_notes_keep_literal_escapes_order_and_existing_count_contract(self):
        notes = [r'구분 기호 "\\n"과 Unicode "\\u0041"을 확인했습니다.', '조회 버튼이 있습니다.'] * 6
        self.assertTrue(all(public_text(note) for note in notes))
        underlying, observed = Observation(), []
        observer = AnalysisMessageObserver(underlying, observed.append)
        raw = stream(completed(finalText=envelope(notes)))
        observer.feed(raw)
        self.assertEqual(observed, notes)
        self.assertEqual(observer.count, 12)
        self.assertEqual(bytes(underlying.data), raw)

    def test_direct_context_note_callback_cannot_bypass_shared_inspection(self):
        context = ExecutionContext('fixture', 1, None, 'screen', 'headless', None, False, monotonic() + 10)
        context.ai_message('fixture@example.invalid', 'screen.review-plan')
        context.ai_message(r'api\u005fkey="SyntheticOpaqueValue"', 'screen.review-plan')
        context.ai_message('화면에 조회 버튼이 있습니다.', 'screen.review-plan')
        notes = [event['text'] for event in context.events if event['type'] == 'ai-message']
        self.assertEqual(notes, ['화면에 조회 버튼이 있습니다.'])
