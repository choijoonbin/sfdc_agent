"""Private opt-in service for reviewed, versioned Screen experiments."""

import asyncio
import fcntl
import io
import logging
import os
import re
from pathlib import Path
from time import time
from urllib.parse import parse_qs, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel, ConfigDict

from .autonomous_conversion import (
    AutonomousConversion, Candidate, ConversionLimits, ConversionScope, ReviewAnswer, ReviewOption, ReviewQuestion,
)
from .langgraph_screen_tools import ScreenTools, save_json, plan_with_kiro, digest
from .managed_contracts import ExecutionRequest
from .managed_execution import _check_component_library_configuration, _check_kiro_configuration
from .managed_execution_progress import ExecutionScope
from .managed_http import authorize_request, parse_request, runner_configuration
from .paired_kiro_budget import PAIRED_KIRO_MAX_CALLS, paired_kiro_budget_enabled
from .strict_json import decode_json, encode_json

router = APIRouter(prefix="/internal/v1/langgraph-screen", include_in_schema=False)
_logger = logging.getLogger(__name__)
_tasks: dict[UUID, asyncio.Task] = {}
_BUDGET = ConversionLimits(max_model_calls=10, max_tool_calls=8, max_seconds=240)
_AMBIGUITY_CODES = {"SCREEN_PLANNING_CASE_TRIGGER_REVIEW", "SCREEN_BUSINESS_BEHAVIOR_REQUIRED",
                    "SCREEN_OPTION_SOURCE_REQUIRED", "KIRO_SCREEN_BEHAVIOR_UNCONFIRMED"}
_SCOPED_REPAIR_ENV = "SFDC_LANGGRAPH_SCOPED_REPAIR"


def _conversion_limits(payload: ExecutionRequest) -> ConversionLimits:
    if os.environ.get(_SCOPED_REPAIR_ENV) == "1":
        if not paired_kiro_budget_enabled():
            raise HTTPException(503, "LANGGRAPH_SCOPED_REPAIR_BUDGET_REQUIRED")
        return ConversionLimits(max_model_calls=PAIRED_KIRO_MAX_CALLS, max_tool_calls=8,
                                max_seconds=min(420, payload.timeoutSeconds), paired_native_budget=True, scoped_repair=True)
    if not paired_kiro_budget_enabled():
        return _BUDGET
    return ConversionLimits(**(_BUDGET.model_dump() | {
        "max_model_calls": PAIRED_KIRO_MAX_CALLS,
        "paired_native_budget": True,
    }))


