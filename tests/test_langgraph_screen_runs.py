"""Opt-in HTTP contract on real LangGraph; providers and browser evidence are controlled fixtures."""
import asyncio
import base64
from copy import deepcopy
import io
import os
from pathlib import Path
import tempfile
from time import monotonic
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from zipfile import ZipFile

try:
    import langgraph
except ModuleNotFoundError:
    raise unittest.SkipTest("install the opt-in requirements-langgraph.lock") from None

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sfdc_agent import langgraph_screen_runs as runs
from sfdc_agent import langgraph_screen_tools as tools
from sfdc_agent.managed_contracts import ExecutionResult
from sfdc_agent.paired_kiro_budget import PAIRED_KIRO_BUDGET_ENV
from sfdc_agent.strict_json import decode_json, encode_json
from test_screen_analysis_contract import direct_rest_analysis, request as execution_request


PREFIX = "/internal/v1/langgraph-screen"
TOKEN = "langgraph-unit-service-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
SOURCE = {"fileKey": "Fixture", "nodeId": "1:2", "version": "fixture-version"}
RELEASE = "nextbss-1.9-" + "b" * 64
PRIVATE_MESSAGE = "PRIVATE_FIXTURE_SOURCE_MUST_NEVER_BE_EXPOSED"
LIBRARY = {"schemaVersion": 1, "family": "NOVA_PUBLIC", "libraryVersion": "1.0.0", "descriptorSha256": "a" * 64,
           "contractSha256": "b" * 64, "moduleManifestSha256": "c" * 64, "tokenCssSha256": "d" * 64}


def request_payload(*, review=False, hard_gap=None):
    record, _ = direct_rest_analysis()
    record["analysis"]["mappings"] = [{"nodeId": "1:3", "label": PRIVATE_MESSAGE, "component": "Input"}]
    if review:
        record["analysis"]["issues"] = [dict(nodeId="1:3", code="SCREEN_PLANNING_CASE_TRIGGER_REVIEW")]
    if hard_gap:
        record["analysis"]["issues"] = [dict(nodeId="1:3", code=hard_gap, requiresReview=True)]
    value = execution_request(record)
    value["sourceReference"] += "&version-id=fixture-version"
    value["designManifestSha256"] = "f" * 64
    value["componentLibrary"] = LIBRARY
    return value


def artifact(name, value):
    value = value if isinstance(value, bytes) else encode_json(value)
    return {"name": name, "mediaType": "application/octet-stream", "base64": base64.b64encode(value).decode()}


def candidate(*, preview_name="managed-preview/manifest.json", source=None, review_handoff=False,
              event_status="passed", blocker=None, event_blocker=False, publishing_status="passed", library=LIBRARY):
    names = {"metadata": "managed-result-meta.json", "original": "managed-original-view.json",
             "deployment": "managed-deployment.json"}
    metadata = {"source": SOURCE if source is None else source, "standard": {"releaseId": RELEASE}, "entryName": "testScreen",
                "componentLibrary": library,
                "quality": {stage: {"status": "passed"} for stage in
                            ("source", "publishing", "technical", "interaction", "visual")}}
    metadata["quality"]["publishing"]["status"] = publishing_status
    verification = {"status": "passed"}
    original = {"visualVerification": {"status": "passed", "comparisonMode": "official", "pixels": {"changedRatio": 0.004}},
                "verification": verification, "inputEventVerification": {"status": event_status, "expectedCount": 1},
                "applyBlockers": [dict(nodeId="9:9", code=blocker, message=PRIVATE_MESSAGE)] if blocker else []}
    if review_handoff:
        original["handoff"] = PRIVATE_MESSAGE
    if event_blocker:
        original["applyBlockers"].append({"code": "DRAFT_INTERACTION_UNVERIFIED", "reason": "control-interaction"})
    preview_assets = {path: f"compiled fixture {path}".encode()
                      for path in ("index.html", "engine.mjs", "mount.mjs", "font.woff2")}
    digests = {path: tools.digest(data) for path, data in preview_assets.items()}
    manifest = {"version": 1, "previews": [{"key": "default", "assets": digests}]}
    output = {"lwc/testScreen/testScreen.js": b"fixture-bundle", "lwc/testScreen/testScreen.html": b"<template></template>"}
    deployment = {"componentLibrary": library, "entryName": "testScreen", "modules": [
        {"name": "testScreen", "role": "ENTRY", "dependencies": [],
         "files": [{"path": name, "sha256": tools.digest(data)} for name, data in output.items()]}]}
    return ExecutionResult.model_validate({"status": "COMPLETED", "title": PRIVATE_MESSAGE, "artifacts": [
        artifact(names["metadata"], metadata), artifact(names["original"], {"view": original}),
        artifact(names["deployment"], deployment), artifact(preview_name, manifest),
        artifact("source-reference.png", b"controlled reference fixture"),
        *(artifact(f"managed-preview/objects/{tools.digest(data)}", data) for data in preview_assets.values()),
        *(artifact(name, data) for name, data in output.items()),
        artifact("lwc/testScreen/../../other.js", b"not a download path"),
        artifact("analysis-secret.json", {"message": PRIVATE_MESSAGE}),
    ]})


