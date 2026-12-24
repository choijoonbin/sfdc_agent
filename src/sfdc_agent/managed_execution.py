"""Execute a Spring-owned conversion attempt without carrying its service credentials downstream."""

import asyncio
import base64
import os
from pathlib import Path
import re
import shutil
import tempfile
from time import time
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from .execution_diagnostics import WorkerExecutionFailure, safe_diagnostic

from .managed_prompts import execution_prompts, runner_token
from .local_process_ai import interpreter
from .managed_execution_progress import execution_mode, execution_progress
from .managed_figma_connections import FigmaConnectionProof, arguments as figma_arguments
from .managed_figma_scope import remote_figma_environment, require_figma_scope
from .analysis_source_blob import story_geometry_blobs
from .config import engine_root
from .managed_analysis_output import output_directory, verify as verify_analysis_output
from .kiro_readiness import AUTH_ERROR_CODES
from .managed_object_storage import ManagedObjectStorage, storage_io
from .screen_prompt_context import SCREEN_PROMPT_CONTEXT_CAPABILITY_VERSION
from .screen_analysis_contract import validate_checkpoint as validate_screen_checkpoint
from .execution_observations import observation_span

from .strict_json import decode_json as _decode_json, encode_json as _encode_json

# Compatibility exports remain here; internal consumers import the shared modules.
from .managed_contracts import (
    AnalysisView, ArchiveSelection, ExecutionArtifact, ExecutionRequest, ExecutionResult,
    SourceDiscoveryRequest, CHECKPOINT_BYTES as _CHECKPOINT_BYTES,
)
from .managed_http import (
    authorize_request as _authorize, parse_request as _parse_managed_request,
    runner_configuration as _runner_configuration, wait_for_disconnect as _wait_for_disconnect,
)
from .managed_runtime import (
    IncompleteExecution, WORKER_SLOTS as _WORKER_SLOTS, OUTPUT_BYTES as _OUTPUT_BYTES,
    run_process as _run_process, read_output as _read_output, write_input as _write_input,
    stop_process as _stop_process, finish_owned_cleanup as _finish_owned_cleanup,
    cancel_request_tasks as _cancel_request_tasks,
)

router = APIRouter(prefix="/internal/v1", include_in_schema=False)

_REQUEST_BYTES = 16 * 1024 * 1024
_SUMMARY_BYTES = 256 * 1024
_ARTIFACT_BYTES = 8 * 1024 * 1024
_ARTIFACT_PART = re.compile(r'^[^./\\:<>|?*\x00-\x1f\x7f][^/\\:<>|?*\x00-\x1f\x7f]*$')


async def _parse_request(request: Request, model=ExecutionRequest):
    return await _parse_managed_request(request, model, max_bytes=_REQUEST_BYTES)


def _execution_budget(payload: ExecutionRequest, physical: int, *, started_at=None) -> float:
    if payload.timeoutSeconds > physical:
        raise HTTPException(409, "LIMIT_MISMATCH")
    remaining = payload.deadlineEpochSeconds - (time() if started_at is None else started_at)
    if remaining <= 0:
        raise HTTPException(410, "EXECUTION_DEADLINE_EXPIRED")
    if remaining > payload.timeoutSeconds + 30:
        raise HTTPException(422, "EXECUTION_DEADLINE_INVALID")
    return min(payload.timeoutSeconds, remaining)


def _check_kiro_configuration(request: Request, payload: ExecutionRequest) -> None:
    if payload.engine != "KIRO":
        return
    origin = os.environ.get("SFDC_MANAGED_AGENT_ORIGIN", "")
    server = request.scope.get("server")
    local_port = server[1] if server else None
    if not local_port or origin != f"http://127.0.0.1:{local_port}":
        raise HTTPException(503, "Managed Kiro runtime is unavailable.")
    if execution_mode(payload) == 'headless':
        from .kiro_headless import SessionError, read_key
        try:
            read_key()
        except SessionError as error:
            if error.code in AUTH_ERROR_CODES:
                raise HTTPException(502, error.code) from None
            raise


