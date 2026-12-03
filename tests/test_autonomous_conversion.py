import asyncio
import hashlib
import tempfile
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import patch

try:
    import langgraph
except ModuleNotFoundError:
    raise unittest.SkipTest("install the opt-in requirements-langgraph.lock") from None
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from sfdc_agent.autonomous_conversion import (
    AutonomousConversion, Candidate, ConversionLimits, ConversionScope, Evidence, Finding,
    RepairExpectation, RepairFailure, RepairObservation, ReviewAnswer, ReviewOption, ReviewQuestion, Verification,
    VerificationChecks,
)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def scope(**changes):
    fields = dict(job_id="sample-job", workspace_id="sample-space", source_sha256=digest("source"),
                  release_sha256=digest("release"), anchors=["2:1", "2:2"])
    return ConversionScope(**(fields | changes))


def checks(**changes):
    fields = dict(source=True, components=True, compile=True, browser=True, known_interactions=True, visual=True)
    return VerificationChecks(**(fields | changes))


def planner_for(*actions):
    decisions = deque(actions)

    async def planner(_):
        entry = decisions.popleft()
        if isinstance(entry, str):
            return {"action": entry}
        return entry
    return planner


READ = {"action": "READ_EVIDENCE", "target_ids": ["2:1"]}
BUILD = {"action": "BUILD_CANDIDATE", "target_ids": ["2:1"]}
PAIRED = ConversionLimits(max_model_calls=4, paired_native_budget=True)
SCOPED = ConversionLimits(max_model_calls=4, max_seconds=420, paired_native_budget=True, scoped_repair=True)


def build_and_verify(target):
    return {"action": "BUILD_AND_VERIFY", "target_ids": [target]}


class FakeTools:
    def __init__(self, verify=None):
        self.calls = []
        self.verify = verify
        self.candidates = []

    async def read_evidence(self, scope, target_ids, step_id):
        self.calls.append(("read", target_ids, step_id))
        return [Evidence(target_id=node, evidence_sha256=digest(node), summary="fixture private source") for node in target_ids]

    async def build_candidate(self, scope, target_ids, previous, observations, review_resolutions, step_id):
        self.calls.append(("build", target_ids, step_id))
        assert {item.target_id for item in observations} == set(target_ids)
        number = len(self.candidates) + 1
        candidate = Candidate(artifact_id=f"candidate-{number}", sha256=digest(f"screen-{number}"))
        self.candidates.append(candidate)
        return candidate

    async def verify_candidate(self, scope, candidate, step_id):
        self.calls.append(("verify", candidate.artifact_id, step_id))
        return self.verify(candidate) if self.verify else Verification(
            candidate_sha256=candidate.sha256, checks=checks(), pixel_difference=0.004)


def repair_failure(node="2:2", actual="ROOT_EVENT_MISSING"):
    return RepairFailure(code="INPUT_ROOT_EVENT", nodeId=node,
                         expected=RepairExpectation(kind="root-screenchange", valueType="string"),
                         actual=RepairObservation(kind=actual))


class ScopedTools(FakeTools):
    def __init__(self, *, admission=None, initial=None, patch=None):
        self.admission = admission
        self.initial = initial or {"checks": checks(browser=False, known_interactions=False),
                                   "repairable_failures": [repair_failure()]}
        self.patch = patch or {"checks": checks()}
        super().__init__(self.report)

    def admission_hold(self):
        return self.admission

    def report(self, candidate):
        fields = {"pixel_difference": 0.004} | (self.initial if candidate == self.candidates[0] else self.patch)
        return Verification(candidate_sha256=candidate.sha256, **fields)

    async def repair_candidate(self, scope, previous, failures, step_id):
        self.calls.append(("repair", previous.sha256, failures))
        patched = Candidate(artifact_id="patched", sha256=digest("patched-artifact"))
        self.candidates.append(patched)
        return patched


