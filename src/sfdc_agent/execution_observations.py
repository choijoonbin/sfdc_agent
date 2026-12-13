"""Bounded observations of actual work and redacted public assistant output.

This module never owns execution, retries, admission or result validation.
"""

from contextlib import contextmanager, nullcontext
import copy
from functools import wraps
import re
from threading import RLock
from time import time
from .public_response_text import MAX_RESPONSE_TEXT
from .semantic_observations import SemanticObservations

STEPS = frozenset({"prepare-source", "prepare-library", "restore-analysis", "analyze-source",
                   "prepare-ai", "authenticate-ai", "await-ai", "receive-ai", "validate-ai",
                   "generate-source", "repair-source", "validate-output", "save-output", "checkpoint-output"})
STATES = frozenset({"started", "completed", "failed", "skipped"})
OPERATIONS = frozenset({"screen.review-plan", "screen.analyze.local", "screen.generate", "screen.repair",
                        "screen.analyze", "screen.metadata", "screen.capture", "screen.discovery",
                        "screen.plan", "screen.plan.repair", "story.classification", "story.analysis", "story.generate"})
INSTANCE = re.compile(r"[a-z0-9][a-z0-9:-]{0,63}")
MAX_CHARACTERS = 1024 * 1024


def _locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return call


def observation_span(context, step, operation=None):
    """Old execution adapters without the optional observer retain their behavior."""
    observations = getattr(context, 'observations', None)
    return observations.span(step, operation) if observations is not None else nullcontext()


class ExecutionObservations:
    def __init__(self, alive, append, clock=lambda: int(time() * 1000), *, lock=None):
        self.alive, self.append, self.clock = alive, append, clock
        self._lock = lock or RLock()
        self._state = SemanticObservations(clock)
        self.serial = 0
        self.steps = self._state.steps
        self.model = None
        # Story workflows share one execution observer but can call the model in
        # parallel. Lifecycle facts belong to each call; the optional public
        # preview remains the newest call, as required by the snapshot contract.
        self._model_calls = {}
        self._latest_model_started = 0

    @_locked
    def observe(self, step, state, instance, operation=None):
        """Idempotent start/end facts; arbitrary strings and unknown ends fail closed."""
        if (not self.alive() or step not in STEPS or state not in STATES
                or not isinstance(instance, str) or not INSTANCE.fullmatch(instance)
                or operation is not None and operation not in OPERATIONS):
            return False
        accepted, changed = self._state.step(step, state, instance, operation)
        if not accepted or not changed:
            return accepted
        value = {"type": "step", "step": step, "state": state, "instance": instance}
        if operation is not None:
            value["operation"] = operation
        try:
            self.append(value)
        except Exception:
            # Current state already contains the fact. Optional journal failure
            # must not discard it or change the work's outcome.
            self._state.limit_journal()
        return True

    @_locked
    def begin(self, step, operation=None):
        self.serial += 1
        instance = f"agent:{self.serial}"
        if self.observe(step, "started", instance, operation):
            return instance
        self._state.issued_but_unobserved(instance)
        return None

    @_locked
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

    @_locked
    def start_model(self, operation, *, public_response=False):
        if not self.alive() or operation not in OPERATIONS:
            return None
        if not self._state.call_available():
            self.model = None
            self._state.clear_summary()
            return None
        instance = self.safe_begin("await-ai", operation)
        if instance is None:
            return None
        started = max(self.clock(), self._latest_model_started + 1)
        self._latest_model_started = started
        self.model = {"instance": instance, "operation": operation, "characters": 0,
                      "startedAt": started, "firstOutputAt": None, "lastOutputAt": None, "completedAt": None}
        if public_response is True:
            self.model.update(responseText='', responseTruncated=False)
        self._model_calls[instance] = {"model": self.model, "receiving": None}
        self._state.start_call(self.model)
        return instance

    @_locked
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
        self._state.update_call(model)

    @_locked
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
        self._state.update_call(self.model)

    @_locked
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
        self._state.update_call(model, finished=True, failed=failed)

    def safe_finish_model(self, instance, failed=False):
        try:
            self.finish_model(instance, failed=failed)
        except Exception:
            pass

    @_locked
    def model_summary(self, instance, summary):
        if not self.alive() or not self.model or self.model['instance'] != instance:
            return False
        return self._state.set_summary(instance, self.model['operation'], summary)

    @_locked
    def incomplete(self):
        """Transport confidence only; never changes the owning job or child facts."""
        self._state.incomplete()

    @_locked
    def activity(self):
        if self.alive():
            self._state.changed()

    @_locked
    def limit_journal(self):
        self._state.limit_journal()

    @_locked
    def close_state(self):
        # Owner shutdown/cancellation is not a fabricated success or failure of
        # any child call. Keep the known starts and disclose unavailable ends.
        if self._state.active or self._model_calls:
            self._state.incomplete()

    @_locked
    def state_snapshot(self, journal_limited=False):
        return self._state.snapshot(journal_limited)

    @_locked
    def snapshot(self):
        return {"model": copy.deepcopy(self.model)}