def _check_component_library_configuration(payload: ExecutionRequest) -> None:
    # Null is only the established pre-integration transport representation.
    # Spring classifies new commands explicitly; the Node selected-release guard
    # also fences any unversioned request before model work.
    screen_ai = payload.kind == 'SCREEN' and payload.engine == 'KIRO'
    story_contract = payload.storyContractVersion is not None or payload.storyReview is not None
    if payload.componentLibrary is None and payload.sourceAcquisition is None and not screen_ai and not story_contract:
        return
    try:
        path = engine_root() / 'nextbss/engine/managed-runtime-capabilities.json'
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 8192:
            raise ValueError
        capabilities = _decode_json(path.read_bytes())
        if capabilities.get('schemaVersion') != 1 or not isinstance(capabilities.get('generationFamilies'), list):
            raise ValueError
        supported = payload.componentLibrary is None or any(item == {'family': payload.componentLibrary.family,
                                 'libraryVersion': payload.componentLibrary.libraryVersion}
                        for item in capabilities['generationFamilies'])
        if screen_ai:
            supported = supported and type(capabilities.get('screenPromptContextEncodingVersion')) is int \
                and capabilities['screenPromptContextEncodingVersion'] == SCREEN_PROMPT_CONTEXT_CAPABILITY_VERSION
        if story_contract:
            # An older engine would leave the fields out without a word and answer in the older way.
            versions = capabilities.get('storyContractVersions')
            supported = supported and isinstance(versions, list) and any(type(version) is int and version == 2 for version in versions)
        if payload.sourceAcquisition is not None:
            supported = supported and capabilities.get('sourceAcquisitionVersion') == 1 and (
                payload.sourceAcquisition in capabilities.get('sourceAcquisitions', []))
        if payload._screen_contract is not None:
            supported = supported and capabilities.get('screenAnalysisContractVersion') == 1
            if payload._screen_contract.get('logicalScope') is not None:
                supported = supported and capabilities.get('logicalScopeContractVersion') == 1
                versions = capabilities.get('deploymentManifestVersions')
                supported = supported and isinstance(versions, list) and any(type(version) is int and version == 3 for version in versions)
    except (OSError, ValueError, TypeError, AttributeError):
        raise HTTPException(503, 'RUNTIME_CAPABILITIES_UNAVAILABLE') from None
    if not supported:
        raise HTTPException(409, 'RELEASE_RUNTIME_INCOMPATIBLE')


def _parse_result(output: bytes, operation: str) -> ExecutionResult:
    try:
        return _validate_result(output, operation)
    except (IncompleteExecution, ValueError, TypeError, KeyError, RecursionError):
        # A zero exit code does not certify the worker's output contract. Reuse
        # the content-free failure protocol; never forward output or exceptions.
        raise WorkerExecutionFailure({"schemaVersion": 1, "code": "EXECUTION_OUTPUT_INVALID",
                                      "stage": "output-validation"}) from None


def _validate_result(output: bytes, operation: str) -> ExecutionResult:
    result = ExecutionResult.model_validate(_decode_json(output))
    if result.summary is not None and len(_encode_json(result.summary)) > _SUMMARY_BYTES:
        raise IncompleteExecution
    if not result.title.strip():
        raise IncompleteExecution
    if operation == "ANALYZE":
        if result.status != "REVIEW_REQUIRED" or result.artifacts or not result.summary or not result.checkpoint or result.analysisView is None:
            raise IncompleteExecution
        if len(_encode_json(result.checkpoint)) > _CHECKPOINT_BYTES:
            raise IncompleteExecution
        return result
    if result.status != "COMPLETED" or not result.artifacts or result.checkpoint is not None or result.analysisView is not None:
        raise IncompleteExecution
    names = set()
    total = 0
    for artifact in result.artifacts:
        name = artifact.name.casefold()
        parts = artifact.name.split("/")
        if name in names or any(not _ARTIFACT_PART.fullmatch(part) or part != part.strip() or part.endswith(".")
                                for part in parts):
            raise IncompleteExecution
        names.add(name)
        content = base64.b64decode(artifact.base64, validate=True)
        total += len(content)
        empty_css = artifact.mediaType == "application/octet-stream" and artifact.name.endswith(".css")
        if (not content and not empty_css) or total > _ARTIFACT_BYTES:
            raise IncompleteExecution
    return result


