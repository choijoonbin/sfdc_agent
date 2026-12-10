"""Bounded public response preview with credential redaction before truncation.

Incomplete credential prefixes stay in a short carry buffer. Once a credential
starts, its value is discarded statefully even if it spans many output chunks.
"""

import re

MAX_RESPONSE_TEXT = 32_000
REDACTED = '[보안 정보 숨김]'
# Credential lookbehind plus a separate bounded, in-flight email candidate.
# Escapes are inspected, never rewritten in output.
_CARRY = 96
MAX_ESCAPE_DEPTH = 4
MAX_INSPECTION_BUFFER = 16_384
_INPUT_SLICE = 4096
_PHONE = r'(?<![0-9])(?:01[016789]|\+82[- \t\n]{0,3}1[016789])[- \t\n]{0,3}[0-9]{3,4}[- \t\n]{0,3}[0-9]{4}(?![0-9])'
_RESIDENT = r'(?<![0-9])[0-9]{6}[- \t\n]{0,3}[0-9]{7}(?![0-9])'
_EMAIL = r"(?<![A-Z0-9.!#$%&'*+/=?^_`{|}~-])[A-Z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Z0-9](?:[A-Z0-9.-]{0,188})\.[A-Z]{2,63}(?![A-Z0-9.-])"
_EMAIL_PENDING = re.compile(r"(?<![A-Z0-9.!#$%&'*+/=?^_`{|}~-])[A-Z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Z0-9.-]*$", re.IGNORECASE)
_START = re.compile(
    r'(?P<pem>-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----)'
    r'|(?P<key>(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|client[_-]?secret|password|authorization)\b)'
    r'|(?P<auth>(?:bearer|basic)\b(?=\s))'
    r'|(?P<token>ksk_|\b(?:sk-|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|xox[baprs]-|AIza|AKIA|ASIA|eyJ))'
    rf'|(?P<pii>{_PHONE}|{_RESIDENT}|{_EMAIL})', re.IGNORECASE)
_END_PEM = re.compile(r'-----END (?:[A-Z]+ )?PRIVATE KEY-----', re.IGNORECASE)
_BARE_END = re.compile(r'[\s\"\'`<>{}\[\](),;]')


def _clean(text):
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    return ''.join(char for char in text if (ord(char) >= 32 or char in '\n\t')
                   and not 127 <= ord(char) <= 159 and not 0xD800 <= ord(char) <= 0xDFFF)


def _inspection(text):
    """Return a bounded decoded inspection view with original character spans.

    JSON/JavaScript string nesting can escape the same key more than once. The
    view decodes at most four layers, retains source offsets and withholds a
    trailing incomplete escape. No decoded character is ever emitted directly.
    """
    items = [(char, index, index + 1) for index, char in enumerate(text)]
    incomplete = None
    escapes = {'\\': '\\', '"': '"', "'": "'", '/': '/', 'n': '\n', 'r': '\n', 't': '\t', 'b': '\b', 'f': '\f'}
    for _ in range(MAX_ESCAPE_DEPTH):
        result, index = [], 0
        while index < len(items):
            char, start, end = items[index]
            if char == '\\':
                if index + 1 == len(items):
                    incomplete = start; break
                next_char = items[index + 1][0]
                if next_char == 'u':
                    digits = ''.join(item[0] for item in items[index + 2:index + 6])
                    if len(digits) < 4 and re.fullmatch(r'[0-9a-fA-F]*', digits):
                        incomplete = start; break
                    if len(digits) == 4 and re.fullmatch(r'[0-9a-fA-F]{4}', digits):
                        result.append((chr(int(digits, 16)), start, items[index + 5][2])); index += 6; continue
                elif next_char in escapes:
                    result.append((escapes[next_char], start, items[index + 1][2])); index += 2; continue
            result.append((char, start, end)); index += 1
        if result == items:
            break
        items = result
    value = ''.join(item[0] for item in items)
    # More deeply encoded values are outside the supported inspection depth.
    # Hide that line conservatively instead of claiming complete inspection.
    unsupported = re.search(r'\\+(?:u[0-9a-fA-F]{4}|[\\"\'])', value)
    return value, items, incomplete, unsupported


