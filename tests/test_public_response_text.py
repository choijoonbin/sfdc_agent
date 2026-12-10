import asyncio
import json
from time import monotonic
import unittest

from sfdc_agent.execution_observations import ExecutionObservations
from sfdc_agent.kiro_headless import HeadlessKiroSession
from sfdc_agent.managed_execution_progress import ExecutionContext
from sfdc_agent.public_output_observer import PublicOutputObserver
from sfdc_agent.public_response_text import MAX_RESPONSE_TEXT, MAX_INSPECTION_BUFFER, PublicResponseText, REDACTED
from tests.test_analysis_messages import Observation
from tests import test_kiro_headless as headless_fixtures
from tests.test_kiro_headless import TEST_KEY, completed, stream, update


def message(text):
    return update('agent_message_chunk', content={'type': 'text', 'text': text})


class ResponseRedactionTests(unittest.TestCase):
    def test_credentials_split_at_every_character_never_publish_their_values(self):
        secret = 'VeryPrivateCredential123456789'
        credentials = [f'Bearer {secret}', f'Bearer\n{secret}', f'Basic {secret}', f'ksk_{secret}', f'sk-proj-{secret}',
                       f'github_pat_{secret}', f'api_key={secret}', f'"access_token":"{secret}"',
                       f'refreshToken={secret}', f'client_secret = "{secret}"', f'password = \'{secret}\'',
                       f'authorization: "Bearer {secret}"', f'my_api_key={secret}',
                       f'인증Bearer {secret}', f'prefixksk_{secret}']
        for credential in credentials:
            with self.subTest(prefix=credential[:16]):
                response = PublicResponseText()
                for char in '시작 ' + credential + ' 끝':
                    text, _ = response.feed(char)
                    self.assertNotIn(secret[:5], text)
                    self.assertLessEqual(len(response.pending), 96)
                text, truncated = response.finish()
                self.assertIn(REDACTED, text)
                self.assertIn('시작 ', text)
                self.assertTrue(text.endswith(' 끝'))
                self.assertNotIn(secret, text)
                self.assertFalse(truncated)

    def test_redaction_precedes_tail_clipping_for_a_credential_longer_than_the_preview(self):
        response = PublicResponseText()
        response.feed('A' * (MAX_RESPONSE_TEXT + 3000) + ' api_')
        response.feed('key = "')
        secret = 'SensitiveValue' * (MAX_RESPONSE_TEXT // 14 + 1000)
        for index in range(0, len(secret), 101):
            text, _ = response.feed(secret[index:index + 101])
            self.assertNotIn('Sensitive', text)
            self.assertLessEqual(len(text), MAX_RESPONSE_TEXT)
            self.assertLessEqual(len(response.pending), 96)
        response.feed('" 작업 완료')
        text, truncated = response.finish()
        self.assertNotIn('Sensitive', text)
        self.assertIn(REDACTED, text)
        self.assertTrue(text.endswith(' 작업 완료'))
        self.assertTrue(truncated)
        self.assertEqual(len(text), MAX_RESPONSE_TEXT)

    def test_quoted_values_and_private_key_blocks_remain_hidden_across_chunks(self):
        response = PublicResponseText()
        text = '앞 password="private \\" phrase" 뒤'
        for char in text:
            response.feed(char)
        visible, _ = response.finish()
        self.assertNotIn('private', visible)
        self.assertNotIn('phrase', visible)
        self.assertIn(REDACTED, visible)
        pem = PublicResponseText()
        body = '앞 -----BEGIN PRIVATE KEY-----\n' + 'SECRETBODY' * 3000 + '\n-----END PRIVATE KEY----- 뒤'
        for index in range(0, len(body), 19):
            visible, _ = pem.feed(body[index:index + 19])
            self.assertNotIn('SECRET', visible)
        self.assertEqual(pem.finish(), ('앞 ' + REDACTED + ' 뒤', False))

    def test_unbounded_assignment_whitespace_does_not_allow_a_secret_to_escape(self):
        response = PublicResponseText()
        response.feed('api_key' + ' ' * 20000)
        response.feed('= "hidden value" 끝')
        text, _ = response.finish()
        self.assertNotIn('hidden', text)
        self.assertLessEqual(len(response.pending), 96)
        self.assertTrue(text.endswith(' 끝'))

    def test_unquoted_authorization_keeps_scheme_and_secret_hidden_together(self):
        for separator in [' ', '\n', '\r\n']:
            response = PublicResponseText()
            for char in '앞 Authorization: Bearer' + separator + 'VeryPrivateCredential\n다음':
                visible, _ = response.feed(char)
                self.assertNotIn('VeryPrivate', visible)
            self.assertEqual(response.finish(), ('앞 ' + REDACTED + '\n다음', False))

    def test_nested_generated_json_escaped_values_do_not_expose_a_secret_suffix(self):
        for body in [r'"access_token": \"VeryPrivateCredential\"',
                     r'password=\"VeryPrivateCredential, with spaces; and suffix\"']:
            with self.subTest(body=body[:16]):
                response = PublicResponseText()
                for char in body + '\n다음 줄':
                    visible, _ = response.feed(char)
                    self.assertNotIn('VeryPrivate', visible)
                    self.assertNotIn('with spaces', visible)
                visible, _ = response.finish()
                self.assertIn(REDACTED, visible)
                self.assertTrue(visible.endswith('\n다음 줄'))

    def test_unicode_code_point_limit_uses_the_latest_tail_and_preserves_normal_text(self):
        body = '시작 ' + '😀한글' * (MAX_RESPONSE_TEXT // 3 + 1000)
        response = PublicResponseText()
        for index in range(0, len(body), 37):
            text, truncated = response.feed(body[index:index + 37])
            self.assertLessEqual(len(text), MAX_RESPONSE_TEXT)
        self.assertEqual(response.finish(), (body[-MAX_RESPONSE_TEXT:], True))
        short = PublicResponseText()
        short.feed('첫 문장\r')
        short.feed('\n다음\t문장\x00\x1b\x7f\x85\ud800')
        self.assertEqual(short.finish(), ('첫 문장\n다음\t문장', False))

    def test_unicode_escaped_credential_keys_separators_and_nested_json_are_inspected_without_value_leaks(self):
        secret = 'SyntheticOpaqueCredentialValue'
        encoded = ''.join('\\u%04x' % ord(char) for char in 'authorization')
        bodies = [r'{"api\u005fkey":"' + secret + '"}',
                  r'{"access\u005ftoken"\u003a"' + secret + '"}',
                  '{"' + encoded + '":"' + secret + '"}']
        for outer in range(4):
            body = bodies[0]
            for _ in range(outer): body = json.dumps(body)
            bodies.append(body)
        for body in bodies:
            with self.subTest(body=body[:40]):
                response = PublicResponseText()
                for char in '앞 ' + body + '\n다음 줄':
                    visible, _ = response.feed(char)
                    self.assertNotIn(secret[:8], visible)
                    self.assertLessEqual(len(response.pending), MAX_INSPECTION_BUFFER)
                visible, _ = response.finish()
                self.assertIn(REDACTED, visible)
                self.assertNotIn(secret, visible)
                self.assertTrue(visible.endswith('\n다음 줄'))

    def test_minimum_personal_data_patterns_are_masked_across_chunks_and_line_breaks(self):
        cases = ['fixture.name+review@example.invalid', 'a' * 60 + '@' + 'b' * 80 + '.example.invalid',
                 '010-1234-5678', '+82 10 1234 5678', '011-123-4567', '010-\r\n1234-5678',
                 '900101-1234567', '900101\n1234567']
        for value in cases:
            with self.subTest(value=value[:20]):
                response = PublicResponseText()
                for char in '앞 ' + value + ' 뒤':
                    visible, _ = response.feed(char)
                    self.assertNotIn(value.replace('\r\n', '\n'), visible)
                    self.assertLessEqual(len(response.pending), MAX_INSPECTION_BUFFER)
                visible, _ = response.finish()
                self.assertEqual(visible, '앞 ' + REDACTED + ' 뒤')

    def test_normal_code_escapes_are_not_rewritten_and_split_surrogates_become_valid_unicode(self):
        body = r'const newline = "\\n"; const unicode = "\\u0041"; const quote = "\\\"";'
        response = PublicResponseText()
        for char in body: response.feed(char)
        self.assertEqual(response.finish(), (body, False))
        response = PublicResponseText()
        response.feed('앞\ud83d'); response.feed('\ude80\r'); response.feed('\n뒤\ud800')
        self.assertEqual(response.finish(), ('앞🚀\n뒤', False))

    def test_beyond_supported_escape_depth_fails_closed_before_a_later_plain_key(self):
        body = r'{"api\u005fkey":"DeepSyntheticCredential"}'
        for _ in range(6): body = json.dumps(body)
        response = PublicResponseText()
        for char in body + ' password="OtherSyntheticCredential"\n다음': response.feed(char)
        visible, _ = response.finish()
        self.assertNotIn('DeepSyntheticCredential', visible)
        self.assertNotIn('OtherSyntheticCredential', visible)
        self.assertIn(REDACTED, visible)
        self.assertTrue(visible.endswith('\n다음'))

    def test_head_retention_for_facts_has_the_same_sanitization_without_mutating_input(self):
        body = '내용 ' + 'a' * 500 + ' api_key="NeverVisibleCredential"'
        original = body
        response = PublicResponseText(limit=360, retain='head')
        for at in range(0, len(body), 31): response.feed(body[at:at + 31])
        visible, clipped = response.finish()
        self.assertEqual(visible, body[:360])
        self.assertTrue(clipped)
        self.assertEqual(body, original)
        for invalid in [0, MAX_RESPONSE_TEXT + 1, True]:
            with self.assertRaises(ValueError): PublicResponseText(limit=invalid)


class ResponseObserverTests(unittest.TestCase):
    def observer(self, on_response=None):
        self.counts, self.previews = [], []
        observer = PublicOutputObserver(Observation(), self.counts.append,
            on_response=on_response or (lambda text, truncated: self.previews.append((text, truncated))), clock=lambda: 10)
        return observer

    def test_only_actual_public_chunks_reach_preview_and_terminal_replay_is_not_duplicated(self):
        observer = self.observer()
        body = '공개 결과 ' + '내용 ' * 40
        observer.feed(stream(update('agent_thought_chunk', content={'type': 'text', 'text': 'PRIVATE THOUGHT'}),
                             update('tool_call_update', content={'type': 'text', 'text': 'PRIVATE TOOL'}), message(body)))
        self.assertTrue(self.previews)
        self.assertNotIn('PRIVATE', self.previews[-1][0])
        self.assertTrue(body.startswith(self.previews[-1][0]))
        observer.feed(stream(completed(finalText=body)))
        observer.finish()
        self.assertEqual(self.previews[-1], (body, False))
        self.assertEqual(self.counts, [len(body)])

    def test_terminal_suffix_is_added_only_after_hash_verified_prefix_and_split_secret_is_redacted(self):
        observer = self.observer()
        prefix = '실제 출력 api_'
        full = prefix + 'key=VeryPrivateCredential 끝'
        observer.feed(stream(message(prefix), completed(finalText=full)))
        observer.finish()
        self.assertEqual(self.counts, [len(prefix), len(full)])
        self.assertEqual(self.previews[-1], ('실제 출력 ' + REDACTED + ' 끝', False))
        other = self.observer()
        other.feed(stream(message('original'), completed(finalText='unrelated terminal answer')))
        other.finish()
        self.assertEqual(self.counts, [len('original')])
        self.assertEqual(self.previews[-1], ('original', False))

    def test_final_only_without_newline_and_legacy_count_callback_are_compatible(self):
        observer = self.observer()
        raw = stream(completed(finalText='원문\n다음 줄')).rstrip(b'\n')
        observer.feed(raw)
        self.assertEqual(self.previews, [])
        observer.finish()
        self.assertEqual(self.previews[-1], ('원문\n다음 줄', False))
        counts = []
        old = PublicOutputObserver(Observation(), counts.append)
        old.feed(stream(message('legacy public output')))
        old.finish()
        self.assertEqual(counts, [len('legacy public output')])
        self.assertIsNone(old.response)

    def test_preview_callback_failure_does_not_disable_counts_or_repeat_work(self):
        calls = []
        def fail(_text, _truncated):
            calls.append(1)
            raise RuntimeError('display unavailable')
        observer = self.observer(fail)
        observer.feed(stream(message('a' * 200), message('b' * 200)))
        observer.finish()
        self.assertEqual(self.counts, [200, 400])
        self.assertEqual(calls, [1])
        self.assertFalse(observer.disabled)


class ResponseOwnershipTests(unittest.TestCase):
    def test_supported_waiting_and_repair_turns_keep_an_empty_preview_while_legacy_counts_stay_compatible(self):
        observations = ExecutionObservations(lambda: True, lambda _event: None, clock=lambda: 1000)
        first = observations.start_model('screen.generate', public_response=True)
        waiting = observations.snapshot()['model']
        self.assertEqual(len(waiting), 9)
        self.assertEqual((waiting['responseText'], waiting['responseTruncated']), ('', False))
        self.assertEqual(waiting['characters'], 0)
        self.assertIsNone(waiting['firstOutputAt'])
        self.assertIsNone(waiting['lastOutputAt'])
        observations.model_output(first, 10)
        observations.model_response(first, '이전 응답', False)
        observations.finish_model(first)
        second = observations.start_model('screen.repair', public_response=True)
        repair = observations.snapshot()['model']
        self.assertNotEqual(first, second)
        self.assertEqual((repair['responseText'], repair['responseTruncated']), ('', False))
        self.assertEqual(repair['characters'], 0)
        self.assertIsNone(repair['firstOutputAt'])
        observations.start_model('story.generate')
        legacy = observations.snapshot()['model']
        self.assertEqual(len(legacy), 7)
        self.assertNotIn('responseText', legacy)
        self.assertNotIn('responseTruncated', legacy)

    def test_preview_only_publication_advances_timestamp_and_late_or_failed_callbacks_are_ignored(self):
        observations = ExecutionObservations(lambda: True, lambda _event: None, clock=lambda: 1000)
        first = observations.start_model('screen.generate')
        observations.model_output(first, 20)
        observations.model_response(first, '첫 공개 응답', False)
        timestamp = observations.snapshot()['model']['lastOutputAt']
        observations.model_response(first, '첫 공개 응답의 끝', False)
        self.assertEqual(observations.snapshot()['model']['characters'], 20)
        self.assertGreater(observations.snapshot()['model']['lastOutputAt'], timestamp)
        observations.finish_model(first)
        observations.model_response(first, 'late', False)
        self.assertEqual(observations.snapshot()['model']['responseText'], '첫 공개 응답의 끝')
        second = observations.start_model('screen.repair')
        observations.model_response(first, 'previous-turn', False)
        self.assertNotIn('responseText', observations.snapshot()['model'])
        observations.model_output(second, 5)
        observations.finish_model(second, failed=True)
        observations.model_response(second, 'failed-late', False)
        self.assertNotIn('responseText', observations.snapshot()['model'])

    def test_preview_is_bounded_and_rejects_controls_without_changing_the_counter(self):
        observations = ExecutionObservations(lambda: True, lambda _event: None)
        instance = observations.start_model('screen.generate')
        observations.model_output(instance, 30)
        for text, truncated in [('x' * (MAX_RESPONSE_TEXT + 1), True), ('unsafe\x00control', False), ('text', 1)]:
            observations.model_response(instance, text, truncated)
            self.assertNotIn('responseText', observations.snapshot()['model'])
        observations.model_response(instance, '두 줄\n\t본문', False)
        self.assertEqual(observations.snapshot()['model']['characters'], 30)
        self.assertEqual(observations.snapshot()['model']['responseText'], '두 줄\n\t본문')


class ActualPublicResponseTests(unittest.IsolatedAsyncioTestCase):
    fake_cli = headless_fixtures.HeadlessProcessTests.fake_cli

    async def test_preview_arrives_before_same_cli_call_finishes_and_keeps_prompt_and_result_unchanged(self):
        text = '공개 생성 결과 ' + '실제 내용 ' * 40
        first = stream(message(text)).decode()
        last = stream(completed(finalText=text)).decode()
        self.fake_cli(f'''\
            import sys,time
            if sys.argv[1] == 'whoami':
                print('Authenticated with API key')
            else:
                assert sys.stdin.read() == 'unchanged pinned prompt'
                sys.stdout.write({first!r});sys.stdout.flush()
                time.sleep(0.4)
                sys.stdout.write({last!r});sys.stdout.flush()
            ''')
        context = ExecutionContext('fixture', 1, None, 'screen', 'headless', None, False, monotonic() + 10)
        session = HeadlessKiroSession(TEST_KEY)
        session.managed_execution_context = context
        task = asyncio.create_task(session.call('prompt', {'text': 'unchanged pinned prompt', 'png': None,
            'progressOperation': 'screen.generate'}, timeout=5))
        try:
            async with asyncio.timeout(4):
                while not (model := context.snapshot()['telemetry']['model']) or not model.get('responseText'):
                    await asyncio.sleep(0.01)
            self.assertFalse(task.done())
            self.assertTrue(text.startswith(model['responseText']))
            result = await task
            self.assertEqual(result['text'], text)
            self.assertEqual(context.snapshot()['telemetry']['model']['responseText'], text)
            self.assertFalse(context.snapshot()['telemetry']['model']['responseTruncated'])
        finally:
            await session.close()