def _requires_remote_figma(payload: ExecutionRequest) -> bool:
    if payload.operation=='GENERATE' and payload.kind=='SCREEN' and payload._screen_contract is not None:
        return False
    return (payload.sourceAcquisition != 'MCP_ONLY' and urlsplit(payload.sourceReference).scheme.lower() == 'https'
            and (payload.sourceAcquisition in {'REST_FIRST','REST_ONLY'} or not payload.archive))


def _local_analysis(payload: ExecutionRequest, storage: ManagedObjectStorage | None) -> bool:
    return (storage is None and os.environ.get('SFDC_STORAGE_PROVIDER', 'local') == 'local'
            and os.environ.get('SFDC_AGENT_SERVER_MODE') != '1'
            and payload.operation == 'ANALYZE' and payload.engine == 'NOVA'
            and payload.kind in ('SCREEN', 'STORY') and payload.sourceAcquisition == 'LOCAL_FILE'
            and payload.inputMode == 'SOURCE' and payload.archive is not None
            and urlsplit(payload.sourceReference).scheme == 'figma-local')


def _local_process_environment(payload: ExecutionRequest, storage: ManagedObjectStorage | None) -> dict[str, str]:
    """Read the local operator setting only for an explicit archive analysis.

    A generation job consumes its sealed checkpoint. Do not reopen a mutable
    profile or expose a host path to other workers, remote requests or S3.
    """
    if not _local_analysis(payload, storage):
        return {}
    key = 'SFDC_PROCESS_PROFILE_ROOT'
    configured = os.environ.get(key)
    if not configured:
        return {}
    root = Path(configured)
    try:
        if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(503, 'EXECUTION_PROCESS_PROFILE_ROOT_INVALID') from None
    return {key: str(root)}


