"""Evidence-bound experimental Screen agent. Import only for the opt-in route."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping
from time import monotonic, time
from typing import Annotated, Literal, Protocol, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from .paired_kiro_budget import PAIRED_KIRO_MAX_CALLS


SafeId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_:.\-;]{0,127}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Summary = Annotated[str, StringConstraints(min_length=1, max_length=1200)]
Action = Literal[
    "READ_EVIDENCE", "BUILD_CANDIDATE", "VERIFY_CANDIDATE", "REQUEST_REVIEW", "FINISH", "HOLD", "BUILD_AND_VERIFY",
    "REPAIR_CANDIDATE",
]
Status = Literal["RUNNING", "AWAITING_REVIEW", "COMPLETED", "HELD"]


class Value(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class ReviewOption(Value):
    choice_id: SafeId
    label: Annotated[str, StringConstraints(min_length=1, max_length=160)]


class ReviewQuestion(Value):
    question_id: SafeId
    target_id: SafeId
    prompt: Summary
    options: list[ReviewOption] = Field(min_length=2, max_length=8)
    required: bool = True

    @model_validator(mode="after")
    def unique_options(self) -> ReviewQuestion:
        if len({option.choice_id for option in self.options}) != len(self.options):
            raise ValueError("duplicate review choice")
        return self


class ConversionScope(Value):
    job_id: SafeId
    workspace_id: SafeId
    source_sha256: Sha256
    release_sha256: Sha256
    tenant_id: SafeId | None = None
    analysis_sha256: Sha256 | None = None
    prompt_sha256: Sha256 | None = None
    runtime_sha256: Sha256 | None = None
    anchors: list[SafeId] = Field(min_length=1, max_length=1200)
    review_questions: list[ReviewQuestion] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def unique_anchors(self) -> ConversionScope:
        if len(set(self.anchors)) != len(self.anchors):
            raise ValueError("duplicate anchors")
        if len({item.question_id for item in self.review_questions}) != len(self.review_questions):
            raise ValueError("duplicate review question")
        if any(item.target_id not in self.anchors for item in self.review_questions):
            raise ValueError("review target outside scope")
        return self

    @property
    def sha256(self) -> str:
        encoded = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ConversionLimits(Value):
    max_model_calls: int = Field(default=8, ge=1, le=16)
    max_tool_calls: int = Field(default=8, ge=1, le=16)
    max_seconds: float = Field(default=240, gt=0, le=900)
    review_ttl_seconds: int = Field(default=86400, ge=1, le=604800)
    paired_native_budget: bool = False
    scoped_repair: bool = False

    @model_validator(mode="after")
    def natural_baseline_budget(self) -> ConversionLimits:
        if self.paired_native_budget and self.max_model_calls != PAIRED_KIRO_MAX_CALLS:
            raise ValueError("paired comparison uses the native baseline call ceiling")
        if self.scoped_repair and (not self.paired_native_budget or self.max_seconds > 420):
            raise ValueError("scoped repair requires the paired comparison ceiling")
        return self


class Decision(Value):
    action: Action
    target_ids: list[SafeId] = Field(default_factory=list, max_length=12)
    question_id: SafeId | None = None

    @model_validator(mode="after")
    def validate_fields(self) -> Decision:
        if self.action in {"READ_EVIDENCE", "BUILD_CANDIDATE", "BUILD_AND_VERIFY", "REPAIR_CANDIDATE"}:
            if not self.target_ids or len(set(self.target_ids)) != len(self.target_ids) or self.question_id:
                raise ValueError("invalid selected evidence")
        elif self.action == "REQUEST_REVIEW":
            if not self.question_id or self.target_ids:
                raise ValueError("invalid review request")
        elif self.target_ids or self.question_id:
            raise ValueError("action cannot take evidence or review arguments")
        return self


class Evidence(Value):
    target_id: SafeId
    evidence_sha256: Sha256
    summary: Summary


class Candidate(Value):
    artifact_id: SafeId
    sha256: Sha256


class VerificationChecks(Value):
    source: bool
    components: bool
    compile: bool
    browser: bool
    known_interactions: bool
    visual: bool

    @property
    def passed(self) -> bool:
        return all(self.model_dump().values())


class Finding(Value):
    target_id: SafeId
    code: SafeId
    blocking: bool = True


class RepairExpectation(Value):
    kind: Literal["root-screenchange"]
    valueType: Literal["string", "boolean"]


class RepairObservation(Value):
    kind: Literal["ROOT_EVENT_MISSING", "ROOT_ORIGIN_INVALID", "PAYLOAD_INVALID", "VALUE_MISMATCH",
                  "DUPLICATE_SAME_VALUE", "UNEXPECTED_ROOT_EVENT"]


class RepairFailure(Value):
    code: Literal["INPUT_ROOT_EVENT"]
    nodeId: SafeId
    expected: RepairExpectation
    actual: RepairObservation


class Verification(Value):
    candidate_sha256: Sha256
    checks: VerificationChecks
    findings: list[Finding] = Field(default_factory=list, max_length=120)
    pixel_difference: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    repairable_failures: list[RepairFailure] = Field(default_factory=list, max_length=36)
    repair_verified_targets: list[SafeId] = Field(default_factory=list, max_length=100)
    repair_hold_reason: SafeId | None = None
    repair_library_ready: bool | None = None

    @property
    def passed(self) -> bool:
        return self.checks.passed and self.pixel_difference is not None and not self.repairable_failures and not any(
            finding.blocking for finding in self.findings
        )


class ReviewRequest(Value):
    request_id: Sha256
    scope_sha256: Sha256
    question: ReviewQuestion
    expires_at: int


class ReviewAnswer(Value):
    request_id: Sha256
    scope_sha256: Sha256
    choice_id: SafeId


TraceAction = Action | Literal["REVIEW_RESPONSE", "CONTROL"]
Outcome = Literal["accepted", "recorded", "rejected", "passed", "failed", "waiting", "held"]


class TraceEntry(Value):
    step: int
    action: TraceAction
    target_ids: list[SafeId] = Field(default_factory=list)
    outcome: Outcome
    candidate_sha256: Sha256 | None = None


class ConversionResult(Value):
    status: Status
    trace: list[TraceEntry]
    best_candidate: Candidate | None = None
    verification: Verification | None = None
    review_request: ReviewRequest | None = None
    model_calls: int
    tool_calls: int
    hold_reason: SafeId | None = None


class PlannerContext(Value):
    scope: ConversionScope
    facts: list[Evidence]
    candidate: Candidate | None = None
    verification: Verification | None = None
    best_candidate: Candidate | None = None
    review_resolutions: dict[SafeId, SafeId]
    trace: list[TraceEntry]
    remaining_model_calls: int
    remaining_tool_calls: int
    paired_native_budget: bool = False
    scoped_repair: bool = False


Planner = Callable[[PlannerContext], Awaitable[Decision | Mapping]]


class ConversionTools(Protocol):
    """Trusted bridge. Build may make one model call and has no deployment access.

    Persist effects against step_id when using a durable checkpointer. A retry
    after an unknown paid submission must reconcile or stop, never blindly send.
    """

    async def read_evidence(self, scope: ConversionScope, target_ids: list[str], step_id: str) -> list[Evidence]: ...

    async def build_candidate(
        self, scope: ConversionScope, target_ids: list[str], previous: Candidate | None,
        observations: list[Evidence], review_resolutions: dict[str, str], step_id: str,
    ) -> Candidate: ...

    async def verify_candidate(self, scope: ConversionScope, candidate: Candidate, step_id: str) -> Verification: ...

    def admission_hold(self) -> str | None: ...

    async def repair_candidate(self, scope: ConversionScope, previous: Candidate,
                               failures: list[RepairFailure], step_id: str) -> Candidate: ...


class _State(TypedDict, total=False):
    scope: dict
    scope_sha256: str
    thread_id: str
    limits: dict
    status: Status
    model_calls: int
    tool_calls: int
    elapsed_seconds: float
    decision: dict | None
    facts: list[dict]
    review_resolutions: dict[str, str]
    review_request: dict | None
    trace: list[dict]
    candidate: dict | None
    verification: dict | None
    best_candidate: dict | None
    best_verification: dict | None
    seen_candidates: list[str]
    hold_reason: str | None


def _trace(state: _State, action: TraceAction, outcome: Outcome, *, targets: list[str] | None = None,
           candidate_sha256: str | None = None) -> list[dict]:
    entry = TraceEntry(step=len(state["trace"]) + 1, action=action, outcome=outcome, target_ids=targets or [],
                       candidate_sha256=candidate_sha256)
    return [*state["trace"], entry.model_dump(mode="json")]


def _remaining(state: _State) -> float:
    return state["limits"]["max_seconds"] - state["elapsed_seconds"]


def _held(state: _State, reason: str, usage: dict | None = None, *, action: TraceAction = "CONTROL") -> dict:
    return {**(usage or {}), "status": "HELD", "decision": None, "review_request": None,
            "hold_reason": reason, "trace": _trace(state, action, "held")}


def _step_id(state: _State, action: str) -> str:
    data = [state["scope_sha256"], state["thread_id"], len(state["trace"]) + 1, action]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode("utf-8")).hexdigest()


def _planner_context(state: _State) -> PlannerContext:
    return PlannerContext.model_validate({
        "scope": state["scope"], "facts": state["facts"], "candidate": state.get("candidate"),
        "verification": state.get("verification"), "best_candidate": state.get("best_candidate"),
        "review_resolutions": state["review_resolutions"], "trace": state["trace"],
        "remaining_model_calls": state["limits"]["max_model_calls"] - state["model_calls"] - 1,
        "remaining_tool_calls": state["limits"]["max_tool_calls"] - state["tool_calls"],
        "paired_native_budget": state["limits"].get("paired_native_budget", False),
        "scoped_repair": state["limits"].get("scoped_repair", False),
    })


class AutonomousConversion:
    """LangGraph runs model-chosen actions; the backend remains the verdict authority."""

    def __init__(self, planner: Planner, tools: ConversionTools, *, checkpointer: BaseCheckpointSaver | None = None,
                 limits: ConversionLimits | None = None):
        self.planner = planner
        self.tools = tools
        self.limits = limits or ConversionLimits()
        self._running: set[str] = set()
        graph = StateGraph(_State)
        graph.add_node("decide", self._decide)
        graph.add_node("READ_EVIDENCE", self._read_evidence)
        graph.add_node("BUILD_CANDIDATE", self._build_candidate)
        graph.add_node("VERIFY_CANDIDATE", self._verify_candidate)
        graph.add_node("BUILD_AND_VERIFY", self._build_and_verify)
        graph.add_node("prepare_review", self._prepare_review)
        graph.add_node("review", self._review)
        graph.add_node("FINISH", self._finish)
        graph.add_node("scoped_initial", self._scoped_initial)
        graph.add_node("scoped_choose", self._scoped_choose)
        graph.add_node("scoped_apply", self._scoped_apply)
        graph.add_conditional_edges(START, lambda state: "scoped_initial" if state["limits"].get("scoped_repair") else "decide",
                                    {"scoped_initial": "scoped_initial", "decide": "decide"})
        graph.add_conditional_edges("scoped_initial", lambda state: "scoped_choose" if state["status"] == "RUNNING" else "end",
                                    {"scoped_choose": "scoped_choose", "end": END})
        graph.add_conditional_edges("scoped_choose", lambda state: "scoped_apply" if state["status"] == "RUNNING" else "end",
                                    {"scoped_apply": "scoped_apply", "end": END})
        graph.add_edge("scoped_apply", END)
        graph.add_conditional_edges("decide", self._route, {
            "READ_EVIDENCE": "READ_EVIDENCE", "BUILD_CANDIDATE": "BUILD_CANDIDATE",
            "BUILD_AND_VERIFY": "BUILD_AND_VERIFY",
            "VERIFY_CANDIDATE": "VERIFY_CANDIDATE", "REQUEST_REVIEW": "prepare_review", "FINISH": "FINISH", "end": END,
        })
        for node in ("READ_EVIDENCE", "BUILD_CANDIDATE", "VERIFY_CANDIDATE", "BUILD_AND_VERIFY", "review"):
            graph.add_conditional_edges(node, self._continue_or_end, {"decide": "decide", "end": END})
        graph.add_conditional_edges("prepare_review", self._review_or_end, {"review": "review", "end": END})
        graph.add_edge("FINISH", END)
        self._graph = graph.compile(checkpointer=checkpointer if checkpointer is not None else InMemorySaver())

    @staticmethod
    def _route(state: _State) -> str:
        return state["decision"]["action"] if state["status"] == "RUNNING" and state.get("decision") else "end"

    @staticmethod
    def _continue_or_end(state: _State) -> str:
        return "decide" if state["status"] == "RUNNING" else "end"

    @staticmethod
    def _review_or_end(state: _State) -> str:
        return "review" if state["status"] == "AWAITING_REVIEW" else "end"

    @staticmethod
    def _config(thread_id: str) -> dict:
        if (
            not isinstance(thread_id, str) or not thread_id or len(thread_id) > 160 or not thread_id.isascii()
            or not all(character.isalnum() or character in "_:-" for character in thread_id)
        ):
            raise ValueError("INVALID_THREAD_ID")
        return {"configurable": {"thread_id": thread_id}, "recursion_limit": 128}

    @staticmethod
    def _public(state: _State) -> ConversionResult:
        return ConversionResult.model_validate({
            "status": state["status"], "trace": state["trace"], "best_candidate": state.get("best_candidate"),
            "verification": state.get("best_verification") or state.get("verification"),
            "review_request": state.get("review_request"), "model_calls": state["model_calls"],
            "tool_calls": state["tool_calls"], "hold_reason": state.get("hold_reason"),
        })

    @staticmethod
    def _assert_scope(state: _State, scope: ConversionScope) -> None:
        if not state:
            raise ValueError("THREAD_NOT_FOUND")
        if state["scope_sha256"] != scope.sha256:
            raise ValueError("SCOPE_CHANGED")

    async def start(self, scope: ConversionScope, thread_id: str) -> ConversionResult:
        config = self._config(thread_id)
        if thread_id in self._running:
            raise ValueError("THREAD_BUSY")
        self._running.add(thread_id)
        try:
            existing = await self._graph.aget_state(config)
            if existing.values:
                raise ValueError("THREAD_ALREADY_STARTED")
            state: _State = {
                "scope": scope.model_dump(mode="json"), "scope_sha256": scope.sha256, "thread_id": thread_id,
                "limits": self.limits.model_dump(mode="json"), "status": "RUNNING", "model_calls": 0, "tool_calls": 0,
                "elapsed_seconds": 0, "facts": [], "review_resolutions": {}, "trace": [], "seen_candidates": [],
            }
            # The graph owns private evidence; retain only our sanitized local trace.
            with tracing_context(enabled=False, inherit_parent_tags_and_metadata=False):
                return self._public(await self._graph.ainvoke(state, config))
        finally:
            self._running.remove(thread_id)

    async def inspect(self, scope: ConversionScope, thread_id: str) -> ConversionResult:
        state = (await self._graph.aget_state(self._config(thread_id))).values
        self._assert_scope(state, scope)
        return self._public(state)

    async def resume(self, scope: ConversionScope, thread_id: str, answer: ReviewAnswer) -> ConversionResult:
        config = self._config(thread_id)
        if thread_id in self._running:
            raise ValueError("THREAD_BUSY")
        self._running.add(thread_id)
        try:
            state = (await self._graph.aget_state(config)).values
            self._assert_scope(state, scope)
            if state["status"] != "AWAITING_REVIEW" or not state.get("review_request"):
                raise ValueError("REVIEW_NOT_PENDING")
            request = ReviewRequest.model_validate(state["review_request"])
            self._validate_answer(request, answer)
            with tracing_context(enabled=False, inherit_parent_tags_and_metadata=False):
                return self._public(await self._graph.ainvoke(Command(resume=answer.model_dump(mode="json")), config))
        finally:
            self._running.remove(thread_id)

    async def _decide(self, state: _State) -> dict:
        if _remaining(state) <= 0:
            return _held(state, "TIME_LIMIT")
        if state["model_calls"] >= state["limits"]["max_model_calls"]:
            return _held(state, "MODEL_CALL_LIMIT")
        started = monotonic()
        usage = {"model_calls": state["model_calls"] + 1}
        try:
            async with asyncio.timeout(_remaining(state)):
                decision = Decision.model_validate(await self.planner(_planner_context(state)))
        except ValidationError:
            return _held(state, "INVALID_MODEL_DECISION", self._elapsed(state, started, usage))
        except TimeoutError:
            return _held(state, "TIME_LIMIT", self._elapsed(state, started, usage))
        except Exception:
            # Keep internal/provider exception body out of the public trace.
            return _held(state, "MODEL_UNAVAILABLE", self._elapsed(state, started, usage))
        usage = self._elapsed(state, started, usage)
        targets = set(decision.target_ids)
        if not targets <= set(state["scope"]["anchors"]):
            return _held(state, "EVIDENCE_OUTSIDE_SCOPE", usage)
        known = {fact["target_id"] for fact in state["facts"]}
        if decision.action == "READ_EVIDENCE" and targets <= known:
            return _held(state, "REPEATED_EVIDENCE", usage, action=decision.action)
        if decision.action == "BUILD_CANDIDATE" and not targets <= known:
            return _held(state, "EVIDENCE_REQUIRED", usage, action=decision.action)
        if decision.action == "BUILD_AND_VERIFY" and not state["limits"].get("paired_native_budget", False):
            return _held(state, "INVALID_MODEL_DECISION", usage)
        if decision.action == "REPAIR_CANDIDATE":
            return _held(state, "INVALID_MODEL_DECISION", usage)
        if decision.action == "VERIFY_CANDIDATE" and not state.get("candidate"):
            return _held(state, "CANDIDATE_REQUIRED", usage, action=decision.action)
        if decision.action == "VERIFY_CANDIDATE" and state.get("verification"):
            return _held(state, "REPEATED_VERIFICATION", usage, action=decision.action)
        if decision.action == "HOLD":
            return _held(state, "MODEL_REQUESTED_HOLD", usage, action=decision.action)
        return {**usage, "decision": decision.model_dump(mode="json")}

    @staticmethod
    def _elapsed(state: _State, started: float, usage: dict) -> dict:
        return {**usage, "elapsed_seconds": state["elapsed_seconds"] + max(0.0, monotonic() - started)}

    @staticmethod
    def _permit_tool(state: _State, action: Action, *, model: bool = False) -> dict | None:
        if _remaining(state) <= 0:
            return _held(state, "TIME_LIMIT", action=action)
        if state["tool_calls"] >= state["limits"]["max_tool_calls"]:
            return _held(state, "TOOL_CALL_LIMIT", action=action)
        if model and state["model_calls"] >= state["limits"]["max_model_calls"]:
            return _held(state, "MODEL_CALL_LIMIT", action=action)
        return None

    async def _read_evidence(self, state: _State) -> dict:
        action = "READ_EVIDENCE"
        if held := self._permit_tool(state, action):
            return held
        started = monotonic()
        usage = {"tool_calls": state["tool_calls"] + 1}
        existing = {fact["target_id"] for fact in state["facts"]}
        targets = [value for value in state["decision"]["target_ids"] if value not in existing]
        try:
            async with asyncio.timeout(_remaining(state)):
                raw = await self.tools.read_evidence(ConversionScope.model_validate(state["scope"]), targets, _step_id(state, action))
                evidence = [Evidence.model_validate(item) for item in raw]
            returned = [item.target_id for item in evidence]
            if len(set(returned)) != len(returned) or set(returned) != set(targets):
                return _held(state, "EVIDENCE_INCOMPLETE", self._elapsed(state, started, usage), action=action)
        except TimeoutError:
            return _held(state, "TIME_LIMIT", self._elapsed(state, started, usage), action=action)
        except Exception:
            return _held(state, "EVIDENCE_UNAVAILABLE", self._elapsed(state, started, usage), action=action)
        return {**self._elapsed(state, started, usage), "facts": [*state["facts"], *(item.model_dump(mode="json") for item in evidence)],
                "decision": None, "trace": _trace(state, action, "recorded", targets=targets)}

    async def _build_candidate(self, state: _State) -> dict:
        action = "BUILD_CANDIDATE"
        if held := self._permit_tool(state, action, model=True):
            return held
        started = monotonic()
        usage = {"tool_calls": state["tool_calls"] + 1, "model_calls": state["model_calls"] + 1}
        targets = state["decision"]["target_ids"]
        previous = state.get("best_candidate") or state.get("candidate")
        try:
            async with asyncio.timeout(_remaining(state)):
                value = await self.tools.build_candidate(
                    ConversionScope.model_validate(state["scope"]), targets, Candidate.model_validate(previous) if previous else None,
                    [Evidence.model_validate(item) for item in state["facts"] if item["target_id"] in targets],
                    dict(state["review_resolutions"]), _step_id(state, action),
                )
                candidate = Candidate.model_validate(value)
        except TimeoutError:
            return _held(state, "TIME_LIMIT", self._elapsed(state, started, usage), action=action)
        except Exception:
            return _held(state, "CANDIDATE_UNAVAILABLE", self._elapsed(state, started, usage), action=action)
        usage = self._elapsed(state, started, usage)
        if candidate.sha256 in state["seen_candidates"]:
            return {**usage, "decision": None, "trace": _trace(state, action, "rejected", targets=targets,
                                                               candidate_sha256=candidate.sha256)}
        return {**usage, "candidate": candidate.model_dump(mode="json"), "verification": None, "decision": None,
                "seen_candidates": [*state["seen_candidates"], candidate.sha256],
                "trace": _trace(state, action, "accepted", targets=targets, candidate_sha256=candidate.sha256)}

    async def _verify_candidate(self, state: _State) -> dict:
        action = "VERIFY_CANDIDATE"
        if held := self._permit_tool(state, action):
            return held
        started = monotonic()
        usage = {"tool_calls": state["tool_calls"] + 1}
        candidate = Candidate.model_validate(state["candidate"])
        try:
            async with asyncio.timeout(_remaining(state)):
                report = Verification.model_validate(await self.tools.verify_candidate(
                    ConversionScope.model_validate(state["scope"]), candidate, _step_id(state, action)))
        except TimeoutError:
            return _held(state, "TIME_LIMIT", self._elapsed(state, started, usage), action=action)
        except Exception:
            return _held(state, "VERIFICATION_UNAVAILABLE", self._elapsed(state, started, usage), action=action)
        usage = self._elapsed(state, started, usage)
        if report.candidate_sha256 != candidate.sha256 or any(
            finding.target_id not in state["scope"]["anchors"] for finding in report.findings
        ):
            return _held(state, "VERIFICATION_BINDING_MISMATCH", usage, action=action)
        observed = report.model_dump(mode="json")
        result = {**usage, "verification": observed, "decision": None,
                  "trace": _trace(state, action, "passed" if report.passed else "failed", candidate_sha256=candidate.sha256)}
        best = state.get("best_verification")
        if report.passed and (best is None or report.pixel_difference < best["pixel_difference"]):
            result.update(best_candidate=candidate.model_dump(mode="json"), best_verification=observed)
        return result

    async def _build_and_verify(self, state: _State) -> dict:
        """Evaluation only: one planner selection, one build, and mandatory verification."""
        if held := self._permit_tool(state, "BUILD_CANDIDATE", model=True):
            return held
        decision = state["decision"]
        known = {fact["target_id"] for fact in state["facts"]}
        missing = set(decision["target_ids"]) - known
        if state["limits"]["max_tool_calls"] - state["tool_calls"] < 2 + bool(missing):
            return _held(state, "TOOL_CALL_LIMIT")
        updates = await self._read_evidence(state) if missing else {}
        if updates.get("status") == "HELD":
            return updates
        # Keep the original model-chosen anchors through the mandatory tool chain.
        built = await self._build_candidate({**state, **updates, "decision": decision})
        updates.update(built)
        if updates.get("status") == "HELD" or "candidate" not in built:
            return updates
        observed = await self._verify_candidate({**state, **updates})
        updates.update(observed)
        # Do not spend an extra model call to restate an independent success.
        # This CONTROL closure is distinguishable from a model's FINISH.
        if updates.get("status") != "HELD" and observed.get("best_verification"):
            current = {**state, **updates}
            if not self._unresolved_reviews(current):
                updates.update(await self._finish(current, action="CONTROL"))
        return updates

    async def _scoped_initial(self, state: _State) -> dict:
        if reason := self.tools.admission_hold():
            return _held(state, reason)
        if self._unresolved_reviews(state):
            return _held(state, "REVIEW_REQUIRED")
        root = state["scope"]["anchors"][0]
        return await self._build_and_verify({**state, "decision": {"action": "BUILD_AND_VERIFY", "target_ids": [root]}})

    async def _scoped_choose(self, state: _State) -> dict:
        if not state.get("candidate") or not state.get("verification"):
            return _held(state, "REPAIR_CODE_EVIDENCE_REQUIRED")
        observed = Verification.model_validate(state["verification"])
        if not observed.checks.source:
            return _held(state, "REPAIR_SOURCE_EVIDENCE_REQUIRED")
        if observed.repair_hold_reason:
            return _held(state, observed.repair_hold_reason)
        if observed.repair_library_ready is False or (observed.repair_library_ready is None and not observed.checks.components):
            return _held(state, "REPAIR_COMMON_LIBRARY_EVIDENCE_REQUIRED")
        if not observed.checks.compile or not observed.repairable_failures:
            return _held(state, "REPAIR_CODE_EVIDENCE_REQUIRED")
        if any(item.actual.kind == "UNEXPECTED_ROOT_EVENT" for item in observed.repairable_failures):
            return _held(state, "REPAIR_CODE_EVIDENCE_REQUIRED")
        targets = list(dict.fromkeys(item.nodeId for item in observed.repairable_failures))
        if not set(targets) <= set(state["scope"]["anchors"]) or state["scope"]["anchors"][0] in targets:
            return _held(state, "EVIDENCE_OUTSIDE_SCOPE")
        if len(targets) == 1:
            return {"decision": {"action": "REPAIR_CANDIDATE", "target_ids": targets}}
        if state["model_calls"] + 2 > state["limits"]["max_model_calls"] or _remaining(state) <= 0:
            return _held(state, "MODEL_CALL_LIMIT" if _remaining(state) > 0 else "TIME_LIMIT")
        started = monotonic()
        usage = {"model_calls": state["model_calls"] + 1}
        try:
            async with asyncio.timeout(_remaining(state)):
                decision = Decision.model_validate(await self.planner(_planner_context(state)))
        except ValueError:
            return _held(state, "INVALID_MODEL_DECISION", self._elapsed(state, started, usage))
        except TimeoutError:
            return _held(state, "TIME_LIMIT", self._elapsed(state, started, usage))
        except Exception:
            return _held(state, "MODEL_UNAVAILABLE", self._elapsed(state, started, usage))
        usage = self._elapsed(state, started, usage)
        if decision.action == "HOLD":
            return _held(state, "MODEL_REQUESTED_HOLD", usage, action="HOLD")
        if decision.action != "REPAIR_CANDIDATE" or not set(decision.target_ids) <= set(targets):
            return _held(state, "INVALID_MODEL_DECISION", usage)
        return {**usage, "decision": decision.model_dump(mode="json")}

    async def _scoped_apply(self, state: _State) -> dict:
        action = "REPAIR_CANDIDATE"
        if held := self._permit_tool(state, action, model=True):
            return held
        if state["limits"]["max_tool_calls"] - state["tool_calls"] < 2:
            return _held(state, "TOOL_CALL_LIMIT")
        started = monotonic()
        usage = {"model_calls": state["model_calls"] + 1, "tool_calls": state["tool_calls"] + 1}
        prior = Candidate.model_validate(state["candidate"])
        observed = Verification.model_validate(state["verification"])
        targets = state["decision"]["target_ids"]
        failures = [item for item in observed.repairable_failures if item.nodeId in targets]
        try:
            async with asyncio.timeout(_remaining(state)):
                patched = Candidate.model_validate(await self.tools.repair_candidate(
                    ConversionScope.model_validate(state["scope"]), prior, failures, _step_id(state, action)))
        except TimeoutError:
            return _held(state, "TIME_LIMIT", self._elapsed(state, started, usage), action=action)
        except Exception:
            return _held(state, "REPAIR_PATCH_UNAVAILABLE", self._elapsed(state, started, usage), action=action)
        usage = self._elapsed(state, started, usage)
        if patched.sha256 in state["seen_candidates"]:
            return _held(state, "REPAIR_NOT_VERIFIED", usage, action=action)
        proposed = {**state, **usage, "candidate": patched.model_dump(mode="json"), "verification": None,
                    "trace": _trace(state, action, "accepted", targets=targets, candidate_sha256=patched.sha256)}
        checked = {**proposed, **await self._verify_candidate(proposed)}
        if checked["status"] == "HELD":
            return {**checked, "candidate": state["candidate"], "verification": state["verification"]}
        after = Verification.model_validate(checked["verification"])
        after_checks = after.checks.model_dump()
        regress = any(value and not after_checks[key] for key, value in observed.checks.model_dump().items())
        worse_pixels = observed.pixel_difference is not None and (after.pixel_difference is None
                                                                  or after.pixel_difference > observed.pixel_difference)
        if regress or worse_pixels:
            return {**checked, **_held(checked, "REPAIR_REGRESSION"), "candidate": state["candidate"],
                    "verification": state["verification"], "best_candidate": None, "best_verification": None}
        if not after.passed:
            if (set(targets) <= set(after.repair_verified_targets) and after.checks.source and after.checks.compile
                    and after.repair_library_ready and after.repair_hold_reason is None):
                return {**checked, **_held(checked, "REPAIR_NOT_VERIFIED")}
            return {**checked, **_held(checked, "REPAIR_NOT_VERIFIED"), "candidate": state["candidate"],
                    "verification": state["verification"]}
        return {**checked, **await self._finish(checked, action="CONTROL")}

    async def _prepare_review(self, state: _State) -> dict:
        requested = state["decision"]["question_id"]
        scope = ConversionScope.model_validate(state["scope"])
        question = next((item for item in scope.review_questions if item.question_id == requested), None)
        if question is None or requested in state["review_resolutions"]:
            return _held(state, "REVIEW_QUESTION_UNAVAILABLE", action="REQUEST_REVIEW")
        request = ReviewRequest(request_id=_step_id(state, "REQUEST_REVIEW"), scope_sha256=scope.sha256,
                                expires_at=int(time()) + state["limits"]["review_ttl_seconds"], question=question)
        return {"status": "AWAITING_REVIEW", "decision": None, "review_request": request.model_dump(mode="json"),
                "trace": _trace(state, "REQUEST_REVIEW", "waiting", targets=[question.target_id])}

    @staticmethod
    def _validate_answer(request: ReviewRequest, answer: ReviewAnswer) -> None:
        if answer.request_id != request.request_id or answer.scope_sha256 != request.scope_sha256:
            raise ValueError("REVIEW_BINDING_MISMATCH")
        if time() >= request.expires_at:
            raise ValueError("REVIEW_EXPIRED")
        if answer.choice_id not in {item.choice_id for item in request.question.options}:
            raise ValueError("REVIEW_OPTION_INVALID")

    async def _review(self, state: _State) -> dict:
        # LangGraph can replay everything before interrupt. This node performs no I/O.
        request = ReviewRequest.model_validate(state["review_request"])
        response = interrupt(request.model_dump(mode="json"))
        choice = ReviewAnswer.model_validate(response)
        self._validate_answer(request, choice)
        return {"status": "RUNNING", "decision": None, "review_request": None,
                "review_resolutions": {**state["review_resolutions"], request.question.question_id: choice.choice_id},
                "candidate": None, "verification": None, "best_candidate": None, "best_verification": None,
                "seen_candidates": [],
                "trace": _trace(state, "REVIEW_RESPONSE", "recorded", targets=[request.question.target_id])}

    @staticmethod
    def _unresolved_reviews(state: _State):
        scope = ConversionScope.model_validate(state["scope"])
        return [question for question in scope.review_questions
                if question.required and question.question_id not in state["review_resolutions"]]

    async def _finish(self, state: _State, *, action: TraceAction = "FINISH") -> dict:
        if _remaining(state) <= 0:
            return _held(state, "TIME_LIMIT", action=action)
        if self._unresolved_reviews(state):
            return _held(state, "REVIEW_REQUIRED", action=action)
        if not state.get("best_candidate") or not state.get("best_verification"):
            return _held(state, "INDEPENDENT_VERIFICATION_REQUIRED", action=action)
        best = Candidate.model_validate(state["best_candidate"])
        verification = Verification.model_validate(state["best_verification"])
        if not verification.passed or verification.candidate_sha256 != best.sha256:
            return _held(state, "INDEPENDENT_VERIFICATION_REQUIRED", action=action)
        return {"status": "COMPLETED", "decision": None, "trace": _trace(state, action, "passed", candidate_sha256=best.sha256)}
