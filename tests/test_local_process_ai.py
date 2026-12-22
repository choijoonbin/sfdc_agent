"""Isolated loopback and CLI simulations. No model calls or existing credentials."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from sfdc_agent import local_process_ai as ai
from sfdc_agent.strict_json import encode_json


def object_schema(**properties):
    return dict(type='object', properties=properties, additionalProperties=False, required=list(properties))


integer = dict(type='integer')
indices = dict(type='array', items=integer)
SCHEMA = object_schema(rules=dict(type='array', items=object_schema(
    page=integer, field=integer, submit=integer, table=integer, columns=indices,
    match=dict(type='string', enum=['contains', 'exact']), apply=integer, selectFirst=dict(type='boolean'),
    empty=dict(type='string'), refs=indices)))
PROMPT = ai.POLICY + '가상 입력. 문서에 표가 없습니다.'
PAYLOAD = encode_json({'input': PROMPT, 'schema': SCHEMA})
CLI = r'''
import sys, os, json, time
from pathlib import Path
root = Path(os.environ['CODEX_HOME'])
assert 'SFDC_PROCESS_AI_TOKEN' not in os.environ and 'SECRET' not in os.environ and 'OPENAI_API_KEY' not in os.environ
assert Path(os.environ['HOME']) == Path.cwd() and root != Path.cwd()
if sys.argv[1:] == ['--version']:
    print('codex-cli 1.0')
    raise SystemExit
args = sys.argv[1:]
assert args == json.loads((root / 'expected').read_text())
# Check confinement independently of the worker's argument constants.
assert {'--ephemeral', '--ignore-user-config'} <= set(args)
pairs = list(zip(args, args[1:]))
assert [value for flag, value in pairs if flag == '--sandbox'] == ['read-only']
disabled = {value for flag, value in pairs if flag == '--disable'}
assert {'shell_tool', 'unified_exec', 'apps', 'plugins', 'hooks', 'multi_agent'} <= disabled
assert ('-c', 'web_search="disabled"') in pairs
assert json.loads(Path('schema.json').read_text())['type'] == 'object'
assert sys.stdin.buffer.read().decode().endswith('문서에 표가 없습니다.')
with (root / 'launched').open('a') as log:
    print(os.getpid(), Path.cwd(), file=log)
mode = (root / 'mode').read_text()
if mode == 'delay':
    time.sleep(60)
if mode == 'retry':
    (root / 'mode').write_text('ok')
    raise SystemExit(1)
if mode == 'error':
    print('PRIVATE INPUT', file=sys.stderr)
    raise SystemExit(1)
response = '{"rules":[]}'
if mode == 'wrong':
    response = '{"rules":[{}]}'
Path('response.json').write_text('{"rules":[null]}' if mode == 'conflict' else response)
if mode == 'oversized':
    Path('response.json').write_bytes(b'x' * (4 * 1024 * 1024 + 1))
events = [
    {'type':'thread.started','thread_id':'10101010-1111-4444-8888-000000000000'}, {'type':'turn.started'},
    {'type':'item.completed','item':{'type':'command_execution' if mode == 'tool' else 'agent_message','text':response}},
    {'type':'turn.completed','usage':{'output_tokens':12, 'input_tokens':34}},
]
for event in events:
    print(json.dumps(event))
'''


class InterpreterTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.directory / 'auth'
        self.home.mkdir(mode=0o700)
        (self.home / 'expected').write_bytes(encode_json(ai.HOST_FLAGS + ai.FLAGS))
        self.mode = self.home / 'mode'
        self.mode.write_text('ok')
        self.cli = self.directory / 'cli'
        self.cli.write_text('#!' + sys.executable + '\n' + CLI)
        self.cli.chmod(0o700)
        self.enterContext(patch.dict(os.environ, {
            'SFDC_PROCESS_AI_HOME': str(self.home), 'SFDC_PROCESS_AI_CLI': str(self.cli),
            'SFDC_PROCESS_AI_TOKEN': 'unrelated', 'SECRET': 'private', 'OPENAI_API_KEY': 'private',
        }, clear=True))

    async def open(self, env, body=PAYLOAD, *, host=None, path=None, token=None, length=None, content=None):
        url = urlsplit(env['SFDC_PROCESS_AI_URL'])
        reader, writer = await asyncio.open_connection(url.hostname, url.port)
        writer.write((
            f'POST {path or url.path} HTTP/1.1\r\nHost: {host or url.netloc}\r\n'
            f'Authorization: Bearer {token or env["SFDC_PROCESS_AI_TOKEN"]}\r\n'
            f'Content-Type: {content or "application/json"}\r\nContent-Length: {length or len(body)}\r\n\r\n'
        ).encode() + body)
        await writer.drain()
        return reader, writer

    async def post(self, env, **kwargs):
        reader, writer = await self.open(env, **kwargs)
        try:
            data = await asyncio.wait_for(reader.read(), timeout=6)
            headers, body = data.split(b'\r\n\r\n')
            self.assertIn(b'Cache-Control: no-store', headers)
            return int(headers.split()[1]), json.loads(body)
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_valid_bound_receipt_and_immediate_revocation(self):
        deadline = time.time() + 30
        async with ai.interpreter(False, deadline) as absent:
            self.assertEqual(absent, {})
        async with ai.interpreter(True, deadline) as env:
            self.assertEqual(set(env), {'SFDC_PROCESS_AI_URL', 'SFDC_PROCESS_AI_TOKEN', 'SFDC_PROCESS_AI_DEADLINE_MS'})
            self.assertEqual(env['SFDC_PROCESS_AI_DEADLINE_MS'], str(int(deadline * 1000)))
            self.assertGreaterEqual(len(env['SFDC_PROCESS_AI_TOKEN']), 32)
            status, response = await self.post(env)
            self.assertEqual(status, 200, response)
            def hash_bytes(data):
                return hashlib.sha256(data).hexdigest()
            self.assertEqual(response, dict(
                session='10101010-1111-4444-8888-000000000000', tools=0, version='codex-cli 1.0',
                usage=dict(input_tokens=34, output_tokens=12),
                request=hash_bytes(encode_json([PROMPT, SCHEMA, 'codex-cli 1.0', ai.FLAGS])),
                promptHash=hash_bytes(PROMPT.encode()), schemaHash=hash_bytes(encode_json(SCHEMA)),
                outputHash=hash_bytes(b'{"rules":[]}'), result={'rules': []},
            ))
            self.assertFalse(Path((self.home / 'launched').read_text().strip().split(' ', 1)[1]).exists())
        with self.assertRaises(OSError):
            await self.open(env)
        async with ai.interpreter(True, deadline) as other:
            self.assertEqual((await self.post(other, token=env['SFDC_PROCESS_AI_TOKEN']))[0], 403)

    async def test_denied_requests_never_start_the_cli(self):
        async with ai.interpreter(True, time.time()+30) as env:
            for change, expected in [
                ({'token': 'wrong'}, 403), ({'host': 'example.org'}, 403), ({'path':'/wrong'}, 403),
                ({'body':b'', 'length':ai.INPUT_LIMIT+1}, 413), ({'content':'text/plain'}, 400),
                ({'body':encode_json(dict(input='ignored', schema=SCHEMA))}, 400),
                ({'body':encode_json(dict(input=PROMPT, schema=SCHEMA, model='anything'))}, 400),
                ({'body':encode_json(dict(input=PROMPT, schema={}))}, 422),
                ({'body':b'{"input":"test",'+PAYLOAD[1:]}, 400),
            ]:
                with self.subTest(expected=expected):
                    status, reply = await self.post(env, **change)
                    self.assertEqual(status, expected)
                    self.assertEqual(set(reply), {'code'})
            self.cli.chmod(0o722)
            self.assertEqual(await self.post(env), (503, {'code':'PROCESS_AI_UNAVAILABLE'}))
            self.assertFalse((self.home / 'launched').exists())

    async def test_the_candidate_choice_contract_takes_numbers_only(self):
        # The same contract as ANSWER_SCHEMA in the UI engine/understand/choose.mjs.
        schema = object_schema(answers=dict(type='array', items=object_schema(question=integer, choice=integer)))
        self.assertIn(ai.digest(encode_json(schema)), ai.SCHEMAS)
        self.assertTrue(ai._matches({'answers': [{'question': 1, 'choice': -1}]}, schema))
        for answer in ({'question': 1, 'choice': 'a name'}, {'question': 1}, {'question': 1, 'choice': 0, 'code': 'x'}):
            with self.subTest(answer=answer):
                self.assertFalse(ai._matches({'answers': [answer]}, schema))
        # An added field is another contract, and is not accepted.
        wider = object_schema(answers=dict(type='array', items=object_schema(question=integer, choice=integer, why=dict(type='string'))))
        async with ai.interpreter(True, time.time()+30) as env:
            self.assertEqual(await self.post(env, body=encode_json({'input': PROMPT, 'schema': wider})), (422, {'code': 'PROCESS_AI_SCHEMA_DENIED'}))

    async def test_response_schema_integrity_tool_and_size_limits(self):
        async with ai.interpreter(True, time.time()+30) as env:
            for mode, code in [('tool','TOOL_REJECTED'), ('wrong','INVALID_OUTPUT'), ('conflict','INVALID_OUTPUT'),
                               ('oversized','OUTPUT_LIMIT'), ('error','CLI_FAILED')]:
                with self.subTest(mode):
                    self.mode.write_text(mode)
                    self.assertEqual(await self.post(env), (502, {'code':'PROCESS_AI_'+code}))
            self.assertEqual(len((self.home / 'launched').read_text().splitlines()), 6)

    async def test_one_retry_consumes_both_calls(self):
        self.mode.write_text('retry')
        with patch.object(ai, 'CALL_LIMIT', 2):
            async with ai.interpreter(True, time.time()+30) as env:
                self.assertEqual((await self.post(env))[0], 200)
                self.assertEqual(await self.post(env), (429, {'code':'PROCESS_AI_LIMIT'}))
                self.assertEqual(len((self.home / 'launched').read_text().splitlines()), 2)

    async def test_timeout_disconnect_and_context_exit_reap_children(self):
        self.mode.write_text('delay')
        async with ai.interpreter(True, time.time()-1) as env:
            self.assertEqual(await self.post(env), (504, {'code':'PROCESS_AI_DEADLINE'}))
        async with ai.interpreter(True, time.time()+30) as env:
            with patch.object(ai, 'CALL_TIMEOUT', 1):
                self.assertEqual(await self.post(env), (504, {'code':'PROCESS_AI_DEADLINE'}))
            connections = [await self.open(env) for _ in range(3)]
            async with asyncio.timeout(6):
                while len((self.home / 'launched').read_text().splitlines()) < 4:
                    await asyncio.sleep(0.02)
            self.assertEqual(await self.post(env), (429, {'code':'PROCESS_AI_LIMIT'}))
            connections[0][1].close()
            await connections[0][1].wait_closed()
            async with asyncio.timeout(4):
                # Launch order may differ. One of the three child directories must disappear.
                dirs = [Path(row.split(' ', 1)[1]) for row in (self.home / 'launched').read_text().splitlines()[1:]]
                while all(path.exists() for path in dirs):
                    await asyncio.sleep(0.02)
        for _, writer in connections:
            writer.close()
            await writer.wait_closed()
        for line in (self.home / 'launched').read_text().splitlines():
            pid, scratch = line.split(' ', 1)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid), 0)
            self.assertFalse(Path(scratch).exists())
