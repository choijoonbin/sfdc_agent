"""Bounded observations of actual work and redacted public assistant output.

This module never owns execution, retries, admission or result validation.
"""

from contextlib import contextmanager, nullcontext
import copy
import re
from time import time
from .public_response_text import MAX_RESPONSE_TEXT

STEPS = frozenset({"prepare-source", "prepare-library", "restore-analysis", "analyze-source",
                   "prepare-ai", "authenticate-ai", "await-ai", "receive-ai", "validate-ai",
                   "generate-source", "repair-source", "validate-output", "save-output"})
STATES = frozenset({"started", "completed", "failed", "skipped"})
OPERATIONS = frozenset({"screen.review-plan", "screen.analyze.local", "screen.generate", "screen.repair",
                        "screen.analyze", "screen.metadata", "screen.capture", "screen.discovery",
                        "screen.plan", "screen.plan.repair", "story.classification", "story.analysis", "story.generate"})
INSTANCE = re.compile(r"[a-z0-9][a-z0-9:-]{0,63}")
MAX_CHARACTERS = 1024 * 1024


def observation_span(context, step, operation=None):
    """Old execution adapters without the optional observer retain their behavior."""
    observations = getattr(context, 'observations', None)
    return observations.span(step, operation) if observations is not None else nullcontext()


class ExecutionObservations:
    def __init__(self, alive, append, clock=lambda: int(time() * 1000)):
        self.alive, self.append, self.clock = alive, append, clock
        self.serial = 0
        self.steps = {}
        self.model = None
        # Story workflows share one execution observer but can call the model in
        # parallel. Lifecycle facts belong to each call; the optional public
        # preview remains the newest call, as required by the snapshot contract.
        self._model_calls = {}

    def observe(self, step, state, instance, operation=None):
        """Idempotent start/end facts; arbitrary strings and unknown ends fail closed."""
        if (not self.alive() or step not in STEPS or state not in STATES
                or not isinstance(instance, str) or not INSTANCE.fullmatch(instance)
                or operation is not None and operation not in OPERATIONS):
            return False
        previous = self.steps.get(instance)
        identity = (step, operation)
        if previous:
            if previous[:2] != identity:
                return False
            if previous[2] == state:
                return True
            if previous[2] != "started" or state == "started" or state == "skipped":
                return False
        elif state not in {"started", "skipped"} or len(self.steps) >= 96:
            return False
        value = {"type": "step", "step": step, "state": state, "instance": instance}
        if operation is not None:
            value["operation"] = operation
        self.append(value)
        self.steps[instance] = (*identity, state)
        return True

    def begin(self, step, operation=None):
        self.serial += 1
        instance = f"agent:{self.serial}"
        return instance if self.observe(step, "started", instance, operation) else None

    def finish(self, instance, failed=False):
        previous = self.steps.get(instance)
        if previous:
            self.observe(previous[0], "failed" if failed else "completed", instance, previous[1])

    @contextmanager
    def span(self, step, operation=None):
        instance = self.safe_begin(step, operation)
        try:
            yield instance
        except BaseException:
            self.safe_finish(instance, failed=True)
            raise
        else:
            self.safe_finish(instance)

    def safe_begin(self, step, operation=None):
        try:
            return self.begin(step, operation)
        except Exception:
            return None

    def safe_finish(self, instance, failed=False):
        try:
            self.finish(instance, failed)
        except Exception:
            pass

    def start_model(self, operation, *, public_response=False):
        if not self.alive() or operation not in OPERATIONS:
            return None
        instance = self.safe_begin("await-ai", operation)
        if instance is None:
            return None
        started = max(self.clock(), self.model['startedAt'] + 1 if self.model else 0)
        self.model = {"instance": instance, "operation": operation, "characters": 0,
                      "startedAt": started, "firstOutputAt": None, "lastOutputAt": None, "completedAt": None}
        if public_response is True:
            self.model.update(responseText='', responseTruncated=False)
        self._model_calls[instance] = {"model": self.model, "receiving": None}
        return instance

    def model_output(self, instance, characters):
        """Counts never contain text; the owning turn's optional redacted preview is separate."""
        call = self._model_calls.get(instance)
        if (not self.alive() or not call or type(characters) is not int
                or not call["model"]["characters"] < characters <= MAX_CHARACTERS):
            return
        model = call["model"]
        now = max(self.clock(), model['lastOutputAt'] or model['startedAt'])
        if model["firstOutputAt"] is None:
            model["firstOutputAt"] = now
            self.safe_finish(instance)
            call["receiving"] = self.safe_begin("receive-ai", model["operation"])
        model["characters"] = characters
        model["lastOutputAt"] = now

    def model_response(self, instance, text, truncated):
        """Replace this turn's already-redacted bounded preview, never append deltas."""
        if (not self.alive() or not self.model or self.model['instance'] != instance
                or instance not in self._model_calls or self.model['firstOutputAt'] is None
                or not isinstance(text, str) or len(text) > MAX_RESPONSE_TEXT or type(truncated) is not bool
                or any((ord(char) < 32 and char not in '\n\t') or 127 <= ord(char) <= 159
                       or 0xD800 <= ord(char) <= 0xDFFF for char in text)):
            return
        if self.model.get('responseText') == text and self.model.get('responseTruncated') == truncated:
            return
        self.model['responseText'] = text
        self.model['responseTruncated'] = truncated
        # EOF can release a safe pending suffix without increasing characters.
        # Keep that publication newer than an earlier equal-count snapshot.
        self.model['lastOutputAt'] = max(self.clock(), self.model['lastOutputAt'] + 1)

    def finish_model(self, instance, *, failed=False):
        if not self.alive():
            return
        call = self._model_calls.pop(instance, None)
        if call is None:
            return
        model = call["model"]
        if not failed:
            model["completedAt"] = max(self.clock(), model['lastOutputAt'] or model['startedAt'])
        self.safe_finish(instance, failed=failed)
        self.safe_finish(call["receiving"], failed=failed)

    def safe_finish_model(self, instance, failed=False):
        try:
            self.finish_model(instance, failed=failed)
        except Exception:
            pass

    def snapshot(self):
        return {"model": copy.deepcopy(self.model)}