async def _execute(payload: ExecutionRequest) -> ExecutionResult:
    provider_environment = remote_figma_environment(payload.executionScope, **figma_arguments(payload, "EXECUTION")) if _requires_remote_figma(payload) else {}
    binary, runner, physical = _runner_configuration()
    started_at = time()
    timeout = _execution_budget(payload, physical, started_at=started_at)
    directory = None
    keep = False
    context = None
    try:
        storage = ManagedObjectStorage.configured()
        async with asyncio.timeout(timeout):
            with execution_prompts(payload.promptBundle) as traces, tempfile.TemporaryDirectory(prefix="sfdc-execution-") as scratch:
                encoded = _encode_json(payload.model_dump(mode="json", exclude_none=True, exclude={"figmaConnection"}))
                async with execution_progress(payload, runner_token(), timeout) as context:
                    environment = dict(provider_environment)
                    environment.update(_local_process_environment(payload, storage))
                    if storage:
                        private_sources = Path(scratch).resolve(strict=True) / 'screen-sources'
                        private_sources.mkdir(mode=0o700)
                        environment['SFDC_SCREEN_SOURCE_BLOB_ROOT'] = str(private_sources)
                        saved_source=payload.operation=='GENERATE' and payload.kind=='SCREEN' and payload._screen_contract is not None
                        with observation_span(context, 'prepare-source'):
                            environment.update(await storage_io(storage.prepare, scratch, archive=None if saved_source else payload.archive,
                                release_id=payload.designReleaseId, manifest_sha=payload.designManifestSha256,
                                deadline=payload.deadlineEpochSeconds))
                        saved_blobs = payload._story_geometry_blobs
                        if saved_source and 'sourceBlob' in payload._screen_contract:
                            saved_blobs = (payload._screen_contract['sourceBlob'],)
                        for blob in saved_blobs:
                            try:
                                with observation_span(context, 'restore-analysis'):
                                    await storage_io(storage.materialize_screen_source, private_sources, blob, payload.deadlineEpochSeconds)
                            except TimeoutError:
                                raise
                            except (OSError, ValueError):
                                raise WorkerExecutionFailure({"schemaVersion": 1, "code": "SOURCE_ACQUISITION_ARTIFACT_UNAVAILABLE",
                                                              "stage": "source-preparation"}) from None
                    if payload.engine == 'KIRO':
                        environment['SFDC_MANAGED_KIRO_MODE'] = context.mode
                    if payload.operation == 'ANALYZE':
                        if storage:
                            ingress = Path(scratch).resolve(strict=True) / 'ingress'
                            ingress.mkdir(mode=0o700)
                            directory = output_directory(payload, root=ingress)
                        else:
                            directory = output_directory(payload)
                        environment['SFDC_ANALYSIS_OUTPUT'] = str(directory)
                        if payload.kind == 'STORY':
                            environment['SFDC_STORY_ANALYSIS_DEADLINE_MS'] = str(int((started_at + timeout) * 1000))
                    context.expect_runner()
                    try:
                        local_ai = _local_analysis(payload, storage) and os.environ.get('SFDC_PROCESS_AI_ENABLED') == '1'
                        async with interpreter(local_ai, started_at + timeout - min(4, timeout / 10)) as connection:
                            environment.update(connection)
                            output = await _run_process(binary, runner, scratch, timeout, encoded, environment)
                    finally:
                        context.finish_runner()
                    context.phase('validating')
                    with observation_span(context, 'validate-output'):
                        result = _parse_result(output, payload.operation)
                    if directory:
                        analysis_runtime_root = engine_root().resolve(strict=True)
                        try:
                            with observation_span(context, 'validate-output'):
                                verify_analysis_output(directory, payload, result, analysis_runtime_root)
                                analysis_blobs = story_geometry_blobs(payload, result.checkpoint)
                        except ValueError:
                            # Export/checkpoint validation is the same bounded
                            # output contract as stdout parsing. Storage publish
                            # remains a separate failure boundary below.
                            raise WorkerExecutionFailure({"schemaVersion": 1, "code": "EXECUTION_OUTPUT_INVALID",
                                                          "stage": "output-validation"}) from None
                        if storage:
                            context.phase('saving')
                            if payload.kind == 'SCREEN':
                                contract = validate_screen_checkpoint(payload, result.checkpoint)
                                analysis_blobs = (contract['sourceBlob'],) if contract and 'sourceBlob' in contract else ()
                            for blob in analysis_blobs:
                                try:
                                    with observation_span(context, 'save-output'):
                                        await storage_io(storage.publish_screen_source, private_sources, blob, payload.deadlineEpochSeconds)
                                except TimeoutError:
                                    raise
                                except (OSError, ValueError):
                                    raise WorkerExecutionFailure({"schemaVersion": 1, "code": "SOURCE_ACQUISITION_PERSIST_FAILED",
                                                                  "stage": "source-preparation"}) from None
                            with observation_span(context, 'save-output'):
                                await storage_io(storage.publish_output, directory,
                                    f'analysis/{payload.jobId}/{payload.attempt}', 'manifest.json',
                                    result.analysisView.manifestSha256, analysis=True, deadline=payload.deadlineEpochSeconds)
                if time() >= payload.deadlineEpochSeconds:
                    raise TimeoutError
                if _requires_remote_figma(payload):
                    require_figma_scope(payload.executionScope, **figma_arguments(payload, "EXECUTION"))
                keep = True
                return result.model_copy(update={"promptTraces": traces or None})
    except TimeoutError:
        raise HTTPException(504, "Managed execution timed out.") from None
    except WorkerExecutionFailure as failure:
        raise HTTPException(502, failure.diagnostic) from None
    except (IncompleteExecution, ValueError, OSError, RecursionError):
        if context is not None and context.provider_error in AUTH_ERROR_CODES:
            raise HTTPException(502, context.provider_error) from None
        raise HTTPException(502, "Managed execution did not return a usable result.") from None
    finally:
        if directory is not None and not keep:
            shutil.rmtree(directory, ignore_errors=True)


