"""Observe public assistant chunks; an optional preview is bounded and redacted."""

from time import monotonic
from hashlib import sha256

from .strict_json import decode_json
from .execution_observations import MAX_CHARACTERS
from .public_response_text import PublicResponseText
from .public_response_summary import PublicResponseSummary


class PublicOutputObserver:
    MAX_LINE = 2 * 1024 * 1024

    def __init__(self, observation, on_output, *, on_response=None, operation=None, on_summary=None, clock=monotonic):
        self.observation = observation
        self.on_output = on_output
        self.characters = 0
        self.line = bytearray()
        self.discarding = False
        self.disabled = False
        self.on_response = on_response
        self.response = PublicResponseText() if callable(on_response) else None
        self.response_clock = clock
        self.response_sent = None
        self.response_sent_at = None
        self.on_summary = on_summary
        self.summary = PublicResponseSummary(operation) if callable(on_summary) else None
        self.summary_sent = None
        self.public_characters = 0
        self.public_digest = sha256()

    def feed(self, data):
        try:
            self.observation.feed(data)
        except Exception:
            # Optional observation must not alter the CLI/result parser outcome.
            pass
        if self.disabled:
            return
        try:
            for fragment in data.splitlines(keepends=True):
                ended = fragment.endswith((b"\n", b"\r"))
                if len(self.line) + len(fragment) > self.MAX_LINE:
                    self.line.clear()
                    self.discarding = True
                if not self.discarding:
                    self.line.extend(fragment)
                if ended:
                    if not self.discarding:
                        self._line(self.line)
                    self.line.clear()
                    self.discarding = False
        except Exception:
            self.disabled = True
            self.line.clear()

    def _line(self, line):
        try:
            event = decode_json(bytes(line))
            kind, data = event.get("type"), event.get("data", {})
            text = None
            if kind == "sessionUpdate":
                update = data.get("update", {})
                content = update.get("content", {})
                if update.get("sessionUpdate") == "agent_message_chunk" and content.get("type") == "text":
                    text = content.get("text")
            elif kind == "runFinished":
                terminal = data.get("finalText")
                if self.public_characters == 0:
                    # Some providers publish only a terminal public answer.
                    text = terminal
                elif isinstance(terminal, str) and len(terminal) > self.public_characters:
                    prefix = terminal[:self.public_characters].encode('utf-8', errors='replace')
                    if sha256(prefix).digest() == self.public_digest.digest():
                        # Observe only an actual unseen suffix, never duplicate
                        # the finalText replay or join unrelated model messages.
                        text = terminal[self.public_characters:]
            if isinstance(text, str) and text:
                self.public_digest.update(text.encode('utf-8', errors='replace'))
                self.public_characters += len(text)
                self.characters = min(MAX_CHARACTERS, self.characters + len(text))
                self.on_output(self.characters)
                if self.response is not None:
                    self.response.feed(text)
                if self.summary is not None:
                    self.summary.feed(text)
                self._publish_response()
        except (ValueError, TypeError, AttributeError, RecursionError):
            return

    def _publish_response(self, *, force=False):
        now = self.response_clock()
        if not force and self.response_sent_at is not None and now - self.response_sent_at < 0.05:
            return
        published = False
        if self.response is not None and callable(self.on_response):
            value = self.response.snapshot()
            if value != self.response_sent and value[0]:
                try:
                    self.on_response(*value)
                    self.response_sent = value
                    published = True
                except Exception:
                    # Optional display failures never disable sibling channels.
                    self.on_response = None
                    self.response = None
        if self.summary is not None and callable(self.on_summary):
            value = self.summary.snapshot()
            if value != self.summary_sent:
                try:
                    self.on_summary(value)
                    self.summary_sent = value
                    published = True
                except Exception:
                    self.on_summary = None
                    self.summary = None
        if published:
            self.response_sent_at = now

    def finish(self):
        """EOF is also a complete final JSONL record, even without a trailing LF."""
        if not self.disabled and self.line and not self.discarding:
            try:
                self._line(self.line)
            except Exception:
                self.disabled = True
        self.line.clear()
        self.discarding = False
        if not self.disabled and self.response is not None:
            self.response.finish()
        if not self.disabled and self.summary is not None:
            self.summary.finish()
        if not self.disabled:
            self._publish_response(force=True)

    def receipt(self):
        return self.observation.receipt()