class ScopedRepairGraphTests(unittest.IsolatedAsyncioTestCase):
    async def test_admission_source_or_library_gap_uses_no_model(self):
        for reason in ("REPAIR_SOURCE_EVIDENCE_REQUIRED", "REPAIR_COMMON_LIBRARY_EVIDENCE_REQUIRED"):
            tools = ScopedTools(admission=reason)
            result = await AutonomousConversion(planner_for(), tools, limits=SCOPED).start(scope(), reason)
            self.assertEqual((result.status, result.hold_reason, result.model_calls), ("HELD", reason, 0))
            self.assertEqual(tools.calls, [])

    async def test_first_candidate_pass_uses_normal_builder_and_independent_gate(self):
        tools = ScopedTools(initial={"checks": checks()})
        result = await AutonomousConversion(planner_for(), tools, limits=SCOPED).start(scope(), "scoped-pass")
        self.assertEqual((result.status, result.model_calls), ("COMPLETED", 1))
        self.assertEqual([call[0] for call in tools.calls], ["read", "build", "verify"])
        self.assertEqual(result.best_candidate, tools.candidates[0])

    async def test_single_confirmed_failure_passes_exact_previous_candidate_to_patch_once(self):
        tools = ScopedTools()
        result = await AutonomousConversion(planner_for(), tools, limits=SCOPED).start(scope(), "scoped-patch")
        self.assertEqual((result.status, result.model_calls), ("COMPLETED", 2))
        self.assertEqual([call[0] for call in tools.calls], ["read", "build", "verify", "repair", "verify"])
        self.assertEqual(tools.calls[3], ("repair", tools.candidates[0].sha256, [repair_failure()]))
        self.assertEqual(result.best_candidate, tools.candidates[1])
        self.assertIn("REPAIR_CANDIDATE", [item.action for item in result.trace])

    async def test_scoped_planner_cannot_choose_a_full_regeneration_or_a_non_failing_node(self):
        initial = {"checks": checks(browser=False), "repairable_failures": [repair_failure(), repair_failure("2:3")]}
        for index, decision in enumerate(({"action": "BUILD_AND_VERIFY", "target_ids": ["2:1"]},
                                          {"action": "REPAIR_CANDIDATE", "target_ids": ["2:1"]},
                                          {"action": "REPAIR_CANDIDATE", "target_ids": ["2:3"]})):
            tools = ScopedTools(initial=initial)
            result = await AutonomousConversion(planner_for(decision), tools, limits=SCOPED).start(
                scope(anchors=["2:1", "2:2", "2:3"]), f"scoped-choice-{index}")
            if index == 2:
                self.assertEqual((result.status, result.model_calls), ("COMPLETED", 3))
                self.assertEqual(tools.calls[3][2], [repair_failure("2:3")])
            else:
                self.assertEqual((result.status, result.hold_reason, result.model_calls), ("HELD", "INVALID_MODEL_DECISION", 2))
                self.assertEqual([call[0] for call in tools.calls], ["read", "build", "verify"])

    async def test_unknown_mixed_evidence_and_focus_contamination_never_authorize_patch(self):
        cases = [({"checks": checks(components=False), "repairable_failures": [repair_failure()]},
                  "REPAIR_COMMON_LIBRARY_EVIDENCE_REQUIRED"),
                 ({"checks": checks(browser=False)}, "REPAIR_CODE_EVIDENCE_REQUIRED"),
                 ({"checks": checks(browser=False), "repairable_failures": [repair_failure(actual="UNEXPECTED_ROOT_EVENT")]},
                  "REPAIR_CODE_EVIDENCE_REQUIRED"),
                 ({"checks": checks(browser=False), "repairable_failures": [repair_failure()],
                   "repair_hold_reason": "REPAIR_SOURCE_EVIDENCE_REQUIRED"}, "REPAIR_SOURCE_EVIDENCE_REQUIRED")]
        for index, (initial, reason) in enumerate(cases):
            tools = ScopedTools(initial=initial)
            result = await AutonomousConversion(planner_for(), tools, limits=SCOPED).start(scope(), f"scoped-hold-{index}")
            self.assertEqual((result.status, result.hold_reason, result.model_calls), ("HELD", reason, 1))
            self.assertEqual([call[0] for call in tools.calls], ["read", "build", "verify"])

    async def test_patch_regression_retains_previous_verification_and_no_download_candidate(self):
        tools = ScopedTools(patch={"checks": checks(), "pixel_difference": 0.0041})
        result = await AutonomousConversion(planner_for(), tools, limits=SCOPED).start(scope(), "scoped-regression")
        self.assertEqual((result.status, result.hold_reason, result.model_calls), ("HELD", "REPAIR_REGRESSION", 2))
        self.assertEqual(result.verification.candidate_sha256, tools.candidates[0].sha256)
        self.assertFalse(result.verification.checks.browser)
        self.assertIsNone(result.best_candidate)

    async def test_code_patch_can_be_preserved_privately_while_global_visual_gate_stays_held(self):
        tools = ScopedTools(initial={"checks": checks(components=False, browser=False, visual=False),
                                     "repair_library_ready": True, "repairable_failures": [repair_failure()]},
                            patch={"checks": checks(components=False, visual=False), "repair_library_ready": True,
                                   "repair_verified_targets": ["2:2"]})
        result = await AutonomousConversion(planner_for(), tools, limits=SCOPED).start(scope(), "partial-patch")
        self.assertEqual((result.status, result.hold_reason, result.model_calls), ("HELD", "REPAIR_NOT_VERIFIED", 2))
        self.assertEqual(result.verification.candidate_sha256, tools.candidates[1].sha256)
        self.assertTrue(result.verification.checks.browser)
        self.assertFalse(result.verification.checks.visual)
        self.assertIsNone(result.best_candidate)


class AutonomousConversionGraphTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_directs_real_graph_and_only_verifier_can_certify(self):
        tools = FakeTools()
        agent = AutonomousConversion(planner_for(READ, BUILD, "VERIFY_CANDIDATE", "FINISH"), tools)
        result = await agent.start(scope(), "graph-a")
        self.assertEqual(result.status, "COMPLETED")
        self.assertEqual([item.action for item in result.trace], ["READ_EVIDENCE", "BUILD_CANDIDATE", "VERIFY_CANDIDATE", "FINISH"])
        self.assertEqual((result.model_calls, result.tool_calls), (5, 3))
        self.assertEqual(result.best_candidate, tools.candidates[0])
        self.assertTrue(result.verification.passed)
        self.assertNotIn("fixture private source", result.model_dump_json())
        with self.assertRaisesRegex(ValueError, "THREAD_ALREADY_STARTED"):
            await agent.start(scope(), "graph-a")

    async def test_invalid_action_and_out_of_scope_targets_stop_before_tools(self):
        checks_to_run = [({"action": "PUBLISH_ORG"}, "INVALID_MODEL_DECISION"),
                         ({"action": "FINISH", "passed": True}, "INVALID_MODEL_DECISION"),
                         ({"action": "READ_EVIDENCE", "target_ids": ["9:9"]}, "EVIDENCE_OUTSIDE_SCOPE"),
                         (BUILD, "EVIDENCE_REQUIRED"), ("FINISH", "INDEPENDENT_VERIFICATION_REQUIRED")]
        for count, (value, error) in enumerate(checks_to_run):
            with self.subTest(value=value):
                tools = FakeTools()
                result = await AutonomousConversion(planner_for(value), tools).start(scope(), f"denied-{count}")
                self.assertEqual((result.status, result.hold_reason), ("HELD", error))
                self.assertEqual(tools.calls, [])

    async def test_matching_pixel_ratio_cannot_overrule_a_regression_or_mismatched_digest(self):
        def report(candidate):
            if candidate.artifact_id == "candidate-2":
                return Verification(candidate_sha256=candidate.sha256, checks=checks(browser=False), pixel_difference=0.0,
                                    findings=[Finding(target_id="2:1", code="NATIVE_INPUT_REGRESSION")])
            return Verification(candidate_sha256=candidate.sha256, checks=checks(), pixel_difference=0.004)
        tools = FakeTools(report)
        result = await AutonomousConversion(
            planner_for(READ, BUILD, "VERIFY_CANDIDATE", BUILD, "VERIFY_CANDIDATE", "FINISH"), tools).start(scope(), "regression")
        self.assertEqual(result.status, "COMPLETED")
        self.assertEqual(result.best_candidate, tools.candidates[0])
        self.assertEqual(result.verification.pixel_difference, 0.004)
        self.assertIn("failed", [item.outcome for item in result.trace])
        wrong = FakeTools(lambda _: Verification(candidate_sha256=digest("other"), checks=checks(), pixel_difference=0.0))
        unbound = await AutonomousConversion(planner_for(READ, BUILD, "VERIFY_CANDIDATE"), wrong).start(scope(), "unbound")
        self.assertEqual((unbound.status, unbound.hold_reason), ("HELD", "VERIFICATION_BINDING_MISMATCH"))
        self.assertIsNone(unbound.best_candidate)

    async def test_compiler_and_other_checks_are_not_interchangeable(self):
        tools = FakeTools(lambda candidate: Verification(candidate_sha256=candidate.sha256,
            checks=checks(), findings=[Finding(target_id="2:2", code="OPTION_SOURCE_UNKNOWN")], pixel_difference=0.0))
        result = await AutonomousConversion(planner_for(READ, BUILD, "VERIFY_CANDIDATE", "FINISH"), tools).start(scope(), "blockers")
        self.assertEqual(result.status, "HELD")
        self.assertFalse(result.verification.passed)

    async def test_required_review_cannot_be_skipped_after_passing_verifier(self):
        question = ReviewQuestion(question_id="trigger", target_id="2:2", prompt="검토할 조건을 선택하세요.",
                                  options=[ReviewOption(choice_id="blank", label="미입력"), ReviewOption(choice_id="invalid", label="형식 오류")])
        result = await AutonomousConversion(planner_for(READ, BUILD, "VERIFY_CANDIDATE", "FINISH"), FakeTools()).start(
            scope(review_questions=[question]), "review-required")
        self.assertEqual((result.status, result.hold_reason), ("HELD", "REVIEW_REQUIRED"))

    async def test_durable_human_review_requires_pinned_scope_and_option(self):
        question = ReviewQuestion(question_id="trigger", target_id="2:2", prompt="검토할 조건을 선택하세요.",
                                  options=[ReviewOption(choice_id="blank", label="미입력"), ReviewOption(choice_id="invalid", label="형식 오류")])
        trusted = scope(review_questions=[question])
        tools = FakeTools()
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "graph.sqlite")
            request = {"action": "REQUEST_REVIEW", "question_id": "trigger"}
            async with AsyncSqliteSaver.from_conn_string(database) as saver:
                running = AutonomousConversion(planner_for(READ, request), tools, checkpointer=saver)
                waiting = await running.start(trusted, "review-thread")
            self.assertEqual(waiting.status, "AWAITING_REVIEW")
            self.assertEqual([row[0] for row in tools.calls], ["read"])
            self.assertEqual(waiting.model_calls, 2)
            fact = waiting.review_request
            answer = ReviewAnswer(request_id=fact.request_id, scope_sha256=fact.scope_sha256, choice_id="blank")
            async with AsyncSqliteSaver.from_conn_string(database) as saver:
                follow = AutonomousConversion(planner_for(BUILD, "VERIFY_CANDIDATE", "FINISH"), tools, checkpointer=saver)
                with self.assertRaisesRegex(ValueError, "SCOPE_CHANGED"):
                    await follow.resume(scope(workspace_id="another-workspace", review_questions=[question]), "review-thread", answer)
                stale = answer.model_copy(update={"request_id": digest("stale")})
                with self.assertRaisesRegex(ValueError, "REVIEW_BINDING_MISMATCH"):
                    await follow.resume(trusted, "review-thread", stale)
                unknown = answer.model_copy(update={"choice_id": "made-up"})
                with self.assertRaisesRegex(ValueError, "REVIEW_OPTION_INVALID"):
                    await follow.resume(trusted, "review-thread", unknown)
                with patch("sfdc_agent.autonomous_conversion.time", return_value=fact.expires_at):
                    with self.assertRaisesRegex(ValueError, "REVIEW_EXPIRED"):
                        await follow.resume(trusted, "review-thread", answer)
                self.assertEqual((await follow.inspect(trusted, "review-thread")).status, "AWAITING_REVIEW")
                completed = await follow.resume(trusted, "review-thread", answer)
                self.assertEqual(completed.status, "COMPLETED")
                self.assertEqual([row[0] for row in tools.calls], ["read", "build", "verify"])
                with self.assertRaisesRegex(ValueError, "REVIEW_NOT_PENDING"):
                    await follow.resume(trusted, "review-thread", answer)

    async def test_budgets_count_decision_and_candidate_model_calls(self):
        tools = FakeTools()
        result = await AutonomousConversion(planner_for(READ, BUILD), tools, limits=ConversionLimits(max_model_calls=2)).start(
            scope(), "small-budget")
        self.assertEqual((result.status, result.hold_reason, result.model_calls, result.tool_calls), ("HELD", "MODEL_CALL_LIMIT", 2, 1))
        self.assertEqual([row[0] for row in tools.calls], ["read"])

    async def test_native_four_call_ceiling_supports_two_model_directed_attempts(self):
        def verify(candidate):
            passed = candidate.artifact_id == "candidate-2"
            return Verification(candidate_sha256=candidate.sha256, checks=checks(known_interactions=passed),
                                pixel_difference=0.004)

        tools = FakeTools(verify)
        result = await AutonomousConversion(planner_for(build_and_verify("2:1"), build_and_verify("2:2")), tools,
                                            limits=PAIRED).start(scope(), "four-call-repair")
        self.assertEqual((result.status, result.model_calls, result.tool_calls), ("COMPLETED", 4, 6))
        self.assertEqual(result.best_candidate, tools.candidates[1])
        self.assertEqual([(row.action, row.outcome) for row in result.trace], [
            ("READ_EVIDENCE", "recorded"), ("BUILD_CANDIDATE", "accepted"), ("VERIFY_CANDIDATE", "failed"),
            ("READ_EVIDENCE", "recorded"), ("BUILD_CANDIDATE", "accepted"), ("VERIFY_CANDIDATE", "passed"),
            ("CONTROL", "passed"),
        ])

    async def test_paired_mode_never_pays_for_a_finalize_or_accepts_an_unverified_candidate(self):
        passed = await AutonomousConversion(planner_for(build_and_verify("2:1")), FakeTools(),
                                            limits=PAIRED).start(scope(), "fast-pass")
        self.assertEqual((passed.status, passed.model_calls, passed.tool_calls), ("COMPLETED", 2, 3))
        tools = FakeTools(lambda candidate: Verification(candidate_sha256=candidate.sha256, checks=checks(browser=False),
                                                         pixel_difference=0))
        failed = await AutonomousConversion(planner_for(build_and_verify("2:1"), build_and_verify("2:2")), tools,
                                            limits=PAIRED).start(scope(), "four-call-hold")
        self.assertEqual((failed.status, failed.hold_reason, failed.model_calls), ("HELD", "MODEL_CALL_LIMIT", 4))
        self.assertIsNone(failed.best_candidate)

    async def test_paired_compound_action_is_scoped_and_cannot_bypass_required_review(self):
        denial_cases = [(ConversionLimits(), "2:1", "INVALID_MODEL_DECISION"), (PAIRED, "9:9", "EVIDENCE_OUTSIDE_SCOPE")]
        for index, (limits, target, reason) in enumerate(denial_cases):
            tools = FakeTools()
            result = await AutonomousConversion(planner_for(build_and_verify(target)), tools,
                                                limits=limits).start(scope(), f"paired-denied-{index}")
            self.assertEqual((result.status, result.hold_reason, tools.calls), ("HELD", reason, []))
        question = ReviewQuestion(question_id="trigger", target_id="2:2", prompt="검토할 조건을 선택하세요.",
                                  options=[ReviewOption(choice_id="blank", label="미입력"),
                                           ReviewOption(choice_id="invalid", label="형식 오류")])
        request = {"action": "REQUEST_REVIEW", "question_id": "trigger"}
        runner = AutonomousConversion(planner_for(build_and_verify("2:1"), request), FakeTools(), limits=PAIRED)
        result = await runner.start(scope(review_questions=[question]), "paired-review")
        self.assertEqual((result.status, result.model_calls), ("AWAITING_REVIEW", 3))
        self.assertEqual(result.review_request.question, question)

    async def test_provider_timeout_stops_and_discards_provider_body(self):
        async def planner(_):
            await asyncio.sleep(10)
        result = await AutonomousConversion(planner, FakeTools(), limits=ConversionLimits(max_seconds=0.02)).start(scope(), "slow")
        self.assertEqual((result.status, result.hold_reason, result.model_calls), ("HELD", "TIME_LIMIT", 1))

        async def failing(_):
            raise RuntimeError("provider-internal-details")
        result = await AutonomousConversion(failing, FakeTools()).start(scope(), "provider-failure")
        self.assertEqual(result.hold_reason, "MODEL_UNAVAILABLE")
        self.assertNotIn("provider-internal-details", result.model_dump_json())
