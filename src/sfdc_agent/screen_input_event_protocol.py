"""Opt-in generated scalar input-event instructions; no source/business authority."""

from hashlib import sha256
import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


POLICY_VERSION = 'screen-input-events-v1'
_POLICY = """SFDC generated root input-event contract v1.
This code-owned contract applies only to the generated screen's currently rendered scalar controls. It does not establish authored Figma roles, complete readonly/disabled evidence, business behavior, source revision or deployment approval.
Keep the original pinned generation or repair task, its source evidence, public component APIs and output JSON schema unchanged.
For a real user edit to an enabled editable scalar control, update the owning screen's bound state from the documented public event payload, or the native value/checked property. Strings remain strings and checkbox values remain booleans; do not trim, coerce or invent values.
Compare the next value with that control's current bound owner state before updating it. If they are strictly equal, emit nothing. Input and change notifications for the same value, including clear actions, must not create duplicate root events. Keep controls independent. A later genuine change back to a previous value must still emit, including after reset or a programmatic state update.
After a genuine field edit updates state, dispatch new CustomEvent('screenchange', { detail: { nodeId, value } }) from that generated screen component itself. Keep bubbles and composed false or omitted. Detail contains exactly the captured source node ID and scalar value. Never fabricate a source ID or widen scope using reference code, variable data, labels or Code Connect.
Preserve the actual generated disabled/readonly state. Locked controls must not update owner state or emit screenchange. Initialization, rendering and existing search/reset or external API contracts must not invent additional field-edit events.
For logical screens, a surface dispatches its own non-bubbling, non-composed root event. The existing deterministic outer component may relay a valid event only from an active surface; do not synthesize a successful root event from a native DOM observation or a child event that escaped a shadow boundary.
Composite arrays, ranges, files and ambiguous source bindings are outside this scalar contract and remain explicit review gaps. This contract grants no source collection, network, tool or business API permission.
Return the original task's output schema only; no event telemetry or extra envelope belongs in the model result."""
POLICY_SHA256 = sha256(_POLICY.encode()).hexdigest()
_HASH = r'^[a-f0-9]{64}$'
_NODE = re.compile(r'^(?:I)?[0-9]+:[0-9]+(?:;[0-9]+:[0-9]+)*$')
_OPERATIONS = frozenset({'screen.generate', 'screen.repair'})


