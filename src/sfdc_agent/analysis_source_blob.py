"""Scope-bound references into the private immutable analysis blob store."""

import base64
from hashlib import sha256
import re
from urllib.parse import parse_qs, urlsplit

from .strict_json import loads

MAX_SOURCE_BLOB_BYTES = 18 * 1024 * 1024
MAX_STORY_CAPTURE_BLOBS = 4
_HASH = re.compile(r'[a-f0-9]{64}')
_FIGMA_FILE = re.compile(r'/(?:design|file)/([A-Za-z0-9]{1,160})(?:/|$)')
_REVISION = re.compile(r'[A-Za-z0-9_-]{1,160}')


def is_scoped_source_blob(blob, scope):
    return (isinstance(blob, dict)
            and set(blob) == {'schemaVersion', 'tenantId', 'workspaceId', 'sha256', 'sizeBytes'}
            and type(blob['schemaVersion']) is int and blob['schemaVersion'] == 1
            and blob['tenantId'] == str(scope.tenantId) and blob['workspaceId'] == str(scope.workspaceId)
            and isinstance(blob['sha256'], str) and _HASH.fullmatch(blob['sha256']) is not None
            and type(blob['sizeBytes']) is int and 0 < blob['sizeBytes'] <= MAX_SOURCE_BLOB_BYTES
            and blob['sizeBytes'] % 4 == 0)


def story_geometry_blobs(payload, checkpoint):
    """Validate the exact private checkpoint before authorizing storage I/O.

    Geometry content and scene bindings are Node's responsibility. A historical
    Story without a descriptor has no private geometry transfer.
    """
    if payload.kind != 'STORY' or not isinstance(checkpoint, dict) or not isinstance(checkpoint.get('bytes'), str):
        return ()
    encoded = checkpoint['bytes']
    try:
        raw = base64.b64decode(encoded, validate=True)
        document = loads(raw.decode('utf-8'))
    except (UnicodeError, ValueError, RecursionError):
        return ()
    if not isinstance(document, dict) or 'storyGeometry' not in document:
        return ()
    geometry = document['storyGeometry']
    if (not isinstance(geometry, dict) or set(geometry) not in (
            {'schemaVersion', 'blob'}, {'schemaVersion', 'blob', 'captureBlobs'})
            or type(geometry['schemaVersion']) is not int or geometry['schemaVersion'] != 1):
        raise ValueError('STORY_GEOMETRY_CHECKPOINT_INVALID')
    captures = geometry.get('captureBlobs', [])
    # A reviewed board can carry two pinned scrim captures and one detached-vector capture.
    if not isinstance(captures, list) or len(captures) > MAX_STORY_CAPTURE_BLOBS:
        raise ValueError('STORY_GEOMETRY_CHECKPOINT_INVALID')
    blobs = (geometry['blob'], *captures)
    url = urlsplit(payload.sourceReference)
    file_match = _FIGMA_FILE.match(url.path)
    source = document.get('source')
    standard = document.get('standard')
    compact = (set(document) == {'id', 'source', 'storyGeometry', 'storyCheckpoint'}
               and isinstance(document.get('storyCheckpoint'), dict))
    versions = parse_qs(url.query, keep_blank_values=True)
    requested_versions = [*versions.get('version-id', ()), *versions.get('version', ())]
    if (not all(is_scoped_source_blob(blob, payload.executionScope) for blob in blobs)
            or len({blob['sha256'] for blob in blobs}) != len(blobs)
            or base64.b64encode(raw).decode('ascii') != encoded
            or sha256(raw).hexdigest() != checkpoint.get('digest')
            or not isinstance(checkpoint.get('id'), str) or document.get('id') != checkpoint['id']
            or url.scheme != 'https' or url.hostname not in {'figma.com', 'www.figma.com'}
            or url.username is not None or url.password is not None or url.port not in (None, 443)
            or not file_match or not isinstance(source, dict) or source.get('local') is not False
            or source.get('fileKey') != file_match[1] or not isinstance(source.get('version'), str)
            or _REVISION.fullmatch(source['version']) is None or source['version'].startswith('local-')
            or len(requested_versions) > 1 or requested_versions and requested_versions[0] != source['version']
            or not compact and (not isinstance(standard, dict) or standard.get('releaseId') != payload.designReleaseId)):
        raise ValueError('STORY_GEOMETRY_CHECKPOINT_INVALID')
    return blobs
