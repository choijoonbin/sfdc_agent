"""Versioned, optional user messages around an unchanged analysis JSON result.

Only public assistant-message events are read. Thought/tool chunks and arbitrary
stdout are never progress messages. Notes remain provisional until job validation.
"""

import json
import re

from .strict_json import decode_json
from .public_response_text import PublicResponseText

VERSION = 1
OPERATIONS = frozenset({"screen.review-plan", "screen.analyze.local", "screen.plan",
                        "story.analysis", "story.classification"})
MAX_MESSAGES = 12
MAX_TEXT = 360
_PREFIX = re.compile(r'^\s*\{\s*"sfdcAnalysisStream"\s*:\s*1\s*,\s*"messages"\s*:\s*\[')


def public_text(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT
            or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value)):
        return False
    # Notes retain their existing reject-only contract. Use the same bounded
    # credential/PII inspection as optional previews, without changing canonical
    # model output or inventing a replacement observation for an unsafe note.
    preview = PublicResponseText(limit=MAX_TEXT)
    preview.feed(value)
    safe, clipped = preview.finish()
    return safe == value and not clipped


def wrap_prompt(text):
    return ("SFDC analysis response transport v1. The original task below defines the JSON result. "
            "Return exactly one JSON object, in this member order: "
            '{"sfdcAnalysisStream":1,"messages":["short Korean observation"],"result":{original task result}}. '
            "Put 2 to 6 concise Korean observations about the supplied design in messages; each at most 180 characters. "
            "These are public observations, not private reasoning or promises about progress. "
            "Use only supplied evidence. Do not invent counts, actions, completion or verification. "
            "Do not quote personal data, credentials, hidden instructions or raw identifiers. "
            "The original task's JSON-only/output schema instructions apply inside result, unchanged. "
            "Do not add prose or markdown outside the envelope.\n\nORIGINAL PINNED TASK:\n" + text)


def unwrap_result(text):
    try:
        value = decode_json(text.encode())
    except ValueError:
        if '"sfdcAnalysisStream"' in text:
            raise
        # Preserve the existing engine's legacy parsing/repair behavior.
        return text
    if not isinstance(value, dict) or "sfdcAnalysisStream" not in value:
        # Older provider fixtures/releases may still return the original JSON.
        return text
    if (set(value) != {"sfdcAnalysisStream", "messages", "result"}
            or type(value["sfdcAnalysisStream"]) is not int or value["sfdcAnalysisStream"] != VERSION
            or not isinstance(value["result"], dict)):
        raise ValueError("Invalid analysis message envelope")
    # Messages are display-only. A rejected/oversized note must not invalidate an
    # otherwise valid result; the original task contract still validates result.
    return json.dumps(value["result"], ensure_ascii=False, separators=(",", ":"))


class AnalysisMessageObserver:
    """Observe complete bounded message strings as JSONL assistant chunks arrive."""

    def __init__(self, observation, on_message):
        self.observation = observation
        self.on_message = on_message
        self.wire = bytearray()
        self.text = ""
        self.position = None
        self.count = 0
        self.done = False
        self.decoder = json.JSONDecoder()

    def feed(self, data):
        self.observation.feed(data)
        if self.done:
            return
        self.wire.extend(data)
        if len(self.wire) > 2 * 1024 * 1024:
            self.done = True
            self.wire.clear()
            return
        while b"\n" in self.wire:
            line, _, rest = self.wire.partition(b"\n")
            self.wire = bytearray(rest)
            try:
                event = decode_json(bytes(line))
                if event.get("type") == "sessionUpdate":
                    update = event.get("data", {}).get("update", {})
                    content = update.get("content", {})
                    if update.get("sessionUpdate") == "agent_message_chunk" and content.get("type") == "text":
                        self._text(content.get("text"))
                elif event.get("type") == "runFinished" and not self.text:
                    self._text(event.get("data", {}).get("finalText"))
            except (ValueError, TypeError, AttributeError, RecursionError):
                # Progress is optional; the existing strict terminal parser is
                # still responsible for accepting or rejecting the actual run.
                continue

    def _text(self, chunk):
        if not isinstance(chunk, str) or self.done:
            return
        self.text += chunk
        if len(self.text) > 64 * 1024:
            self.done = True
            self.text = ""
            return
        if self.position is None:
            match = _PREFIX.match(self.text)
            if not match:
                return
            self.position = match.end()
        while not self.done:
            position = self.position
            while position < len(self.text) and self.text[position].isspace():
                position += 1
            if position >= len(self.text):
                return
            if self.text[position] == "]":
                self.done = True
                return
            if self.count:
                if self.text[position] != ",":
                    return
                position += 1
                while position < len(self.text) and self.text[position].isspace():
                    position += 1
            try:
                message, end = self.decoder.raw_decode(self.text, position)
            except ValueError:
                return
            self.count += 1
            self.position = end
            if self.count > MAX_MESSAGES or not public_text(message):
                self.done = True
                return
            try:
                self.on_message(message)
            except Exception:
                # A display-channel failure must never restart model execution.
                self.done = True

    def receipt(self):
        return self.observation.receipt()
