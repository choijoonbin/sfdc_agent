"""Bounded current observations, independent of the optional technical journal.

The caller holds its execution-context RLock. No method here owns work, retries,
authorization or result validation. Numbered producer IDs retain exact duplicate
fencing without retaining every finished step for the attempt's entire lifetime.
"""

from collections import OrderedDict
import copy
import re

MAX_ACTIVE_STEPS = 256
MAX_RECENT_STEPS = 96
MAX_CALLS = 32
MAX_OPAQUE_IDS = 512
MAX_SERIAL_GAP = 2048
MAX_SAFE_INTEGER = 9_007_199_254_740_991
_NUMBERED = re.compile(r'(agent|runner):([1-9][0-9]{0,15})')
_STAGE = {'prepare-source': 'prepare', 'prepare-library': 'prepare', 'restore-analysis': 'prepare',
          'analyze-source': 'analyze', 'checkpoint-output': 'analyze', 'generate-source': 'generate', 'repair-source': 'repair',
          'validate-output': 'validate', 'save-output': 'save', 'persist-result': 'register'}
_AI_STEPS = {'prepare-ai', 'authenticate-ai', 'await-ai', 'receive-ai', 'validate-ai'}
_OPERATION = {'screen.generate': 'generate', 'story.generate': 'generate', 'screen.repair': 'repair',
              **dict.fromkeys(('screen.review-plan', 'screen.analyze.local', 'screen.analyze', 'screen.metadata',
                               'screen.capture', 'screen.discovery', 'screen.plan', 'screen.plan.repair',
                               'story.classification', 'story.analysis'), 'analyze')}
_REQUEST = {'await-ai': 'waiting', 'receive-ai': 'receiving', 'validate-ai': 'checking'}
_FACT_PATH = re.compile(r'(?:title|mappings/\d+/label|issues/\d+/message|spec/\d+/(?:items/\d+/requirement|gaps/\d+/reason)|scenarios/\d+/title|unresolved/\d+/(?:reason|message))')
_FACT_LABELS = {'화면명', '구성 요소', '확인 필요 사항', '분석한 요구사항', '시나리오'}
_FILE = re.compile(r'[a-zA-Z][a-zA-Z0-9_-]{0,120}\.(html|css|js)')
_FILE_TYPES = {'html': ('화면 구성', 'HTML'), 'css': ('화면 스타일', 'CSS'), 'js': ('사용자 동작', 'JavaScript')}


