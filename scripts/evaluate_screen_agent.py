#!/usr/bin/env python3
"""Matched model-free control-flow evaluation of the real LangGraph pilot.

Uses deterministic planner/verification fixtures. It does not measure Kiro,
Figma, LWC compilation, browser fidelity, or production latency.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter

from sfdc_agent.autonomous_conversion import (
    AutonomousConversion, Candidate, ConversionLimits, ConversionScope, Evidence, Finding, PlannerContext,
    ReviewAnswer, ReviewOption, ReviewQuestion, Verification, VerificationChecks,
)


BASE = "2:100"
FIXED_FALLBACK = "2:101"
TABLE_PROBE = "2:102"
REVIEW_TARGET = "2:103"
SHARED_LIMITS = ConversionLimits(max_model_calls=10, max_tool_calls=8, max_seconds=240.0)


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class ScreenFixture:
    name: str
    repair_target: str | None = None
    needs_review: bool = False
    unresolved: bool = False

    def scope(self) -> ConversionScope:
        questions = [ReviewQuestion(question_id="proposed-trigger", target_id=REVIEW_TARGET,
                                    prompt="Which author-approved popup trigger applies?", options=[
                                        ReviewOption(choice_id="empty", label="Empty text"),
                                        ReviewOption(choice_id="format", label="Invalid format"),
                                    ])] if self.needs_review else []
        return ConversionScope(job_id=self.name, workspace_id="fixture-workspace", source_sha256=digest(self.name),
                               release_sha256=digest("fixture-release"), anchors=[BASE, FIXED_FALLBACK, TABLE_PROBE, REVIEW_TARGET],
                               review_questions=questions)


class FixtureTools:
    def __init__(self, fixture: ScreenFixture):
        self.fixture = fixture
        self.outcomes = {}

    async def read_evidence(self, scope, target_ids, step_id):
        return [Evidence(target_id=node, evidence_sha256=digest(f"{scope.source_sha256}:{node}"),
                         summary="Controlled fixture provenance") for node in target_ids]

    async def build_candidate(self, scope, target_ids, previous, observations, review_resolutions, step_id):
        repairs_known_fault = self.fixture.repair_target is None or self.fixture.repair_target in target_ids
        review_satisfied = not self.fixture.needs_review or review_resolutions.get("proposed-trigger") == "empty"
        token = digest(f"{scope.source_sha256}:{repairs_known_fault}:{review_satisfied}")
        candidate = Candidate(artifact_id=f"candidate-{token[:16]}", sha256=token)
        self.outcomes[token] = repairs_known_fault and review_satisfied and not self.fixture.unresolved
        return candidate

    async def verify_candidate(self, scope, candidate, step_id):
        passed = self.outcomes[candidate.sha256]
        findings = [] if passed else [Finding(target_id=self.fixture.repair_target or REVIEW_TARGET,
                                              code="EVIDENCE_UNAVAILABLE" if self.fixture.unresolved else "PROBE_FAILED")]
        # The comparable gate signals are synthetic; this is not a pixel measurement.
        return Verification(candidate_sha256=candidate.sha256, checks=VerificationChecks(
            source=True, components=True, compile=True, browser=True, known_interactions=passed, visual=passed),
            findings=findings, pixel_difference=0.0 if passed else None)


class BrowserFixtureTools(FixtureTools):
    def __init__(self, fixture: ScreenFixture, browser_fixture: Path):
        super().__init__(fixture)
        self.browser_fixture = browser_fixture
        self.observations = []

    async def verify_candidate(self, scope, candidate, step_id):
        mode = "correct" if self.outcomes[candidate.sha256] else "missing"
        process = await asyncio.create_subprocess_exec("node", str(self.browser_fixture), mode,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            output, errors = await process.communicate()
        except asyncio.CancelledError:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        if process.returncode:
            raise RuntimeError("Browser fixture verification failed: " + errors.decode(errors="replace")[-500:])
        evidence = json.loads(output)
        if evidence.get("compiled") is not True or evidence.get("browserObserved") != 1:
            raise RuntimeError("Browser fixture did not compile and measure the exact input")
        self.observations.append(evidence)
        passed = evidence.get("status") == "passed"
        observed = evidence["check"]
        return Verification(candidate_sha256=candidate.sha256, checks=VerificationChecks(
            source=True, components=True, compile=evidence["compiled"], browser=True, known_interactions=passed, visual=True),
            findings=[] if passed else [Finding(target_id=observed["nodeId"], code=observed["reason"])],
            # The visual and original source gates remain controlled fixture values.
            pixel_difference=0.0 if passed else None)


def fixed_or_adaptive(choose_next_evidence: bool):
    async def planner(context: PlannerContext) -> dict:
        facts = {fact.target_id for fact in context.facts}
        if BASE not in facts:
            return {"action": "READ_EVIDENCE", "target_ids": [BASE]}
        review = next((question for question in context.scope.review_questions
                       if question.required and question.question_id not in context.review_resolutions), None)
        if review:
            return {"action": "REQUEST_REVIEW", "question_id": review.question_id}
        if not context.candidate:
            return {"action": "BUILD_CANDIDATE", "target_ids": [BASE]}
        if context.verification is None:
            return {"action": "VERIFY_CANDIDATE"}
        if context.verification.passed:
            return {"action": "FINISH"}
        if any(finding.code == "EVIDENCE_UNAVAILABLE" for finding in context.verification.findings):
            return {"action": "HOLD"}
        if sum(item.action == "BUILD_CANDIDATE" for item in context.trace) >= 2:
            return {"action": "HOLD"}
        target = context.verification.findings[0].target_id if choose_next_evidence else FIXED_FALLBACK
        if target not in facts:
            return {"action": "READ_EVIDENCE", "target_ids": [target]}
        return {"action": "BUILD_CANDIDATE", "target_ids": [BASE, target]}
    return planner


async def run(fixture: ScreenFixture, *, adaptive: bool, browser_fixture: Path | None = None) -> dict:
    scope = fixture.scope()
    tools = BrowserFixtureTools(fixture, browser_fixture) if browser_fixture else FixtureTools(fixture)
    agent = AutonomousConversion(fixed_or_adaptive(adaptive), tools, limits=SHARED_LIMITS)
    started = perf_counter()
    result = await agent.start(scope, f"{fixture.name}-{'adaptive' if adaptive else 'fixed'}")
    review_observed = result.status == "AWAITING_REVIEW"
    if request := result.review_request:
        result = await agent.resume(scope, f"{fixture.name}-{'adaptive' if adaptive else 'fixed'}", ReviewAnswer(
            request_id=request.request_id, scope_sha256=request.scope_sha256, choice_id="empty"))
    return {"status": result.status, "reason": result.hold_reason, "review_observed": review_observed,
            "simulated_model_slots": result.model_calls, "fixture_tool_calls": result.tool_calls,
            "local_graph_ms": round((perf_counter() - started) * 1000, 3),
            "steps": [{"action": entry.action, "outcome": entry.outcome, "target_ids": entry.target_ids} for entry in result.trace],
            **({"browser_observations": tools.observations} if isinstance(tools, BrowserFixtureTools) else {})}


async def evaluate(browser_fixture: Path | None = None) -> dict:
    fixtures = [ScreenFixture("normal"), ScreenFixture("fixed-probe-repair", repair_target=FIXED_FALLBACK),
                ScreenFixture("alternate-probe-repair", repair_target=TABLE_PROBE), ScreenFixture("author-review", needs_review=True),
                ScreenFixture("missing-authority", unresolved=True)]
    cases = []
    for fixture in fixtures:
        cases.append({"case": fixture.name, "fixed": await run(fixture, adaptive=False), "adaptive": await run(fixture, adaptive=True)})
    report = {"evaluation": "CONTROLLED_MODEL_FREE_GRAPH_REPLAY", "limits": SHARED_LIMITS.model_dump(),
              "provider_calls": 0, "figma_calls": 0, "org_writes": 0, "actual_lwc_accuracy_measured": False,
              "latency_scope": "Local LangGraph and fixture code only; not production latency",
              "comparison_scope": "Same synthetic planner/tool contract and budget; fixed vs diagnostic-driven next probe",
              "cases": cases}
    if browser_fixture:
        actual = ScreenFixture("synthetic-root-event", repair_target=TABLE_PROBE)
        fixed = await run(actual, adaptive=False, browser_fixture=browser_fixture)
        adaptive = await run(actual, adaptive=True, browser_fixture=browser_fixture)
        if fixed["status"] != "HELD" or adaptive["status"] != "COMPLETED" or not (
            fixed["browser_observations"] and len(adaptive["browser_observations"]) == 2
        ):
            raise RuntimeError("The controlled browser pair did not reach the expected measured gate")
        report["paired_chrome_fixture"] = {
            "scope": "Real LWC compile/Chrome input-event gate; synthetic source, candidates, model decisions and all other gates",
            "fixed": fixed, "adaptive": adaptive,
        }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser-fixture", type=Path)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(evaluate(args.browser_fixture.resolve() if args.browser_fixture else None)),
                     indent=2, ensure_ascii=False))