class PublicResponseText:
    def __init__(self, *, limit=MAX_RESPONSE_TEXT, retain='tail'):
        if type(limit) is not int or not 1 <= limit <= MAX_RESPONSE_TEXT or retain not in {'head', 'tail'}:
            raise ValueError('Invalid public preview bounds')
        self.limit, self.retain = limit, retain
        self.pending = ''
        self.text = ''
        self.truncated = False
        self.mode = None
        self.quote = None
        self.escaped = False
        self.finished = False
        self.trailing_cr = False
        self.authorization = False
        self.pending_high_surrogate = None

    def _append(self, value):
        if not value:
            return
        combined = self.text + value
        if len(combined) > self.limit:
            self.truncated = True
            combined = combined[-self.limit:] if self.retain == 'tail' else combined[:self.limit]
        self.text = combined

    def _normalize(self, text):
        if self.trailing_cr and text.startswith('\n'):
            text = text[1:]
        self.trailing_cr = text.endswith('\r') if text else self.trailing_cr
        clean = []
        for char in text.replace('\r\n', '\n').replace('\r', '\n'):
            code = ord(char)
            if self.pending_high_surrogate is not None:
                high = self.pending_high_surrogate; self.pending_high_surrogate = None
                if 0xDC00 <= code <= 0xDFFF:
                    clean.append(chr(0x10000 + (high - 0xD800) * 1024 + code - 0xDC00)); continue
            if 0xD800 <= code <= 0xDBFF:
                self.pending_high_surrogate = code
            elif (code >= 32 or char in '\n\t') and not 127 <= code <= 159 and not 0xDC00 <= code <= 0xDFFF:
                clean.append(char)
        return ''.join(clean)

    def feed(self, text, *, final=False):
        if self.finished or not isinstance(text, str):
            return self.snapshot()
        cleaned = self._normalize(text)
        for index in range(0, len(cleaned), _INPUT_SLICE):
            self.pending += cleaned[index:index + _INPUT_SLICE]
            self._drain(final=False)
        if final:
            self._drain(final=True)
            self.pending = ''
            self.pending_high_surrogate = None
            self.finished = True
        return self.snapshot()

    def _drain(self, *, final):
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
                inspected, spans, _, unsupported = _inspection(self.pending)
                if unsupported:
                    self.pending = ''; self.mode = 'escaped-value'; break
                count = len(inspected) - len(inspected.lstrip(' \t\n\"\'\\'))
                consumed = 0
                if count:
                    consumed = spans[count - 1][2]
                    self.pending = self.pending[consumed:]
                    inspected = inspected[count:]; spans = spans[count:]
                if not inspected:
                    break
                if inspected[0] in ':=':
                    self.pending = self.pending[spans[0][2] - consumed:]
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
            inspected, spans, incomplete, unsupported = _inspection(self.pending)
            match = _START.search(inspected)
            if unsupported and (match is None or unsupported.start() < match.start()):
                start = spans[unsupported.start()][1]
                self._append(self.pending[:start] + REDACTED)
                self.pending = ''; self.mode = 'escaped-value'; break
            if match:
                self._append(self.pending[:spans[match.start()][1]] + REDACTED)
                self.pending = self.pending[spans[match.end() - 1][2]:]
                self.authorization = match.lastgroup == 'key' and match.group().lower() == 'authorization'
                self.mode = {'pem': 'pem', 'key': 'key', 'auth': 'auth', 'token': 'bare', 'pii': 'bare'}[match.lastgroup]
                continue
            if unsupported or len(self.pending) > MAX_INSPECTION_BUFFER:
                self._append(REDACTED); self.pending = ''; self.mode = 'escaped-value'; break
            length = len(self.pending) if final else spans[max(0, len(spans) - _CARRY) - 1][2] if len(spans) > _CARRY else 0
            email = _EMAIL_PENDING.search(inspected)
            if not final and email:
                start = spans[email.start()][1]
                if len(email.group()) > 320:
                    self._append(self.pending[:start] + REDACTED)
                    self.pending = ''; self.mode = 'bare'; break
                length = min(length, start)
            if not final and incomplete is not None:
                length = min(length, incomplete)
            self._append(self.pending[:length])
            self.pending = self.pending[length:]
            break

    def finish(self):
        return self.feed('', final=True)

    def snapshot(self):
        return self.text, self.truncated