class Start(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: ExecutionRequest


class StatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    executionScope: ExecutionScope


class ReviewInput(StatusInput):
    requestId: str
    choiceId: str
    scopeSha256: str


def output(body, status=200):
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def _root() -> Path:
    raw = os.environ.get("SFDC_LANGGRAPH_SCREEN_ROOT", "")
    if not raw:
        raise HTTPException(404, "LANGGRAPH_DISABLED")
    path = Path(raw)
    if not path.is_absolute() or path.resolve() != path or not path.is_dir() or path.is_symlink():
        raise HTTPException(503, "LANGGRAPH_STORE_INVALID")
    st = path.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise HTTPException(503, "LANGGRAPH_STORE_INVALID")
    return path


def _directory(root: Path, run_id: UUID) -> Path:
    path = root / str(run_id)
    if path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise HTTPException(404, "LANGGRAPH_RUN_MISSING")
    return path


def _check_owner(directory, analysis_id, scope):
    if scope.actorUserId is None:
        raise HTTPException(404, "LANGGRAPH_RUN_MISSING")
    try:
        owner = decode_json((directory / "owner.json").read_bytes())
    except (OSError, ValueError):
        raise HTTPException(404, "LANGGRAPH_RUN_MISSING") from None
    if owner.get("analysisId") != str(analysis_id) or owner.get("scope") != scope.model_dump(mode="json"):
        raise HTTPException(404, "LANGGRAPH_RUN_MISSING")


def _graph_scope(payload, tools, run_id):
    from base64 import b64decode
    record = decode_json(b64decode(payload.analysis["bytes"], validate=True))
    findings = record["analysis"].get("issues", [])
    target = next((entry.get("nodeId") for entry in findings if isinstance(entry, dict)
                   and entry.get("code") in _AMBIGUITY_CODES and entry.get("nodeId") in tools.facts), None)
    questions = []
    if target:
        questions.append(ReviewQuestion(
            question_id="source-condition", target_id=target,
            prompt="원본에서 확인할 동작 조건이 남아 있습니다. 표시된 근거로 이 영역을 다시 검증할까요, 검토 대상으로 남길까요?",
            options=[ReviewOption(choice_id="inspect", label="원본 근거로 다시 검증"),
                     ReviewOption(choice_id="hold", label="검토 대상으로 남기기")],
        ))
    return ConversionScope(job_id=str(run_id), workspace_id=str(payload.executionScope.workspaceId),
                           tenant_id=str(payload.executionScope.tenantId), source_sha256=payload.analysis["digest"],
                           analysis_sha256=payload._screen_contract["analysisDigest"], release_sha256=payload.designManifestSha256,
                           prompt_sha256=payload.promptBundle.sha256 if payload.promptBundle else digest(payload.promptReleaseId.encode()),
                           runtime_sha256=record["analysis"]["contract"]["generatorSourceSha256"],
                           anchors=list(tools.facts), review_questions=questions)


async def preflight_checkpoint(payload):
    binary, runner, _ = runner_configuration()
    checker = runner.with_name("langgraph-screen-preflight.mjs")
    if not checker.is_file() or checker.is_symlink():
        raise HTTPException(503, "LANGGRAPH_RUNNER_UNAVAILABLE")
    env = {key: os.environ[key] for key in ("SFDC_SCREEN_SOURCE_BLOB_ROOT", "SFDC_MANAGED_SOURCE_ROOT") if key in os.environ}
    process = await asyncio.create_subprocess_exec(
        binary, checker, cwd=runner.parent, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(8):
            data, _ = await process.communicate(encode_json(payload.model_dump(mode="json", exclude_none=True)))
    except TimeoutError:
        process.kill()
        await process.wait()
        raise HTTPException(503, "LANGGRAPH_PREFLIGHT_TIMEOUT") from None
    if process.returncode != 0 or data != b"ready\n":
        raise HTTPException(409, "LANGGRAPH_REANALYSIS_REQUIRED")


def _public(analysis_id, run_id, result=None, status=None):
    data = {"schemaVersion": 1, "id": str(run_id), "analysisId": str(analysis_id), "status": status, "trace": []}
    if result is None:
        return data
    data.update(status="WAITING_REVIEW" if result.status == "AWAITING_REVIEW" else result.status,
                trace=[{"sequence": index, "action": step.action, "outcome": step.outcome,
                        "targetIds": step.target_ids} for index, step in enumerate(result.trace, 1)],
                metrics={"modelCalls": result.model_calls, "toolCalls": result.tool_calls})
    if result.best_candidate is not None:
        data["candidate"] = {"sha256": result.best_candidate.sha256, "downloadAvailable": True}
    if result.verification is not None:
        data["verification"] = {"checks": result.verification.checks.model_dump(),
                                "pixelDifference": result.verification.pixel_difference}
    if result.hold_reason is not None:
        data["reason"] = result.hold_reason
    if result.review_request is not None:
        review = result.review_request
        data["review"] = {"id": review.request_id, "question": review.question.prompt, "scopeSha256": review.scope_sha256,
                          "choices": [{"id": choice.choice_id, "label": choice.label} for choice in review.question.options]}
    return data


def _read_status(directory, analysis_id, run_id):
    try:
        data = decode_json((directory / "status.json").read_bytes())
    except (OSError, ValueError):
        raise HTTPException(404, "LANGGRAPH_RUN_MISSING") from None
    if data.get("status") == "RUNNING" and run_id not in _tasks:
        with open(directory / "lease", "ab", opener=_private_file) as lease:
            try:
                fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return data
            data = {**data, "status": "HELD", "reason": "LANGGRAPH_INTERRUPTED_RUN"}
    return data


def _private_file(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW, 0o600)


def _require_review_window(directory, request_id):
    try:
        window = decode_json((directory / "review-window.json").read_bytes())
        if window["id"] != request_id or window["expiresAt"] <= time():
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError):
        raise HTTPException(409, "LANGGRAPH_REVIEW_EXPIRED") from None


def _schedule(directory, analysis_id, run_id, payload, answer=None):
    limits = _conversion_limits(payload)
    lease = open(directory / "lease", "ab", opener=_private_file)
    global_lease = open(directory.parent / "execution.lease", "ab", opener=_private_file)
    try:
        fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(global_lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if answer is not None:
            pending = _read_status(directory, analysis_id, run_id)
            review = pending.get("review", {})
            if pending["status"] != "WAITING_REVIEW" or review.get("id") != answer.request_id:
                raise HTTPException(409, "LANGGRAPH_REVIEW_CHANGED")
            _require_review_window(directory, answer.request_id)
        save_json(directory / "status.json", _public(analysis_id, run_id, status="RUNNING"))
    except BlockingIOError:
        global_lease.close()
        lease.close()
        raise HTTPException(409, "LANGGRAPH_BUSY") from None
    except BaseException:
        global_lease.close()
        lease.close()
        raise

    async def run():
        started = time()
        try:
            tools = ScreenTools(payload, directory, scoped_repair=limits.scoped_repair)
            scope = _graph_scope(payload, tools, run_id)
            async with AsyncSqliteSaver.from_conn_string(str(directory / "graph.sqlite3")) as checkpointer:
                graph = AutonomousConversion(plan_with_kiro, tools, checkpointer=checkpointer, limits=limits)
                result = await (graph.start(scope, str(run_id)) if answer is None else graph.resume(scope, str(run_id), answer))
            data = _public(analysis_id, run_id, result)
            latest = max(0, round(1000 * (time() - started)))
            if answer is not None:
                latest += int(pending.get("metrics", {}).get("activeElapsedMs", 0))
            data["metrics"]["activeElapsedMs"] = latest
            if result.best_candidate is not None:
                save_json(directory / "download.json", result.best_candidate.model_dump(mode="json"))
            if result.review_request is not None:
                save_json(directory / "review-window.json", {
                    "id": result.review_request.request_id, "expiresAt": result.review_request.expires_at,
                })
            save_json(directory / "status.json", data)
        except Exception as error:
            _logger.warning("LangGraph experiment stopped: %s", type(error).__name__)
            save_json(directory / "status.json", {**_public(analysis_id, run_id, status="FAILED"),
                                                   "reason": "LANGGRAPH_EXECUTION_FAILED"})
        finally:
            global_lease.close()
            lease.close()

    task = asyncio.create_task(run())
    _tasks[run_id] = task
    task.add_done_callback(lambda _: _tasks.pop(run_id, None))


@router.get("/capability")
async def capability(request: Request):
    authorize_request(request)
    _root()
    return output({"available": True})


@router.post("/{analysis_id}/runs")
async def start(analysis_id: UUID, request: Request):
    authorize_request(request)
    root = _root()
    payload = (await parse_request(request, Start)).request
    scope = payload.executionScope
    if (payload.kind != "SCREEN" or payload.engine != "KIRO" or payload.operation != "GENERATE"
            or payload.analysisJobId != analysis_id or scope.actorUserId is None
            or payload.sourceAcquisition not in {"REST_FIRST", "REST_ONLY"} or payload.archive is not None
            or payload.inputMode != "SOURCE" or payload._screen_contract is None or not payload.designManifestSha256
            or len(parse_qs(urlsplit(payload.sourceReference).query).get("version-id", ())) != 1):
        raise HTTPException(422, "LANGGRAPH_VERSIONED_SINGLE_SCREEN_REQUIRED")
    _check_component_library_configuration(payload)
    limits = _conversion_limits(payload)
    budget_policy = (":scoped-repair-v1" if limits.scoped_repair else
                     ":native-four-call-comparison" if limits.paired_native_budget else "")
    run_id = uuid5(NAMESPACE_URL, f"sfdc-langgraph-v1:{scope.tenantId}:{scope.workspaceId}:{scope.actorUserId}:"
                                  f"{analysis_id}:{payload.analysis['digest']}{budget_policy}")
    directory = root / str(run_id)
    if not directory.exists():
        await preflight_checkpoint(payload)
        if not limits.scoped_repair:
            _check_kiro_configuration(request, payload)
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        directory = _directory(root, run_id)
        _check_owner(directory, analysis_id, scope)
        return output(_read_status(directory, analysis_id, run_id))
    try:
        tools = ScreenTools(payload, directory, scoped_repair=limits.scoped_repair)
        if parse_qs(urlsplit(payload.sourceReference).query)["version-id"][0] != tools.approved_source.get("version"):
            raise ValueError("LANGGRAPH_SOURCE_VERSION_CHANGED")
        graph_scope = _graph_scope(payload, tools, run_id)
        if limits.scoped_repair and not tools.admission_hold() and not graph_scope.review_questions:
            _check_kiro_configuration(request, payload)
        save_json(directory / "owner.json", {"analysisId": str(analysis_id), "scope": scope.model_dump(mode="json")})
        save_json(directory / "request.json", payload.model_dump(mode="json", exclude_none=True))
        _schedule(directory, analysis_id, run_id, payload)
    except (HTTPException, ValueError) as failure:
        if isinstance(failure, HTTPException) and failure.detail == "LANGGRAPH_BUSY":
            for name in ("owner.json", "request.json", "lease"):
                (directory / name).unlink(missing_ok=True)
            directory.rmdir()
        elif (directory / "owner.json").is_file():
            save_json(directory / "status.json", {**_public(analysis_id, run_id, status="HELD"),
                                                   "reason": "LANGGRAPH_ADMISSION_HELD"})
        else:
            directory.rmdir()
        if isinstance(failure, HTTPException):
            raise
        raise HTTPException(422, "LANGGRAPH_ANALYSIS_INVALID") from None
    return output(_public(analysis_id, run_id, status="RUNNING"), 202)


@router.post("/{analysis_id}/runs/{run_id}/status")
async def status(analysis_id: UUID, run_id: UUID, request: Request):
    authorize_request(request)
    directory = _directory(_root(), run_id)
    payload = await parse_request(request, StatusInput, max_bytes=4096)
    _check_owner(directory, analysis_id, payload.executionScope)
    return output(_read_status(directory, analysis_id, run_id))


@router.post("/{analysis_id}/runs/{run_id}/review")
async def review(analysis_id: UUID, run_id: UUID, request: Request):
    authorize_request(request)
    directory = _directory(_root(), run_id)
    payload = await parse_request(request, ReviewInput, max_bytes=4096)
    _check_owner(directory, analysis_id, payload.executionScope)
    current = _read_status(directory, analysis_id, run_id)
    expected = current.get("review", {})
    if (current["status"] != "WAITING_REVIEW" or payload.requestId != expected.get("id")
            or payload.scopeSha256 != expected.get("scopeSha256")
            or payload.choiceId not in {item["id"] for item in expected.get("choices", [])}):
        raise HTTPException(409, "LANGGRAPH_REVIEW_CHANGED")
    _require_review_window(directory, payload.requestId)
    answer = ReviewAnswer(request_id=payload.requestId, scope_sha256=payload.scopeSha256, choice_id=payload.choiceId)
    original = ExecutionRequest.model_validate(decode_json((directory / "request.json").read_bytes()))
    await preflight_checkpoint(original)
    _schedule(directory, analysis_id, run_id, original, answer)
    return output(_public(analysis_id, run_id, status="RUNNING"), 202)


@router.post("/{analysis_id}/runs/{run_id}/candidate")
async def download(analysis_id: UUID, run_id: UUID, request: Request):
    from base64 import b64decode

    authorize_request(request)
    directory = _directory(_root(), run_id)
    payload = await parse_request(request, StatusInput, max_bytes=4096)
    _check_owner(directory, analysis_id, payload.executionScope)
    current = _read_status(directory, analysis_id, run_id)
    if not current.get("candidate", {}).get("downloadAvailable"):
        raise HTTPException(404, "LANGGRAPH_CANDIDATE_MISSING")
    try:
        candidate = Candidate.model_validate(decode_json((directory / "download.json").read_bytes()))
        if candidate.sha256 != current["candidate"]["sha256"]:
            raise ValueError
        original = ExecutionRequest.model_validate(decode_json((directory / "request.json").read_bytes()))
        result = ScreenTools(original, directory).result(candidate)
        files = {artifact.name: b64decode(artifact.base64, validate=True) for artifact in result.artifacts
                 if re.fullmatch(r"lwc/[A-Za-z][A-Za-z0-9]*/[A-Za-z][A-Za-z0-9]*\.(?:html|js|css|js-meta\.xml|svg)", artifact.name)}
        if not files or len(files) > 512 or sum(map(len, files.values())) > 10 * 1024 * 1024:
            raise ValueError
    except (OSError, ValueError):
        raise HTTPException(404, "LANGGRAPH_CANDIDATE_MISSING") from None
    stream = io.BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
        for name, contents in sorted(files.items()):
            archive.writestr(name, contents)
    return Response(stream.getvalue(), media_type="application/zip", headers={"Cache-Control": "no-store"})
