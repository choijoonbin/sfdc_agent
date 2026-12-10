"""Bounded structural highlights of actual public output, before tail clipping.

Generated source strings are lexed and discarded, never buffered or interpreted.
Only complete allowlisted fact strings pass through a separate preview sanitizer.
This parser owns no result acceptance, retries, files, or execution state.
"""

import copy
import json
import re

from .public_response_text import PublicResponseText

MAX_INPUT = 2 * 1024 * 1024
MAX_DEPTH = 16
MAX_TOKENS = 4096
MAX_KEYS = 128
MAX_KEY_TEXT = 128
MAX_FACT_INPUT = 4096
MAX_FACTS = 8
MAX_FILES = 6
_ANALYSIS = {'screen.review-plan', 'screen.analyze.local', 'screen.plan', 'story.analysis', 'story.classification'}
_GENERATION = {'screen.generate', 'screen.repair', 'story.generate'}
_SOURCES = {'html': ('화면 구성', 'HTML'), 'css': ('화면 스타일', 'CSS'), 'js': ('사용자 동작', 'JavaScript')}
_FILENAME = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,120}\.(?:html|css|js)')
_ATOM = re.compile(r'(?:true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)')


class PublicResponseSummary:
    def __init__(self, operation):
        self.operation = operation
        self.stack = []
        self.started = self.complete = self.finished = self.halted = self.partial = False
        self.total = self.tokens = 0
        self.prefix = self.trailer = ''
        self.string = None
        self.primitive = None
        self.key_text = ''
        self.escape = False
        self.unicode = None
        self.path = ()
        self.fact = None
        self.fact_chunk = ''
        self.fact_input = 0
        self.file = None
        self.facts = []
        self.envelope_facts = []
        self.fact_total = self.envelope_total = 0
        self.files = []
        self.envelope = False
        self.envelope_version = False
        self.result_object = False
        self.root_keys = set()

    def _stop(self, *, invalid=False):
        self.halted = self.partial = True
        self.stack.clear()
        self.string = self.primitive = self.fact = self.file = None
        self.fact_chunk = self.key_text = ''
        if invalid:
            self.facts.clear(); self.envelope_facts.clear(); self.files.clear()
            self.fact_total = self.envelope_total = 0

    def _value_path(self):
        if not self.stack:
            return ()
        frame = self.stack[-1]
        return frame['path'] + (frame['key'] if frame['kind'] == 'object' else frame['index'],)

    def _after_value(self):
        if not self.stack:
            self.complete = True
            if self.envelope and (self.root_keys != {'sfdcAnalysisStream', 'messages', 'result'}
                                  or not self.envelope_version or not self.result_object):
                self._stop(invalid=True)
            return
        frame = self.stack[-1]
        frame['expect'] = 'comma'
        if frame['kind'] == 'array':
            frame['index'] += 1

    def _fact_label(self, path):
        if path == ('title',) and self.operation in {'screen.generate', 'screen.repair'}:
            return '화면명'
        item = len(path) == 3 and type(path[1]) is int
        if self.operation == 'screen.review-plan' and item:
            if path[0] == 'mappings' and path[2] == 'label': return '구성 요소'
            if path[0] == 'issues' and path[2] == 'message': return '확인 필요 사항'
        if self.operation == 'story.analysis':
            if len(path) == 5 and path[0] == 'spec' and type(path[1]) is int and type(path[3]) is int:
                if path[2] == 'items' and path[4] == 'requirement': return '분석한 요구사항'
                if path[2] == 'gaps' and path[4] == 'reason': return '확인 필요 사항'
            if item and path[0] == 'scenarios' and path[2] == 'title': return '시나리오'
        if self.operation in {'story.generate', 'story.analysis', 'screen.generate', 'screen.repair'} and item:
            if path[0] == 'unresolved' and path[2] in {'reason', 'message'}: return '확인 필요 사항'
        return None

    def _begin_string(self, path):
        self.string = 'value'; self.path = path
        self.escape = False; self.unicode = None
        envelope = self.operation in _ANALYSIS and path[:1] == ('result',)
        normalized = path[1:] if envelope else path
        label = self._fact_label(normalized)
        self.fact = (PublicResponseText(limit=360, retain='head'), label, normalized, envelope) if label else None
        self.fact_chunk = ''; self.fact_input = 0; self.file = None
        if self.operation in _GENERATION:
            name = path[-1] if path else None
            source = (len(path) == 1 and name in _SOURCES
                      or len(path) == 2 and path[0] == 'files' and isinstance(name, str) and _FILENAME.fullmatch(name))
            if source:
                if len(self.files) == MAX_FILES:
                    self.partial = True
                else:
                    title, format_ = _SOURCES[name.rsplit('.', 1)[-1]]
                    self.file = {'key': '/'.join(map(str, path)), 'name': name, 'title': title, 'format': format_, 'complete': False}
                    self.files.append(self.file)

    def _decoded(self, char):
        if self.string == 'key':
            self.key_text += char
            if len(self.key_text) > MAX_KEY_TEXT: self._stop()
        elif self.fact:
            self.fact_input += len(char)
            if self.fact_input <= MAX_FACT_INPUT:
                self.fact_chunk += char
                if len(self.fact_chunk) >= 64:
                    self.fact[0].feed(self.fact_chunk); self.fact_chunk = ''

    def _end_string(self):
        if self.string == 'key':
            frame = self.stack[-1]
            key = self.key_text
            if key in frame['keys']:
                self._stop(invalid=True); return
            if len(frame['keys']) == MAX_KEYS:
                self._stop(); return
            frame['keys'].add(key); frame['key'] = key; frame['expect'] = 'colon'
            if not frame['path']:
                self.root_keys = frame['keys']
                if key == 'sfdcAnalysisStream' and self.operation in _ANALYSIS:
                    self.envelope = True
                if self.envelope and not self.root_keys <= {'sfdcAnalysisStream', 'messages', 'result'}:
                    self._stop(invalid=True); return
        else:
            if self.fact:
                sanitizer, label, path, envelope = self.fact
                sanitizer.feed(self.fact_chunk)
                text, clipped = sanitizer.finish()
                if text.strip():
                    fact = {'key': '/'.join(map(str, path)), 'label': label, 'text': text,
                            'clipped': clipped or self.fact_input > MAX_FACT_INPUT}
                    target = self.envelope_facts if envelope else self.facts
                    target.append(fact)
                    target.sort(key=lambda value: value['label'] != '확인 필요 사항')
                    del target[MAX_FACTS:]
                    if envelope: self.envelope_total += 1
                    else: self.fact_total += 1
            if self.file is not None: self.file['complete'] = True
            self._after_value()
        self.string = self.fact = self.file = None
        self.key_text = self.fact_chunk = ''

    def _string_char(self, char):
        if self.unicode is not None:
            if char not in '0123456789abcdefABCDEF': self._stop(invalid=True); return
            self.unicode += char
            if len(self.unicode) == 4:
                self._decoded(chr(int(self.unicode, 16))); self.unicode = None
            return
        if self.escape:
            self.escape = False
            if char == 'u': self.unicode = ''; return
            decoded = {'"': '"', '\\': '\\', '/': '/', 'b': '\b', 'f': '\f', 'n': '\n', 'r': '\r', 't': '\t'}.get(char)
            if decoded is None: self._stop(invalid=True)
            else: self._decoded(decoded)
        elif char == '\\': self.escape = True
        elif char == '"': self._end_string()
        elif ord(char) < 32: self._stop(invalid=True)
        else: self._decoded(char)

    def _atom(self):
        atom = self.primitive; self.primitive = None
        if not _ATOM.fullmatch(atom): self._stop(invalid=True); return
        if self.path == ('sfdcAnalysisStream',) and self.operation in _ANALYSIS:
            version = json.loads(atom)
            if type(version) is not int or version != 1: self._stop(invalid=True); return
            self.envelope_version = True
        self._after_value()

    def _begin_value(self, char):
        self.tokens += 1
        if self.tokens > MAX_TOKENS: self._stop(); return
        path = self._value_path()
        if path == ('result',): self.result_object = char == '{'
        if char in '{[':
            if len(self.stack) == MAX_DEPTH: self._stop(); return
            self.stack.append({'kind': 'object' if char == '{' else 'array', 'path': path,
                               'expect': 'key-or-end' if char == '{' else 'value-or-end',
                               'keys': set(), 'index': 0, 'key': None})
        elif char == '"': self._begin_string(path)
        elif char in '-0123456789tfn': self.primitive = char; self.path = path
        else: self._stop(invalid=True)

    def _char(self, char):
        if self.string is not None:
            self._string_char(char); return
        if self.primitive is not None:
            if char not in ' \t\r\n,]}':
                self.primitive += char
                if len(self.primitive) > 64: self._stop()
                return
            self._atom()
            if self.halted: return
        if self.complete:
            if char not in ' \t\r\n':
                self.trailer += char
                if len(self.trailer) > 3 or not '```'.startswith(self.trailer): self._stop(invalid=True)
            return
        if not self.started:
            if self.prefix:
                self.prefix += char
                if len(self.prefix) > 24: self._stop(invalid=True); return
                if char == '\n':
                    if not re.fullmatch(r'```(?:json)?[ \t]*\r?\n', self.prefix, re.IGNORECASE): self._stop(invalid=True)
                    self.prefix = ''
                elif not ('```json'.startswith(self.prefix.lower()) or re.fullmatch(r'```(?:json)?[ \t\r]*', self.prefix, re.IGNORECASE)):
                    self._stop(invalid=True)
                return
            if char in ' \t\r\n': return
            if char == '`': self.prefix = '`'; return
            if char != '{': self._stop(invalid=True); return
            self.started = True; self._begin_value(char); return
        frame = self.stack[-1]
        if char in ' \t\r\n': return
        expect = frame['expect']; object_ = frame['kind'] == 'object'
        if expect in {'key', 'key-or-end'}:
            if char == '}' and expect == 'key-or-end': self.stack.pop(); self._after_value()
            elif char == '"': self.string = 'key'; self.key_text = ''; self.escape = False; self.unicode = None
            else: self._stop(invalid=True)
        elif expect == 'colon':
            if char == ':': frame['expect'] = 'value'
            else: self._stop(invalid=True)
        elif expect in {'value', 'value-or-end'}:
            if char == ']' and not object_ and expect == 'value-or-end': self.stack.pop(); self._after_value()
            else: self._begin_value(char)
        elif expect == 'comma':
            if char == ('}' if object_ else ']'): self.stack.pop(); self._after_value()
            elif char == ',': frame['expect'] = 'key' if object_ else 'value'
            else: self._stop(invalid=True)

    def feed(self, text):
        if self.finished or self.halted or not isinstance(text, str): return self.snapshot()
        for char in text:
            self.total += 1
            if self.total > MAX_INPUT: self._stop(); break
            self._char(char)
            if self.halted: break
        return self.snapshot()

    def finish(self):
        if self.finished: return self.snapshot()
        if self.primitive is not None and not self.halted: self._atom()
        if not self.complete or self.trailer not in {'', '```'}: self.partial = True
        self.finished = True
        self.fact = self.string = self.file = None
        self.fact_chunk = self.key_text = ''
        return self.snapshot()

    def snapshot(self):
        facts = self.envelope_facts if self.envelope else self.facts
        total = self.envelope_total if self.envelope else self.fact_total
        if self.envelope and not self.envelope_version: facts, total = [], 0
        return {'facts': copy.deepcopy(facts), 'files': copy.deepcopy(self.files),
                'omitted': max(0, total - len(facts)), 'partial': self.partial}
