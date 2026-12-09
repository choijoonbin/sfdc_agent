"""Bounded public response preview with credential redaction before truncation.

Incomplete credential prefixes stay in a short carry buffer. Once a credential
starts, its value is discarded statefully even if it spans many output chunks.
"""

import re

MAX_RESPONSE_TEXT = 32_000
REDACTED = '[보안 정보 숨김]'
_CARRY = 96
_START = re.compile(
    r'(?P<pem>-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----)'
    r'|(?P<key>(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|client[_-]?secret|password|authorization)\b)'
    r'|(?P<auth>(?:bearer|basic)\b(?=\s))'
    r'|(?P<token>ksk_|\b(?:sk-|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|xox[baprs]-|AIza|AKIA|ASIA|eyJ))', re.IGNORECASE)
_END_PEM = re.compile(r'-----END (?:[A-Z]+ )?PRIVATE KEY-----', re.IGNORECASE)
_BARE_END = re.compile(r'[\s\"\'`<>{}\[\](),;]')


def _clean(text):
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    return ''.join(char for char in text if (ord(char) >= 32 or char in '\n\t')
                   and not 127 <= ord(char) <= 159 and not 0xD800 <= ord(char) <= 0xDFFF)


class PublicResponseText:
    def __init__(self):
        self.pending = ''
        self.text = ''
        self.truncated = False
        self.mode = None
        self.quote = None
        self.escaped = False
        self.finished = False
        self.trailing_cr = False
        self.authorization = False

    def _append(self, value):
        if not value:
            return
        combined = self.text + value
        if len(combined) > MAX_RESPONSE_TEXT:
            self.truncated = True
            combined = combined[-MAX_RESPONSE_TEXT:]
        self.text = combined

    def feed(self, text, *, final=False):
        if self.finished or not isinstance(text, str):
            return self.snapshot()
        if self.trailing_cr and text.startswith('\n'):
            text = text[1:]
        self.trailing_cr = text.endswith('\r')
        self.pending += _clean(text)
        while self.pending:
            if self.mode == 'pem':
                end = _END_PEM.search(self.pending)
                if end:
                    self.pending = self.pending[end.end():]
                    self.mode = None
                    continue
                self.pending = '' if final else self.pending[-_CARRY:]
                break
            if self.mode == 'quoted':
                consumed = 0
                for char in self.pending:
                    consumed += 1
                    if self.escaped:
                        self.escaped = False
                    elif char == '\\':
                        self.escaped = True
                    elif char == self.quote:
                        self.mode = None
                        break
                self.pending = self.pending[consumed:]
                if self.mode is not None:
                    break
                continue
            if self.mode == 'bare':
                end = _BARE_END.search(self.pending)
                if end:
                    self.pending = self.pending[end.start():]
                    self.mode = None
                    continue
                self.pending = ''
                break
            if self.mode == 'authorization':
                end = re.search(r'[\n,;}]', self.pending)
                if end:
                    self.pending = self.pending[end.start():]
                    self.mode = None
                    continue
                self.pending = ''
                break
            if self.mode == 'authorization-scheme':
                lower = self.pending.lower()
                schemes = ('bearer', 'basic')
                if not final and any(scheme.startswith(lower) for scheme in schemes):
                    break
                scheme = next((value for value in schemes if lower.startswith(value)
                               and len(lower) > len(value) and lower[len(value)].isspace()), None)
                if scheme:
                    self.pending = self.pending[len(scheme):]
                    self.mode = 'auth'
                else:
                    self.mode = 'authorization'
                continue
            if self.mode == 'escaped-value':
                # Public generated JSON can contain another quoted language.
                # Its escaping depth is unknown here; redact the line rather
                # than expose a suffix after a possibly escaped closing quote.
                end = self.pending.find('\n')
                if end >= 0:
                    self.pending = self.pending[end:]
                    self.mode = None
                    continue
                self.pending = ''
                break
            if self.mode == 'key':
                stripped = self.pending.lstrip(' \t\n\"\'\\')
                self.pending = stripped
                if not stripped:
                    break
                if stripped[0] in ':=':
                    self.pending = stripped[1:]
                    self.mode = 'value'
                else:
                    self.mode = None
                continue
            if self.mode in {'value', 'auth'}:
                self.pending = self.pending.lstrip(' \t\n')
                if not self.pending:
                    break
                if self.mode == 'value' and self.pending[0] in '\"\'':
                    self.quote = self.pending[0]
                    self.pending = self.pending[1:]
                    self.mode = 'quoted'
                elif self.mode == 'value' and self.pending[0] == '\\':
                    self.mode = 'escaped-value'
                elif self.mode == 'value' and self.authorization:
                    self.mode = 'authorization-scheme'
                else:
                    self.mode = 'bare'
                continue
            match = _START.search(self.pending)
            if match:
                self._append(self.pending[:match.start()] + REDACTED)
                self.pending = self.pending[match.end():]
                self.authorization = match.lastgroup == 'key' and match.group().lower() == 'authorization'
                self.mode = {'pem': 'pem', 'key': 'key', 'auth': 'auth', 'token': 'bare'}[match.lastgroup]
                continue
            length = len(self.pending) if final else max(0, len(self.pending) - _CARRY)
            self._append(self.pending[:length])
            self.pending = self.pending[length:]
            break
        if final:
            self.pending = ''
            self.finished = True
        return self.snapshot()

    def finish(self):
        return self.feed('', final=True)

    def snapshot(self):
        return self.text, self.truncated
