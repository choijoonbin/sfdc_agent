"""Ephemeral headless execution context bound to one live Spring attempt."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import re
from threading import RLock
from time import monotonic, time
from urllib.parse import urlsplit, parse_qs
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .managed_http import authorize_request as _authorize
from .managed_prompts import managed_context_alive, require_managed_context
from .managed_figma_scope import require_figma_scope
from .managed_figma_connections import arguments as figma_arguments
from .strict_json import decode_json as _decode_json
from .execution_observations import ExecutionObservations, STEPS, STATES, INSTANCE

router = APIRouter(prefix='/internal/v1/executions', include_in_schema=False)
_CONTEXTS = {}
_TOKENS = {}
_LOCK = RLock()
_ATTEMPTS = {}
_HISTORY = {}
_RETAINED_ATTEMPTS = 256
MAX_ATTEMPT = 2147483647
_PHASES = {'starting', 'connecting', 'generating', 'analyzing', 'local-analyzing', 'preparing-ai', 'validating', 'saving'}


class ExecutionScope(BaseModel):
    model_config = ConfigDict(extra='forbid')
    tenantId: UUID
    workspaceId: UUID
    actorUserId: UUID | None = None


class Cancellation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    executionScope: ExecutionScope
    deadlineEpochSeconds: int = Field(strict=True, gt=0)


class ProgressRead(BaseModel):
    model_config = ConfigDict(extra='forbid')
    executionScope: ExecutionScope


class ObservationHealth(BaseModel):
    model_config = ConfigDict(extra='forbid')
    channel: Literal['runner']
    state: Literal['open', 'closed']
    partial: bool = Field(strict=True)


class StepObservation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    step: str = Field(min_length=1, max_length=40)
    state: str = Field(min_length=1, max_length=12)
    instance: str = Field(min_length=1, max_length=64)


def _scope(value):
    return (str(value.executionScope.tenantId), str(value.executionScope.workspaceId))


def _failure(code, status=409):
    return HTTPException(status, code)


def _prune_attempts():
    now = time()
    for key, value in list(_ATTEMPTS.items()):
        if value['deadline'] + 30 <= now and not any(entry.job_id == key for entry in _CONTEXTS.values()):
            _ATTEMPTS.pop(key, None)


def _attempt_stamp(job_id, attempt, scope, deadline, fingerprint=None, *, cancel=False):
    _prune_attempts()
    previous = _ATTEMPTS.get(job_id)
    if previous:
        if previous['scope'] != scope or previous['attempt'] > attempt:
            raise _failure('EXECUTION_ATTEMPT_CONFLICT')
        if previous['attempt'] == attempt:
            if previous['deadline'] != deadline:
                raise _failure('EXECUTION_ATTEMPT_CONFLICT')
            if cancel:
                previous['status'] = 'cancelled'
                return previous
            if previous['status'] == 'cancelled':
                raise _failure('EXECUTION_CANCELLED')
            if previous['fingerprint'] != fingerprint:
                raise _failure('EXECUTION_ATTEMPT_CONFLICT')
            raise _failure('EXECUTION_ALREADY_RUNNING' if previous['status'] == 'running' else 'EXECUTION_ALREADY_FINISHED')
    elif len(_ATTEMPTS) >= _RETAINED_ATTEMPTS:
        # This is not worker admission BUSY: never discard an acknowledged live cancellation.
        raise _failure('EXECUTION_STATE_UNAVAILABLE', 503)
    value = {'attempt': attempt, 'scope': scope, 'deadline': deadline, 'fingerprint': fingerprint,
             'status': 'cancelled' if cancel else 'running'}
    _ATTEMPTS[job_id] = value
    return value


def execution_mode(payload):
    return 'headless'


@dataclass(eq=False)
class ExecutionContext:
    job_id: str
    attempt: int
    token: str | None
    purpose: str
    mode: str
    file_key: str | None
    remote: bool
    expires: float
    task: asyncio.Task | None = None
    execution_scope: tuple | None = None
    sessions: set = field(default_factory=set)
    cleanup: asyncio.Task | None = None
    closed: bool = False
    provider_error: str | None = None
    view: dict = field(default_factory=lambda: {'status': 'running', 'phase': 'connecting'})
    actor_user_id: str | None = None
    node_id: str | None = None
    figma_authorization: dict = field(default_factory=dict)
    source_acquisition: str | None = None
    mcp_analysis_image_source: dict | None = None
    events: list = field(default_factory=list)
    sequence: int = 0
    journal_limited: bool = False
    runner_expected: bool = False
    runner_seen: bool = False
    runner_deadline: float | None = None

    def __post_init__(self):
        self.observations = ExecutionObservations(self.alive, self._append, lock=_LOCK)

    def alive(self):
        return not self.closed and self.expires > monotonic() and (not self.token or managed_context_alive(self.token))

    def bind(self, session):
        self.sessions.add(session)
        session.managed_execution_context = self

    def event(self, event):
        if not self.alive() or not isinstance(event, dict):
            return
        if event.get('type') == 'status':
            phase = event.get('stage')
            if phase in _PHASES and self.view['status'] == 'running':
                self.phase(phase)

    def phase(self, phase):
        with _LOCK:
            if self.alive() and phase in _PHASES and self.view.get('phase') != phase:
                self.view = {'status': 'running', 'phase': phase}
                self._append({'type': 'phase', 'phase': phase})

    def ai_message(self, text, operation):
        from .analysis_messages import OPERATIONS, public_text
        if self.alive() and operation in OPERATIONS and public_text(text):
            self._append({'type': 'ai-message', 'origin': 'AI', 'operation': operation, 'text': text})

    def _append(self, value):
        with _LOCK:
            if value.get('type') != 'step':
                self.observations.activity()
            if self.sequence >= 64 and not self.journal_limited:
                self.journal_limited = True
                self.observations.limit_journal()
            # The durable owner reserves 255/256 for actual result persistence.
            if self.sequence >= 240:
                return
            self.sequence += 1
            self.events.append({'sequence': self.sequence, 'at': int(time() * 1000), **value})
            self.events[:] = self.events[-64:]

    def expect_runner(self):
        with _LOCK:
            self.runner_expected = True
            self.runner_seen = False
            self.runner_deadline = monotonic() + 15

    def runner_health(self, state, partial):
        with _LOCK:
            if not self.runner_expected:
                return state == 'closed' and self.runner_seen
            if state == 'closed' and not self.runner_seen:
                return False
            self.runner_seen = True
            if partial:
                self.observations.incomplete()
            if state == 'closed':
                self.runner_expected = False
                self.runner_deadline = None
            else:
                self.runner_deadline = monotonic() + 15
            return True

    def finish_runner(self):
        with _LOCK:
            if self.runner_expected:
                # A clean child acknowledges close before returning its result.
                # Missing final confidence never changes that business result.
                self.observations.incomplete()
            self.runner_expected = False
            self.runner_deadline = None

    def snapshot(self):
        with _LOCK:
            if self.runner_expected and self.runner_deadline is not None and monotonic() >= self.runner_deadline:
                self.observations.incomplete()
            return {'schemaVersion': 3, 'jobId': self.job_id, 'attempt': self.attempt,
                    'phase': self.view.get('phase', 'connecting'), 'events': list(self.events),
                    'telemetry': self.observations.snapshot(),
                    'observation': self.observations.state_snapshot(self.journal_limited)}

    async def close(self):
        self.finish_runner()
        self.closed = True
        self.observations.close_state()
        self.mcp_analysis_image_source = None
        async def cleanup():
            await asyncio.gather(*(session.close() for session in self.sessions), return_exceptions=True)
            self.sessions.clear()
        if self.cleanup is None:
            self.cleanup = asyncio.create_task(cleanup())
        cancelled = False
        while not self.cleanup.done():
            try:
                await asyncio.shield(self.cleanup)
            except asyncio.CancelledError:
                cancelled = True
        self.cleanup.result()
        if cancelled:
            raise asyncio.CancelledError


@asynccontextmanager
async def execution_progress(payload, token, timeout):
    from hashlib import sha256
    import json
    source = urlsplit(payload.sourceReference)
    match = re.match(r'^/(?:design|file)/([A-Za-z0-9]{1,160})(?:/|$)', source.path)
    remote = bool(source.scheme == 'https' and source.hostname in {'figma.com', 'www.figma.com'} and source.port in {None, 443}
                  and match and (payload.archive is None or getattr(payload, 'sourceAcquisition', None) in {'REST_FIRST','REST_ONLY'})
                  and not (getattr(payload,'operation',None)=='GENERATE' and payload.kind=='SCREEN' and getattr(payload,'_screen_contract',None) is not None))
    file_key = match[1] if remote else None
    if remote and getattr(payload, 'sourceAcquisition', None) != 'MCP_ONLY':
        require_figma_scope(payload.executionScope, **figma_arguments(payload, "EXECUTION"))
    context = ExecutionContext(str(payload.jobId), payload.attempt, token, payload.kind.lower(),
                               execution_mode(payload) if payload.engine == 'KIRO' else 'nova',
                               file_key, remote, monotonic() + timeout, asyncio.current_task(), _scope(payload))
    context.figma_authorization = figma_arguments(payload, "EXECUTION")
    context.source_acquisition = getattr(payload,"sourceAcquisition",None)
    actor = getattr(payload.executionScope, 'actorUserId', None)
    context.actor_user_id = str(actor) if actor else None
    node = parse_qs(source.query).get('node-id', [None])[0]
    if isinstance(node, str):
        context.node_id = node.replace('-', ':')
    # A validated saved analysis may resolve a planning wrapper to its authored
    # render child. Keep the original URL and remote-authorization policy; only
    # the private checkpoint/source-evidence authority can select this identity.
    saved = getattr(payload, '_screen_contract', None)
    image_source = saved.get('planningImageSource') if isinstance(saved, dict) else None
    if payload.operation == 'GENERATE' and payload.kind == 'SCREEN' and image_source is not None:
        context.file_key = image_source['fileKey']
        context.node_id = image_source['nodeId']
    fingerprint = sha256(json.dumps(payload.model_dump(mode='json', exclude_none=True), sort_keys=True,
                                    ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    key = (context.job_id, context.attempt)
    with _LOCK:
        _attempt_stamp(context.job_id, context.attempt, _scope(payload), payload.deadlineEpochSeconds, fingerprint)
        previous = [entry for entry in _CONTEXTS.values() if entry.job_id == context.job_id]
        if any(entry.attempt >= context.attempt for entry in previous):
            raise HTTPException(409, 'Execution attempt is already running.')
        for entry in previous:
            entry.closed = True
            _CONTEXTS.pop((entry.job_id, entry.attempt), None)
        _CONTEXTS[key] = context
        if token:
            _TOKENS[token] = context
    try:
        await asyncio.gather(*(_retire(entry, context.task) for entry in previous))
        yield context
    finally:
        try:
            await context.close()
        finally:
            with _LOCK:
                for old_key, entry in list(_HISTORY.items()):
                    if entry['expires'] <= monotonic():
                        _HISTORY.pop(old_key, None)
                if len(_HISTORY) >= 256:
                    _HISTORY.pop(next(iter(_HISTORY)))
                _HISTORY[key] = {'expires': monotonic() + 300, 'scope': context.execution_scope,
                                 'actor': context.actor_user_id, 'snapshot': context.snapshot()}
                if _CONTEXTS.get(key) is context:
                    _CONTEXTS.pop(key, None)
                if _TOKENS.get(token) is context:
                    _TOKENS.pop(token, None)
                stamp = _ATTEMPTS.get(context.job_id)
                if stamp and stamp['attempt'] == context.attempt and stamp['status'] == 'running':
                    stamp['status'] = 'finished'


async def _retire(context, protected_task=None):
    context.closed = True
    if context.task and context.task not in (asyncio.current_task(), protected_task) and not context.task.done():
        context.task.cancel()
        await asyncio.gather(context.task, return_exceptions=True)
    await context.close()


@asynccontextmanager
async def execution_lifespan(app):
    try:
        yield
    finally:
        with _LOCK:
            active = list(_CONTEXTS.values())
        await asyncio.gather(*(_retire(entry, asyncio.current_task()) for entry in active), return_exceptions=True)


def managed_execution_context(request):
    token = require_managed_context(request)
    with _LOCK:
        context = _TOKENS.get(token)
    if context and not context.alive():
        raise HTTPException(403, 'The execution attempt ended.')
    return context


@router.post('/observation-health', status_code=204)
async def observe_health(request: Request):
    """The child capability reports confidence, never extends execution leases."""
    from .managed_http import parse_request
    context = managed_execution_context(request)
    if context is None or not context.alive():
        raise _failure('EXECUTION_PROGRESS_UNAVAILABLE', 403)
    value = await parse_request(request, ObservationHealth, max_bytes=256)
    if not context.runner_health(value.state, value.partial):
        raise _failure('EXECUTION_PROGRESS_INVALID', 422)


@router.post('/observations', status_code=204)
async def observe_step(request: Request):
    """Child capability can report bounded facts, never control its owning job."""
    from .managed_http import parse_request
    context = managed_execution_context(request)
    if context is None or not context.alive():
        raise _failure('EXECUTION_PROGRESS_UNAVAILABLE', 403)
    value = await parse_request(request, StepObservation, max_bytes=512)
    if (value.step not in STEPS or value.state not in STATES or not INSTANCE.fullmatch(value.instance)
            or not value.instance.startswith('runner:')):
        raise _failure('EXECUTION_PROGRESS_INVALID', 422)
    if not context.observations.observe(value.step, value.state, value.instance):
        raise _failure('EXECUTION_PROGRESS_INVALID', 422)


@router.post('/{job_id}/attempts/{attempt}/progress')
async def read_progress(request: Request, job_id: UUID, attempt: int):
    from .managed_http import parse_request
    _authorize(request)
    if not 1 <= attempt <= MAX_ATTEMPT:
        raise _failure('EXECUTION_ATTEMPT_INVALID', 422)
    value = await parse_request(request, ProgressRead, max_bytes=4096)
    actor = str(value.executionScope.actorUserId) if value.executionScope.actorUserId else None
    key = (str(job_id), attempt)
    with _LOCK:
        stamp = _ATTEMPTS.get(str(job_id))
        if stamp and (stamp['scope'] != _scope(value) or stamp['attempt'] != attempt):
            raise _failure('EXECUTION_ATTEMPT_CONFLICT')
        context = _CONTEXTS.get(key)
        if context and context.alive() and context.execution_scope == _scope(value) and context.actor_user_id == actor:
            return context.snapshot()
        entry = _HISTORY.get(key)
        if entry and entry['expires'] > monotonic() and entry['scope'] == _scope(value) and entry['actor'] == actor:
            return entry['snapshot']
    raise _failure('EXECUTION_PROGRESS_UNAVAILABLE', 404)


@router.post('/{job_id}/attempts/{attempt}/cancel', status_code=204)
async def cancel(request: Request, job_id: UUID, attempt: int):
    _authorize(request)
    if not 1 <= attempt <= MAX_ATTEMPT:
        raise _failure('EXECUTION_ATTEMPT_INVALID', 422)
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(body) + len(chunk) > 1024:
                    raise _failure('EXECUTION_CANCEL_TOO_LARGE', 413)
                body.extend(chunk)
        value = Cancellation.model_validate(_decode_json(body))
    except (ValueError, RecursionError):
        raise _failure('EXECUTION_CANCEL_INVALID', 422) from None
    except TimeoutError:
        raise _failure('EXECUTION_CANCEL_TIMED_OUT', 408) from None
    if value.deadlineEpochSeconds > time() + 3630:
        raise _failure('EXECUTION_DEADLINE_INVALID', 422)
    with _LOCK:
        current = [entry for entry in _CONTEXTS.values() if entry.job_id == str(job_id) and entry.attempt <= attempt]
        if value.deadlineEpochSeconds + 30 > time() or current:
            _attempt_stamp(str(job_id), attempt, _scope(value), value.deadlineEpochSeconds, cancel=True)
            for entry in current:
                entry.closed = True
    await asyncio.gather(*(_retire(entry, asyncio.current_task()) for entry in current))
