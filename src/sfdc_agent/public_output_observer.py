"""Count actual public assistant text without publishing or retaining its body."""

from .strict_json import decode_json
from .execution_observations import MAX_CHARACTERS


class PublicOutputObserver:
    MAX_LINE = 2 * 1024 * 1024

    def __init__(self, observation, on_output):
        self.observation = observation
        self.on_output = on_output
        self.characters = 0
        self.line = bytearray()
        self.discarding = False
        self.disabled = False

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
            elif kind == "runFinished" and self.characters == 0:
                # Some provider versions publish only a terminal public answer.
                text = data.get("finalText")
            if isinstance(text, str) and text:
                self.characters = min(MAX_CHARACTERS, self.characters + len(text))
                self.on_output(self.characters)
        except (ValueError, TypeError, AttributeError, RecursionError):
            return

    def finish(self):
        """EOF is also a complete final JSONL record, even without a trailing LF."""
        if not self.disabled and self.line and not self.discarding:
            try:
                self._line(self.line)
            except Exception:
                self.disabled = True
        self.line.clear()
        self.discarding = False

    def receipt(self):
        return self.observation.receipt()