async def _discover_source(payload: SourceDiscoveryRequest):
    environment = remote_figma_environment(payload.executionScope, **figma_arguments(payload, "DISCOVERY")) if payload.sourceReference else {}
    binary, _, _ = _runner_configuration()
    runner = (engine_root() / "nextbss/server/managed-source-discovery.mjs").resolve(strict=True)
    encoded = _encode_json(payload.model_dump(mode="json", exclude_none=True, exclude={"figmaConnection"}))
    with tempfile.TemporaryDirectory(prefix="sfdc-source-discovery-") as scratch:
        deadline = time() + 90
        storage = ManagedObjectStorage.configured()
        if storage and payload.archive:
            environment.update(await storage_io(storage.prepare, scratch, archive=payload.archive, deadline=deadline))
        remaining = deadline - time() if storage else 90
        if remaining <= 0:
            raise TimeoutError
        output = await _run_process(binary, runner, scratch, remaining, encoded, environment)
    if payload.sourceReference:
        require_figma_scope(payload.executionScope, **figma_arguments(payload, "DISCOVERY"))
    response = _decode_json(output)
    if isinstance(response, dict) and response.get("code") == "FIGMA_TOKEN_REQUIRED":
        return JSONResponse({"code": "FIGMA_TOKEN_REQUIRED"}, status_code=503)
    if isinstance(response, dict) and response.get("code") in {"FIGMA_RATE_LIMITED", "FIGMA_RATE_LIMIT"}:
        return JSONResponse({"code": "FIGMA_RATE_LIMITED"}, status_code=429)
    if not isinstance(response, dict) or not isinstance(response.get("result"), dict):
        raise IncompleteExecution
    return response["result"]


@router.post("/source-discovery")
async def source_discovery(request: Request):
    _authorize(request)
    if not _WORKER_SLOTS.acquire(blocking=False):
        raise HTTPException(503, "Managed execution is busy.", headers={"Retry-After": "5"})
    tasks = ()
    try:
        payload = await _parse_request(request, SourceDiscoveryRequest)
        if payload.sourceReference:
            require_figma_scope(payload.executionScope, **figma_arguments(payload, "DISCOVERY"))
        execution = asyncio.create_task(_discover_source(payload))
        disconnect = asyncio.create_task(_wait_for_disconnect(request))
        tasks = (execution, disconnect)
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if execution.done():
            return execution.result()
        raise HTTPException(499, "Source discovery request disconnected.")
    except TimeoutError:
        raise HTTPException(504, "Source discovery timed out.") from None
    except (IncompleteExecution, ValueError, OSError, RecursionError):
        raise HTTPException(422, "The Figma archive could not be inspected.") from None
    finally:
        try:
            await _finish_owned_cleanup(_cancel_request_tasks(tasks))
        finally:
            _WORKER_SLOTS.release()


@router.post("/executions", response_model=ExecutionResult, response_model_exclude_none=True)
async def execute(request: Request) -> ExecutionResult:
    _authorize(request)
    if not _WORKER_SLOTS.acquire(blocking=False):
        return JSONResponse({'code': 'EXECUTION_BUSY'}, status_code=503, headers={'Retry-After': '5'})
    tasks = ()
    try:
        payload = await _parse_request(request)
        if _requires_remote_figma(payload):
            require_figma_scope(payload.executionScope, **figma_arguments(payload, "EXECUTION"))
        _execution_budget(payload, _runner_configuration()[2])
        _check_component_library_configuration(payload)
        _check_kiro_configuration(request, payload)
        execution = asyncio.create_task(_execute(payload))
        disconnect = asyncio.create_task(_wait_for_disconnect(request))
        tasks = (execution, disconnect)
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if execution.done():
            if execution.cancelled():
                raise HTTPException(499, 'EXECUTION_CANCELLED')
            return execution.result()
        raise HTTPException(499, "Managed execution request disconnected.")
    except HTTPException as failure:
        if failure.status_code == 502 and safe_diagnostic(failure.detail) is not None:
            return JSONResponse(failure.detail, status_code=502)
        if isinstance(failure.detail, str) and (failure.detail.startswith('EXECUTION_') or failure.detail in AUTH_ERROR_CODES | {'LIMIT_MISMATCH', 'RELEASE_RUNTIME_INCOMPATIBLE', 'RUNTIME_CAPABILITIES_UNAVAILABLE'}):
            return JSONResponse({'code': failure.detail}, status_code=failure.status_code, headers=failure.headers)
        raise
    finally:
        try:
            await _finish_owned_cleanup(_cancel_request_tasks(tasks))
        finally:
            _WORKER_SLOTS.release()