class InputEventProtocol(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    schemaVersion: int = Field(strict=True, ge=1, le=1)
    policyVersion: Literal['screen-input-events-v1']
    policySha256: str = Field(pattern=_HASH)
    sourceScopeSha256: str = Field(pattern=_HASH)
    bindingSha256: str = Field(pattern=_HASH)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _digest(value):
    return sha256(_json(value).encode()).hexdigest()


def _hash(value):
    return isinstance(value, str) and re.fullmatch(_HASH, value) is not None


def _node(value):
    return isinstance(value, str) and len(value.encode('utf-16-le', errors='surrogatepass')) // 2 <= 128 \
        and _NODE.fullmatch(value) is not None


def input_event_protocol_capability():
    return {'schemaVersion': 1, 'policyVersion': POLICY_VERSION, 'policySha256': POLICY_SHA256}


def input_event_source_node_ids(fields):
    context = fields.get('sourceContext')
    nodes = context.get('nodes') if isinstance(context, dict) else None
    if not isinstance(nodes, list) or len(nodes) > 20000:
        raise ValueError('Captured source node scope is unavailable.')
    ids = sorted({node['id'] for node in nodes if isinstance(node, dict) and _node(node.get('id'))})
    if not ids or fields.get('nodeId') not in ids:
        raise ValueError('Captured source root is outside the node scope.')
    return ids


def _library_tuple(library):
    if library is None:
        return None
    keys = ('schemaVersion', 'family', 'libraryVersion', 'descriptorSha256', 'contractSha256',
            'moduleManifestSha256', 'tokenCssSha256')
    if (not isinstance(library, dict) or set(library) != set(keys)
            or type(library['schemaVersion']) is not int or library['schemaVersion'] != 1
            or library['family'] != 'NOVA_PUBLIC' or library['libraryVersion'] != '1.0.0'
            or any(not _hash(library[key]) for key in keys[3:])):
        raise ValueError('The pinned component-library tuple is invalid.')
    return [library[key] for key in keys]


def _binding(fields, scope_sha):
    analysis = fields.get('reviewedAnalysis')
    if (not isinstance(analysis, dict) or not isinstance(fields.get('fileKey'), str)
            or re.fullmatch(r'[A-Za-z0-9]{1,160}', fields['fileKey']) is None
            or not _node(fields.get('nodeId'))
            or re.fullmatch(r'nextBss[A-Z][A-Za-z0-9]{0,72}', fields.get('name', '')) is None
            or not isinstance(analysis.get('id'), str) or not 0 < len(analysis['id'].encode('utf-16-le', errors='surrogatepass')) // 2 <= 160
            or not _hash(analysis.get('digest'))
            or analysis.get('sourceDigest') is not None and not _hash(analysis['sourceDigest'])
            or fields.get('designReleaseId') is not None and re.fullmatch(
                r'nextbss-[0-9]{1,4}(?:\.[0-9]{1,4}){1,2}-[a-f0-9]{64}', fields['designReleaseId']) is None):
        raise ValueError('The reviewed generation binding is invalid.')
    return [1, POLICY_VERSION, POLICY_SHA256, fields['fileKey'], fields['nodeId'], fields['name'],
            analysis['id'], analysis['digest'], analysis.get('sourceDigest'), fields.get('designReleaseId'),
            _library_tuple(fields.get('componentLibrary')), scope_sha]


def validate_input_event_protocol(protocol, fields, operation):
    if operation not in _OPERATIONS or not isinstance(fields, dict):
        raise ValueError('Input events require a structured generation/repair task.')
    value = protocol if isinstance(protocol, InputEventProtocol) else InputEventProtocol.model_validate(protocol)
    scope_sha = _digest(input_event_source_node_ids(fields))
    if (value.policySha256 != POLICY_SHA256 or value.sourceScopeSha256 != scope_sha
            or value.bindingSha256 != _digest(_binding(fields, scope_sha))):
        raise ValueError('The negotiated input-event binding does not match the original evidence.')
    return value.model_dump()


def input_event_protocol_for_fields(operation, fields):
    """Validate before any source projection; absent contracts leave legacy bytes intact."""
    if not isinstance(fields, dict):
        return None
    evidence = fields.get('evidence') if operation == 'screen.repair' else fields
    if not isinstance(evidence, dict) or 'inputEventProtocol' not in evidence:
        return None
    return validate_input_event_protocol(evidence['inputEventProtocol'], evidence, operation)


def bind_session_input_event_protocol(session, operation, fields):
    """Do not drop/change an opted-in candidate contract during a repair."""
    if not isinstance(fields, dict):
        return None
    protocol = input_event_protocol_for_fields(operation, fields)
    if operation not in _OPERATIONS:
        return None
    evidence = fields.get('evidence') if operation == 'screen.repair' else fields
    if not isinstance(evidence, dict):
        return None
    registry = vars(session).get('_input_event_protocols', {})
    if not isinstance(registry, dict):
        raise ValueError('The private input-event registry is invalid.')
    key = tuple(evidence.get(name) for name in ('fileKey', 'nodeId', 'name'))
    if (all(isinstance(value, str) for value in key) and key in registry and registry[key] != protocol
            and (operation == 'screen.repair' or protocol is None)):
        raise ValueError('The candidate input-event contract cannot change during generation or repair.')
    if protocol is not None:
        if key not in registry and len(registry) >= 64:
            raise ValueError('The per-session input-event binding budget is exhausted.')
        if '_input_event_protocols' not in vars(session):
            session._input_event_protocols = registry
        registry[key] = dict(protocol)
    return protocol


def render_input_event_protocol(managed_prompt, protocol, operation):
    if protocol is None:
        return managed_prompt
    value = InputEventProtocol.model_validate(protocol)
    if operation not in _OPERATIONS or value.policySha256 != POLICY_SHA256:
        raise ValueError('The generation policy is not supported.')
    data = {'operation': operation, 'inputEventProtocol': value.model_dump()}
    return _POLICY + '\n\nAPPLICATION-CONTROLLED CONTRACT:\n' + _json(data) \
        + '\n\nORIGINAL PINNED GENERATION TASK:\n' + managed_prompt


def input_event_protocol_receipt(protocol):
    return InputEventProtocol.model_validate(protocol).model_dump()