class SemanticObservations:
    def __init__(self, clock):
        self.clock = clock
        self.revision = 0
        self.observed_at = max(1, int(clock()))
        self.partial = False
        self.journal_limited = False
        self.stages = OrderedDict()
        self.steps = OrderedDict()
        self.active = {}
        self.calls = OrderedDict()
        self.summary = None
        self._floor = {'agent': 0, 'runner': 0}
        self._pending = {'agent': set(), 'runner': set()}
        self._opaque = set()

    def changed(self, at=0):
        self.revision += 1
        self.observed_at = max(self.observed_at, int(self.clock()), at, 1)
        return self.observed_at

    def incomplete(self):
        if not self.partial:
            self.partial = True
            self.changed()

    def limit_journal(self):
        if not self.journal_limited:
            self.journal_limited = True
            self.changed()

    def _seen(self, instance, *, remember=False):
        match = _NUMBERED.fullmatch(instance)
        if match:
            prefix, value = match[1], int(match[2])
            floor, pending = self._floor[prefix], self._pending[prefix]
            if value <= floor or value in pending:
                return True
            if value > MAX_SAFE_INTEGER or value - floor > MAX_SERIAL_GAP:
                self.incomplete()
                return None
            if remember:
                pending.add(value)
                while floor + 1 in pending:
                    floor += 1
                    pending.remove(floor)
                self._floor[prefix] = floor
            return False
        if instance in self._opaque:
            return True
        if len(self._opaque) >= MAX_OPAQUE_IDS:
            self.incomplete()
            return None
        if remember:
            self._opaque.add(instance)
        return False

    def issued_but_unobserved(self, instance):
        # An internal producer consumed this serial without publishing a valid
        # step. Do not let that intentional gap freeze later valid serials.
        self._seen(instance, remember=True)

    def step(self, step, state, instance, operation):
        """Return (accepted, changed); old duplicate callbacks are bounded no-ops."""
        previous = self.steps.get(instance)
        identity = (step, operation)
        if previous:
            if previous[:2] != identity:
                return False, False
            if previous[2] == state:
                return True, False
            if previous[2] != 'started' or state in {'started', 'skipped'}:
                return False, False
        else:
            seen = self._seen(instance)
            if seen is not False:
                return seen is True, False
            if state not in {'started', 'skipped'}:
                self.incomplete()
                return False, False
            if state == 'started' and len(self.active) >= MAX_ACTIVE_STEPS:
                self.incomplete()
                # This issued identity was rejected explicitly, not left as a
                # permanent hole in the canonical producer's serial watermark.
                self._seen(instance, remember=True)
                return False, False
            self._seen(instance, remember=True)
        key = _STAGE.get(step) or (_OPERATION.get(operation) if step in _AI_STEPS else None)
        if key is None:
            self.incomplete()
        now = self.changed()
        group = self.stages.setdefault(key, {'key': key, 'total': 0, 'active': 0, 'completed': 0,
            'failed': 0, 'skipped': 0, 'startedAt': None, 'updatedAt': now,
            'requests': {'started': 0, 'waiting': 0, 'receiving': 0, 'checking': 0}}) if key else None
        request = None
        if group:
            group['updatedAt'] = now
            if previous is None:
                group['total'] += 1
                group['active' if state == 'started' else 'skipped'] += 1
                if state == 'started':
                    group['startedAt'] = min(group['startedAt'] or now, now)
                    if step == 'await-ai':
                        group['requests']['started'] += 1
                    if step in _REQUEST:
                        if sum(group['requests'][name] for name in ('waiting', 'receiving', 'checking')) < group['requests']['started']:
                            request = _REQUEST[step]
                            group['requests'][request] += 1
                        else:
                            # E.g. a model call could not be tracked at the call
                            # bound, but its later protocol check was observed.
                            self.incomplete()
            else:
                group['active'] -= 1
                group[state] += 1
                previous_request = self.active.get(instance, {}).get('request')
                if previous_request:
                    group['requests'][previous_request] -= 1
        self.steps[instance] = (*identity, state)
        if state == 'started':
            self.active[instance] = {'stage': key, 'request': request}
        else:
            self.active.pop(instance, None)
            self.steps.move_to_end(instance)
            finished = [key for key, value in self.steps.items() if value[2] != 'started']
            for key in finished[:-MAX_RECENT_STEPS]:
                del self.steps[key]
        return True, True

    def call_available(self):
        if sum(call['state'] in {'waiting', 'receiving'} for call in self.calls.values()) >= MAX_CALLS:
            self.incomplete()
            return False
        return True

    def start_call(self, model):
        while len(self.calls) >= MAX_CALLS:
            retired = next((key for key, call in self.calls.items() if call['state'] in {'completed', 'failed'}), None)
            if retired is None:
                self.incomplete()
                return False
            del self.calls[retired]
        self.calls[model['instance']] = {key: model[key] for key in (
            'instance', 'operation', 'startedAt', 'firstOutputAt', 'lastOutputAt', 'characters')}
        self.calls[model['instance']].update(state='waiting', finishedAt=None)
        self.summary = None
        self.changed(model['startedAt'])
        return True

    def update_call(self, model, *, finished=False, failed=False):
        call = self.calls.get(model['instance'])
        if call is None:
            self.incomplete()
            return
        call.update({key: model[key] for key in ('firstOutputAt', 'lastOutputAt', 'characters')})
        call['state'] = 'failed' if failed else 'completed' if finished else 'receiving' if model['firstOutputAt'] else 'waiting'
        if finished:
            call['finishedAt'] = max(int(self.clock()), model['lastOutputAt'] or model['startedAt'])
            self.calls.move_to_end(model['instance'])
        self.changed(max(call['lastOutputAt'] or call['startedAt'], call['finishedAt'] or 0))

    def clear_summary(self):
        if self.summary is not None:
            self.summary = None
            self.changed()

    def set_summary(self, instance, operation, value):
        summary = bounded_summary(instance, operation, value)
        if summary is None:
            return False
        if summary != self.summary:
            self.summary = summary
            self.changed()
        return True

    def snapshot(self, journal_limited=False):
        return {'schemaVersion': 1, 'revision': self.revision, 'observedAt': self.observed_at,
                'coverage': 'partial' if self.partial else 'complete',
                'journalLimited': self.journal_limited or journal_limited,
                'stages': copy.deepcopy(list(self.stages.values())),
                'calls': copy.deepcopy(list(self.calls.values())), 'summary': copy.deepcopy(self.summary)}


def _text(value, limit):
    return (isinstance(value, str) and len(value) <= limit
            and all((ord(char) >= 32 or char in '\n\t') and not 127 <= ord(char) <= 159
                    and not 0xD800 <= ord(char) <= 0xDFFF for char in value))


def bounded_summary(instance, operation, value):
    if (not isinstance(value, dict) or set(value) not in ({'facts', 'files', 'omitted', 'partial'},
            {'instance', 'operation', 'facts', 'files', 'omitted', 'partial'})
            or value.get('instance', instance) != instance or value.get('operation', operation) != operation
            or not isinstance(value['facts'], list) or len(value['facts']) > 8
            or not isinstance(value['files'], list) or len(value['files']) > 6
            or type(value['omitted']) is not int or not 0 <= value['omitted'] <= MAX_SAFE_INTEGER
            or type(value['partial']) is not bool):
        return None
    facts, files = value['facts'], value['files']
    keys = set()
    for fact in facts:
        if (not isinstance(fact, dict) or set(fact) != {'key', 'label', 'text', 'clipped'}
                or not _text(fact['key'], 160) or not _FACT_PATH.fullmatch(fact['key'])
                or fact['key'] in keys or not _text(fact['label'], 32) or fact['label'] not in _FACT_LABELS or not _text(fact['text'], 360)
                or type(fact['clipped']) is not bool):
            return None
        keys.add(fact['key'])
    keys = set()
    for file in files:
        if not isinstance(file, dict) or set(file) != {'key', 'name', 'title', 'format', 'complete'}:
            return None
        name = file['name']
        if not _text(name, 128):
            return None
        match = _FILE.fullmatch(name)
        extension = match[1] if match else name if name in _FILE_TYPES else None
        if extension is None or not _text(file['key'], 160) or file['key'] not in {name, 'files/' + name} or file['key'] in keys:
            return None
        if (file['title'], file['format']) != _FILE_TYPES[extension] or type(file['complete']) is not bool:
            return None
        keys.add(file['key'])
    return {'instance': instance, 'operation': operation, 'facts': copy.deepcopy(facts),
            'files': copy.deepcopy(files), 'omitted': value['omitted'], 'partial': value['partial']}