async def planner(context):
    if not context.facts:
        return {"action": "READ_EVIDENCE", "target_ids": ["1:3"]}
    if context.scope.review_questions and not context.review_resolutions:
        return {"action": "REQUEST_REVIEW", "question_id": "source-condition"}
    if context.candidate is None:
        return {"action": "BUILD_CANDIDATE", "target_ids": ["1:3"]}
    if context.verification is None:
        return {"action": "VERIFY_CANDIDATE"}
    return {"action": "FINISH" if context.verification.passed else "HOLD"}


class LangGraphScreenRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"SFDC_LANGGRAPH_SCREEN_ROOT": str(self.root),
                                                  "SFDC_AGENT_EXECUTION_TOKEN": TOKEN}))
        self.preflight = self.enterContext(patch.object(runs, "preflight_checkpoint", new_callable=AsyncMock))
        self.enterContext(patch.object(runs, "_check_kiro_configuration"))
        self.enterContext(patch.object(runs, "_check_component_library_configuration"))
        self.plan = self.enterContext(patch.object(runs, "plan_with_kiro", AsyncMock(side_effect=planner)))
        self.worker = self.enterContext(patch.object(tools, "_execute", AsyncMock(return_value=candidate(review_handoff=True))))
        app = FastAPI()
        app.include_router(runs.router)
        self.client = await self.enterAsyncContext(AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver"))

    async def asyncTearDown(self):
        tasks = list(runs._tasks.values())
        if tasks:
            async with asyncio.timeout(3):
                await asyncio.gather(*tasks)

    @staticmethod
    def analysis_endpoint(value):
        return f"{PREFIX}/{value['analysisJobId']}/runs"

    async def start(self, value):
        return await self.client.post(self.analysis_endpoint(value), json={"request": value}, headers=HEADERS)

    async def get_run(self, base, expected, scope):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            result = await self.client.post(base + "/status", json={"executionScope": scope}, headers=HEADERS)
            self.assertEqual(result.status_code, 200, result.text)
            data = result.json()
            if data["status"] != "RUNNING" or expected == "RUNNING":
                self.assertEqual(data["status"], expected, data)
                return data
            await asyncio.sleep(0.01)
        self.fail(f"Graph did not reach {expected}")

    async def test_service_auth_and_opt_in_short_circuit_execution(self):
        value = request_payload()
        for headers, status in (({}, 401), ({"Authorization": "Bearer incorrect"}, 401),
                                ({**HEADERS, "Origin": "https://not-a-service.invalid"}, 403)):
            result = await self.client.post(self.analysis_endpoint(value), content=b"untrusted body", headers=headers)
            self.assertEqual(result.status_code, status, result.text)
        with patch.dict(os.environ, {"SFDC_LANGGRAPH_SCREEN_ROOT": ""}):
            denied = await self.client.get(PREFIX + "/capability", headers=HEADERS)
        self.assertEqual(denied.status_code, 404)
        available = await self.client.get(PREFIX + "/capability", headers=HEADERS)
        self.assertEqual(available.json(), {"available": True})
        self.assertEqual(available.headers["cache-control"], "no-store")
        self.preflight.assert_not_awaited()
        self.worker.assert_not_awaited()

    async def test_saved_source_preflight_and_version_guard_run_before_any_planner(self):
        value = request_payload()
        versionless = deepcopy(value)
        versionless["sourceReference"] = versionless["sourceReference"].split("&version-id")[0]
        unversioned = await self.start(versionless)
        self.assertEqual(unversioned.status_code, 422, unversioned.text)
        self.preflight.assert_not_awaited()
        self.preflight.side_effect = HTTPException(409, "LANGGRAPH_REANALYSIS_REQUIRED")
        stale = await self.start(value)
        self.assertEqual((stale.status_code, stale.json()["detail"]), (409, "LANGGRAPH_REANALYSIS_REQUIRED"))
        self.assertEqual(list(self.root.iterdir()), [])
        self.plan.assert_not_awaited()
        self.worker.assert_not_awaited()

    async def test_real_graph_scoped_trace_idempotent_start_and_verified_safe_zip(self):
        value = request_payload()
        started = await self.start(value)
        self.assertEqual(started.status_code, 202, started.text)
        data = started.json()
        base = f"{self.analysis_endpoint(value)}/{data['id']}"
        scope = value["executionScope"]
        result = await self.get_run(base, "COMPLETED", scope)
        self.assertEqual(result["schemaVersion"], 1)
        self.assertEqual([step["action"] for step in result["trace"]],
                         ["READ_EVIDENCE", "BUILD_CANDIDATE", "VERIFY_CANDIDATE", "FINISH"])
        self.assertEqual(result["trace"][0]["targetIds"], ["1:3"])
        self.assertEqual(result["metrics"]["modelCalls"], 5)
        self.assertEqual(result["metrics"]["toolCalls"], 3)
        self.assertTrue(result["verification"]["checks"]["compile"])
        self.assertTrue(result["candidate"]["downloadAvailable"])
        self.assertNotIn(PRIVATE_MESSAGE, repr(result))
        self.assertNotIn("artifact_id", repr(result))
        self.worker.assert_awaited_once()
        self.assertEqual(self.worker.await_args.kwargs["graph_focus"], ["1:3"])
        repeated = await self.start(value)
        self.assertEqual((repeated.status_code, repeated.json()["id"]), (200, data["id"]))
        self.preflight.assert_awaited_once()
        self.worker.assert_awaited_once()
        for field in ("tenantId", "workspaceId", "actorUserId"):
            foreign = {**scope, field: str(uuid4())}
            for suffix in ("/status", "/candidate"):
                denied = await self.client.post(base + suffix, json={"executionScope": foreign}, headers=HEADERS)
                self.assertEqual(denied.status_code, 404)
        source = await self.client.post(base + "/candidate", json={"executionScope": scope}, headers=HEADERS)
        self.assertEqual(source.status_code, 200, source.text if source.status_code != 200 else "")
        self.assertEqual(source.headers["content-type"], "application/zip")
        with ZipFile(io.BytesIO(source.content)) as archive:
            self.assertEqual(archive.namelist(), ["lwc/testScreen/testScreen.html", "lwc/testScreen/testScreen.js"])
            self.assertEqual(archive.read("lwc/testScreen/testScreen.js"), b"fixture-bundle")
        stored = next((self.root / data["id"]).glob("candidate-*.json"))
        stored.write_bytes(b"tampered")
        refused = await self.client.post(base + "/candidate", json={"executionScope": scope}, headers=HEADERS)
        self.assertEqual(refused.status_code, 404)

    async def test_paired_policy_routes_combined_action_without_changing_public_trace(self):
        value = request_payload()
        scope = value["executionScope"]
        regular = await self.start(value)
        await self.get_run(f"{self.analysis_endpoint(value)}/{regular.json()['id']}", "COMPLETED", scope)
        self.plan.reset_mock()
        self.worker.reset_mock()
        self.plan.side_effect = None
        self.plan.return_value = {"action": "BUILD_AND_VERIFY", "target_ids": ["1:3"]}
        budget = self.root / "paired-budget"
        budget.mkdir(mode=0o700)
        with patch.dict(os.environ, {PAIRED_KIRO_BUDGET_ENV: str(budget)}):
            started = await self.start(value)
            self.assertEqual(started.status_code, 202, started.text)
            self.assertNotEqual(started.json()["id"], regular.json()["id"])
            result = await self.get_run(f"{self.analysis_endpoint(value)}/{started.json()['id']}", "COMPLETED", scope)
        self.assertEqual(result["metrics"]["modelCalls"], 2)
        self.assertEqual([entry["action"] for entry in result["trace"]],
                         ["READ_EVIDENCE", "BUILD_CANDIDATE", "VERIFY_CANDIDATE", "CONTROL"])
        self.plan.assert_awaited_once()
        context = self.plan.await_args.args[0]
        self.assertTrue(context.paired_native_budget)
        self.assertEqual(context.remaining_model_calls, 3)
        self.worker.assert_awaited_once()

    def scoped_environment(self):
        budget = self.root / "scoped-budget"
        budget.mkdir(mode=0o700)
        return patch.dict(os.environ, {PAIRED_KIRO_BUDGET_ENV: str(budget), "SFDC_LANGGRAPH_SCOPED_REPAIR": "1"})

    async def test_missing_required_table_contract_holds_before_any_provider(self):
        value = request_payload(hard_gap="UNMAPPED_TABLE_SLOT")
        with self.scoped_environment():
            started = await self.start(value)
            self.assertEqual(started.status_code, 202, started.text)
            result = await self.get_run(f"{self.analysis_endpoint(value)}/{started.json()['id']}", "HELD", value["executionScope"])
        self.assertEqual(result["reason"], "REPAIR_COMMON_LIBRARY_EVIDENCE_REQUIRED")
        self.assertEqual(result["metrics"]["modelCalls"], 0)
        self.plan.assert_not_awaited()
        self.worker.assert_not_awaited()
        runs._check_kiro_configuration.assert_not_called()

    async def test_confirmed_browser_failure_sends_private_exact_draft_and_current_failed_event(self):
        value = request_payload()
        failure = {"code": "INPUT_ROOT_EVENT", "nodeId": "1:3", "expected": {"kind": "root-screenchange", "valueType": "string"},
                   "actual": {"kind": "ROOT_EVENT_MISSING"}}
        supplied = []

        async def execute(payload, *, graph_focus, graph_draft_output, graph_repair_path=None):
            record = decode_json(base64.b64decode(payload.analysis["bytes"]))["analysis"]
            raw_draft = "{" + ('\"draft\":\"retained exact fixture\"' if graph_repair_path is None else '\"draft\":\"patched fixture\"') + "}"
            receipt = {"schemaVersion": 1, "analysisDigest": record["digest"], "sourceDigest": record["sourceDigest"],
                       "scopeSha256": tools.digest(encode_json(payload.scopeReview)), "entryName": "testScreen",
                       "text": raw_draft, "sha256": tools.digest(raw_draft.encode()), "protocol": {"fixture": True},
                       "repairableFailures": [failure] if graph_repair_path is None else []}
            tools.save_json(graph_draft_output, receipt)
            supplied.append((graph_focus, receipt, decode_json(graph_repair_path.read_bytes()) if graph_repair_path else None))
            return (candidate(event_status="failed", event_blocker=True, publishing_status="review-required")
                    if graph_repair_path is None else candidate())

        self.worker.side_effect = execute
        with self.scoped_environment():
            started = await self.start(value)
            self.assertEqual(started.status_code, 202, started.text)
            base = f"{self.analysis_endpoint(value)}/{started.json()['id']}"
            result = await self.get_run(base, "COMPLETED", value["executionScope"])
            zipped = await self.client.post(base + "/candidate", json={"executionScope": value["executionScope"]}, headers=HEADERS)
        self.assertEqual(result["metrics"]["modelCalls"], 2)
        self.assertEqual([line["action"] for line in result["trace"]],
                         ["READ_EVIDENCE", "BUILD_CANDIDATE", "VERIFY_CANDIDATE", "REPAIR_CANDIDATE", "VERIFY_CANDIDATE", "CONTROL"])
        self.assertEqual([entry[0] for entry in supplied], [["1:2"], ["1:3"]])
        self.assertEqual(supplied[1][2], {"schemaVersion": 1, "previousDraft": supplied[0][1],
                                         "failures": [failure], "focus": ["1:3"]})
        self.assertNotIn("retained exact fixture", repr(result))
        self.assertEqual(zipped.status_code, 200)
        self.assertNotIn(b"retained exact fixture", zipped.content)
        self.plan.assert_not_awaited()

    async def test_repair_declined_without_trusted_draft_even_when_the_preview_reports_a_failure(self):
        value = request_payload()
        self.worker.return_value = candidate(event_status="failed")
        with self.scoped_environment():
            started = await self.start(value)
            base = f"{self.analysis_endpoint(value)}/{started.json()['id']}"
            result = await self.get_run(base, "HELD", value["executionScope"])
        self.assertEqual(result["reason"], "REPAIR_CODE_EVIDENCE_REQUIRED")
        self.assertEqual(result["metrics"]["modelCalls"], 1)
        self.assertNotIn("candidate", result)
        self.worker.assert_awaited_once()
        self.plan.assert_not_awaited()

    async def test_review_waits_without_generation_and_refuses_wrong_scope_or_replay(self):
        value = request_payload(review=True)
        scope = value["executionScope"]
        started = await self.start(value)
        self.assertEqual(started.status_code, 202, started.text)
        base = f"{self.analysis_endpoint(value)}/{started.json()['id']}"
        pending = await self.get_run(base, "WAITING_REVIEW", scope)
        receipt = pending["review"]
        self.assertEqual({row["id"] for row in receipt["choices"]}, {"inspect", "hold"})
        self.worker.assert_not_awaited()
        no_artifact = await self.client.post(base + "/candidate", json={"executionScope": scope}, headers=HEADERS)
        self.assertEqual(no_artifact.status_code, 404)
        answer = {"executionScope": scope, "requestId": receipt["id"], "scopeSha256": receipt["scopeSha256"], "choiceId": "inspect"}
        for alteration in ({"requestId": "c" * 64}, {"scopeSha256": "4" * 64}, {"choiceId": "invented"}):
            denied = await self.client.post(base + "/review", json=answer | alteration, headers=HEADERS)
            self.assertEqual((denied.status_code, denied.json()["detail"]), (409, "LANGGRAPH_REVIEW_CHANGED"))
        # Expired approvals are rejected before preflight or status mutation.
        with patch.object(runs, "time", return_value=4_000_000_000):
            expired = await self.client.post(base + "/review", json=answer, headers=HEADERS)
        self.assertEqual((expired.status_code, expired.json()["detail"]), (409, "LANGGRAPH_REVIEW_EXPIRED"))
        await self.get_run(base, "WAITING_REVIEW", scope)
        self.preflight.assert_awaited_once()
        accepted = await self.client.post(base + "/review", json=answer, headers=HEADERS)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        result = await self.get_run(base, "COMPLETED", scope)
        self.assertEqual(sum(step["action"] == "REVIEW_RESPONSE" for step in result["trace"]), 1)
        replayed = await self.client.post(base + "/review", json=answer, headers=HEADERS)
        self.assertEqual(replayed.status_code, 409)
        self.assertEqual(self.preflight.await_count, 2)
        self.worker.assert_awaited_once()


class LangGraphArtifactVerificationTests(unittest.TestCase):
    def verify(self, value):
        return tools.check_candidate(value, "a" * 64, "1:2", {"1:2", "1:3"}, SOURCE, RELEASE)

    def test_verifier_requires_exact_preview_name_and_source_binding(self):
        self.assertTrue(self.verify(candidate()).passed)
        wrong_path = self.verify(candidate(preview_name="managed-previews.json"))
        self.assertFalse(wrong_path.checks.compile)
        self.assertFalse(wrong_path.passed)
        wrong_source = self.verify(candidate(source=SOURCE | {"nodeId": "9:9"}))
        self.assertFalse(wrong_source.checks.source)
        self.assertFalse(wrong_source.passed)

    def test_declared_interaction_cannot_overrule_failed_input_probe_or_unresolved_source(self):
        missing_event = self.verify(candidate(event_status="failed"))
        self.assertFalse(missing_event.checks.browser)
        self.assertFalse(missing_event.checks.known_interactions)
        unresolved = self.verify(candidate(blocker="SCREEN_OPTION_SOURCE_REQUIRED"))
        self.assertFalse(unresolved.checks.known_interactions)
        self.assertFalse(unresolved.passed)
        self.assertNotIn("9:9", unresolved.model_dump_json())
        self.assertNotIn(PRIVATE_MESSAGE, unresolved.model_dump_json())
