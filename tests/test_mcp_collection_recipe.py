"""Synthetic same-source recipe comparisons; no provider, Figma or OAuth calls."""

import base64
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

from sfdc_agent.kiro_headless import SessionError
from sfdc_agent.kiro_mcp import FigmaToolPolicy, KiroMcpReader
from sfdc_agent.managed_figma_mcp import Collection, SnapshotStore
from sfdc_agent.figma_mcp_connections import ConnectionScope
from sfdc_agent.mcp_collection_recipe import (
    CORE_RECIPE_ID, ENRICHED_RECIPE_ID, collection_recipe, collection_recipe_receipt, require_collection_recipe_evidence,
)

MODULE = "sfdc_agent.kiro_mcp"
SERVER = "figma_" + "a" * 32
REFERENCE = {"fileKey": "FixtureFile", "nodeId": "1:2"}
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVR4nGNgAAIAAAUAAXpeqz8AAAAASUVORK5CYII="
CORE_OUTPUTS = {
    "get_metadata": {"content": [{"type": "text", "text": '<frame id="1:2" width="200" height="100"><instance id="1:3"/></frame>'}]},
    "get_design_context": {"content": [{"type": "text", "text": '<div style="width:200px">PRIVATE_SOURCE_COPY</div>'}]},
    "get_screenshot": {"content": [{"type": "image", "mimeType": "image/png", "data": PNG}]},
}
EXTRA_OUTPUTS = {
    "get_variable_defs": {"content": [{"type": "text", "text": '{"Color/Brand":"#005ABC","Spacing/Card":24}'}]},
    "get_code_connect_map": {"content": [{"type": "text", "text": '{"1:3":{"componentName":"Button","source":"src/PRIVATE_PATH.jsx"}}'}]},
}
SCOPE = ConnectionScope(tenantId="00000000-0000-0000-0000-000000000001",
                        workspaceId="00000000-0000-0000-0000-000000000002",
                        actorUserId="00000000-0000-0000-0000-000000000003")


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def wire(method, params):
    raw = encode({"jsonrpc": "2.0", "method": method, "params": params})
    return {"sha256": sha256(raw).hexdigest(), "jsonlBase64": base64.b64encode(raw).decode()}


def permission(name, arguments, call_id):
    return {"toolCall": {"toolCallId": call_id, "rawInput": arguments},
            "options": [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}],
            "_meta": {"kiro": {"mcpTool": {"version": 1, "identity": {"serverName": SERVER, "toolName": name}}}}}


def complete(reader, name, output, arguments=None):
    arguments = {**REFERENCE, **(arguments or {})}
    call_id = "source-" + name
    granted = permission(name, arguments, call_id)
    assert reader.policy.permission(granted)["outcome"]["optionId"] == "yes"
    reader.wire_transcript.append(wire("session/request_permission", granted))
    for event in [{"sessionUpdate": "tool_call", "toolCallId": call_id, "rawInput": arguments},
                  {"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": "completed", "rawOutput": deepcopy(output)}]:
        reader.policy.update(event)
        reader.wire_transcript.append(wire("session/update", {"sessionId": "fixture-session", "update": event}))


def snapshot(recipe_id=ENRICHED_RECIPE_ID, *, extras=None):
    reader = KiroMcpReader(home=Path("/fixture"), work=Path("/fixture"), server=SERVER,
                           file_key=REFERENCE["fileKey"], node_id=REFERENCE["nodeId"], key="fixture", recipe_id=recipe_id)
    for name, output in {**CORE_OUTPUTS, **(EXTRA_OUTPUTS if extras is None else extras)}.items():
        complete(reader, name, output)
    identity = {**REFERENCE, **({"collectionRecipeId": recipe_id} if recipe_id != CORE_RECIPE_ID else {})}
    return {"identity": identity, "collectionRecipe": reader.recipe.pin(), "toolEvidence": reader.policy.evidence(),
            "rawTranscript": reader.policy.transcript, "rawWireTranscript": reader.wire_transcript}


def missing_schema(value, name):
    identifier = f"tool::{SERVER}::{name}"
    call = {"sessionUpdate": "tool_call_update", "toolCallId": "schema-" + name, "status": "completed",
            "rawInput": {"id": identifier}, "_meta": {"kiro": {"toolOrigin": "default"}},
            "rawOutput": {"message": json.dumps({"loaded": [], "not_found": [identifier]})}}
    value["rawTranscript"].append({"event": "tool", "value": call})
    value["rawWireTranscript"].append(wire("session/update", {"sessionId": "fixture-session", "update": call}))


class McpCollectionRecipeTests(unittest.TestCase):
    def test_recipe_pins_are_versioned_and_request_cannot_supply_an_arbitrary_plan(self):
        self.assertEqual(collection_recipe(CORE_RECIPE_ID).digest, "36715449e3dc35ca5a5efeec2d42733765753805e48fe5f27138ebfa4393c5d7")
        self.assertEqual(collection_recipe(ENRICHED_RECIPE_ID).digest, "3085f8eebd295345e5ead6c82ec91df6f6874408c0942688fcdd0248f2b911a5")
        self.assertEqual(Collection(**REFERENCE).recipeId, CORE_RECIPE_ID)
        self.assertEqual(Collection(**REFERENCE, recipeId=ENRICHED_RECIPE_ID).recipeId, ENRICHED_RECIPE_ID)
        for fields in [{"recipeId": "arbitrary"}, {"recipeId": None}, {"recipeSha256": "a" * 64}]:
            with self.assertRaises(ValidationError):
                Collection(**REFERENCE, **fields)

    def test_same_raw_source_adds_two_observed_evidence_categories_without_promotion(self):
        baseline = snapshot(CORE_RECIPE_ID, extras={})
        candidate = snapshot()
        before = deepcopy(candidate)
        receipt = collection_recipe_receipt(candidate)
        self.assertEqual([item["status"] for item in collection_recipe_receipt(baseline)["supplemental"]], ["NOT_REQUESTED"] * 2)
        self.assertEqual([item["status"] for item in receipt["supplemental"]], ["OBSERVED"] * 2)
        self.assertEqual(candidate["toolEvidence"][:3], baseline["toolEvidence"])
        self.assertEqual(candidate, before)
        self.assertFalse(receipt["historicalRevisionVerified"])
        self.assertFalse(receipt["comparisonPromotionAllowed"])
        self.assertEqual(receipt["authoredCompleteness"], "NOT_PROVEN")
        for observed, call in zip(receipt["supplemental"], candidate["toolEvidence"][3:]):
            self.assertEqual(observed["outputs"][0]["sha256"], sha256(encode(call["output"])).hexdigest())
        public = json.dumps(receipt)
        for secret in ["PRIVATE_SOURCE_COPY", "PRIVATE_PATH", "#005ABC", "FixtureFile"]:
            self.assertNotIn(secret, public)

    def test_empty_response_and_missing_attempt_are_distinct(self):
        value = snapshot(extras={"get_variable_defs": {"content": [{"type": "text", "text": "{}"}]}})
        receipt = collection_recipe_receipt(value)
        self.assertEqual([item["status"] for item in receipt["supplemental"]], ["OBSERVED_EMPTY", "NOT_OBSERVED"])
        self.assertEqual(value["toolEvidence"][-1]["output"]["content"][0]["text"], "{}")
        with self.assertRaises(ValueError): require_collection_recipe_evidence(value)
        baseline = snapshot(CORE_RECIPE_ID, extras={})
        self.assertEqual(require_collection_recipe_evidence(baseline)["id"], CORE_RECIPE_ID)

    def test_not_supported_requires_exact_host_schema_bound_to_unchanged_raw_wire(self):
        value = snapshot(extras={})
        missing_schema(value, "get_variable_defs")
        self.assertEqual(collection_recipe_receipt(value)["supplemental"][0]["status"], "NOT_SUPPORTED")
        missing_schema(value, "get_code_connect_map")
        self.assertEqual([item["status"] for item in require_collection_recipe_evidence(value)["supplemental"]], ["NOT_SUPPORTED"] * 2)
        tampered = deepcopy(value); tampered["rawWireTranscript"][-1]["sha256"] = "0" * 64
        self.assertEqual(collection_recipe_receipt(tampered)["supplemental"][0]["status"], "NOT_OBSERVED")
        narration = snapshot(extras={}); narration["rawTranscript"].append({"event": "model", "text": "get_variable_defs is not supported"})
        self.assertEqual(collection_recipe_receipt(narration)["supplemental"][0]["status"], "NOT_OBSERVED")

    def test_supplemental_wrong_nodes_quota_errors_and_truncation_stay_failed(self):
        policy = FigmaToolPolicy(SERVER, "FixtureFile", "1:2")
        policy.nodes.add("1:3")
        policy.supplemental_only = True
        self.assertEqual(policy.permission(permission("get_variable_defs", {**REFERENCE, "nodeId": "1:3"}, "child"))["outcome"]["optionId"], "no")
        self.assertEqual(policy.permission(permission("get_variable_defs", {**REFERENCE, "nodeIds": ["1:3"]}, "extra"))["outcome"]["optionId"], "no")
        self.assertEqual(policy.permission(permission("get_metadata", REFERENCE, "substitute"))["outcome"]["optionId"], "no")
        for status, output, code in [("failed", {"response": "You've reached the Figma MCP tool call limit for your View seat."}, "FIGMA_MCP_RATE_LIMITED"),
                                     ("completed", {"isError": True, "content": []}, "FIGMA_MCP_EVIDENCE_INCOMPLETE")]:
            policy = FigmaToolPolicy(SERVER, "FixtureFile", "1:2")
            policy.permission(permission("get_variable_defs", REFERENCE, "source"))
            with self.assertRaises(SessionError) as failure:
                policy.update({"sessionUpdate": "tool_call_update", "toolCallId": "source", "rawInput": REFERENCE,
                               "status": status, "rawOutput": output})
            self.assertEqual(failure.exception.code, code)
        value = snapshot(); value["toolEvidence"][-1]["output"]["truncated"] = True
        with self.assertRaises(ValueError): collection_recipe_receipt(value)
        value = snapshot(); value["toolEvidence"][-1]["input"]["nodeId"] = "9:9"
        with self.assertRaises(ValueError): collection_recipe_receipt(value)

    def test_core_preserves_metadata_descendant_permissions_but_enrichment_remains_root_only(self):
        policy = FigmaToolPolicy(SERVER, "FixtureFile", "1:2")
        policy.nodes.add("1:3")
        arguments = {**REFERENCE, "nodeId": "1:3", "clientFrameworks": "LWC"}
        self.assertEqual(policy.permission(permission("get_variable_defs", arguments, "legacy-child"))["outcome"]["optionId"], "yes")
        self.assertEqual(policy.permission(permission("get_variable_defs", {**REFERENCE, "nodeId": "9:9"}, "unknown"))["outcome"]["optionId"], "no")
        policy.supplemental_only = True
        self.assertEqual(policy.permission(permission("get_variable_defs", arguments, "new-child"))["outcome"]["optionId"], "no")
        self.assertEqual(policy.permission(permission("get_variable_defs", REFERENCE, "new-root"))["outcome"]["optionId"], "yes")
        self.assertEqual(policy.permission(permission("get_variable_defs", {**REFERENCE, "clientFrameworks": "LWC"}, "extra"))["outcome"]["optionId"], "no")

    def test_legacy_child_evidence_remains_raw_only_and_does_not_count_as_a_root_read(self):
        value = snapshot(CORE_RECIPE_ID, extras={}); del value["collectionRecipe"]
        child = {"callId": "legacy-child", "name": "get_variable_defs", "status": "completed",
                 "input": {**REFERENCE, "nodeId": "1:3"}, "output": deepcopy(EXTRA_OUTPUTS["get_variable_defs"])}
        value["toolEvidence"].append(child)
        original = deepcopy(value)
        receipt = require_collection_recipe_evidence(value)
        self.assertEqual(receipt["status"], "LEGACY_UNPINNED")
        self.assertIsNone(receipt["id"])
        self.assertEqual(receipt["supplemental"][0]["status"], "NOT_REQUESTED")
        self.assertEqual(receipt["supplemental"][0]["callCount"], 0)
        self.assertEqual(receipt["rawOnlySupplemental"][0]["status"], "NON_ROOT_RAW_ONLY")
        self.assertEqual(receipt["rawOnlySupplemental"][0]["callCount"], 1)
        self.assertEqual(value, original)
        for change in ({"nodeId": "9:9"}, {"fileKey": "OtherFile"}):
            invalid = deepcopy(value); invalid["toolEvidence"][-1]["input"].update(change)
            with self.assertRaises(ValueError): collection_recipe_receipt(invalid)
        with tempfile.TemporaryDirectory() as directory:
            store = SnapshotStore(Path(directory).resolve(), SCOPE, "legacy-child-job", "FixtureFile", "1:2")
            del value["identity"]
            saved = store.save(value)
            path = store.root / (saved["snapshotId"] + ".json")
            before = path.read_bytes()
            self.assertEqual(store.load()["toolEvidence"], value["toolEvidence"])
            self.assertEqual(path.read_bytes(), before)

    def test_incidental_child_calls_do_not_replace_the_candidates_two_root_outcomes(self):
        value = snapshot(extras={})
        for name, output in EXTRA_OUTPUTS.items():
            value["toolEvidence"].append({"callId": "child-" + name, "name": name, "status": "completed",
                "input": {**REFERENCE, "nodeId": "1:3"}, "output": deepcopy(output)})
        receipt = collection_recipe_receipt(value)
        self.assertEqual([entry["callCount"] for entry in receipt["supplemental"]], [0, 0])
        self.assertEqual([entry["status"] for entry in receipt["supplemental"]], ["NOT_OBSERVED"] * 2)
        with self.assertRaises(ValueError): require_collection_recipe_evidence(value)
        full = snapshot(); full["toolEvidence"].extend(value["toolEvidence"][3:])
        completed = require_collection_recipe_evidence(full)
        self.assertEqual([entry["callCount"] for entry in completed["supplemental"]], [1, 1])
        self.assertEqual([entry["callCount"] for entry in completed["rawOnlySupplemental"]], [1, 1])

    def test_raw_only_descendant_scope_must_be_connected_to_the_selected_metadata(self):
        value = snapshot(CORE_RECIPE_ID, extras={})
        value["toolEvidence"].append({"callId": "grandchild", "name": "get_variable_defs", "status": "completed",
            "input": {**REFERENCE, "nodeId": "1:4"}, "output": deepcopy(EXTRA_OUTPUTS["get_variable_defs"])})
        with self.assertRaises(ValueError): collection_recipe_receipt(value)
        value["toolEvidence"].append({"callId": "child-metadata", "name": "get_metadata", "status": "completed",
            "input": {**REFERENCE, "nodeId": "1:3"}, "output": {"content": [{"type": "text", "text":
                '<frame id="1:3"><text id="1:4"/></frame>'}]}})
        receipt = require_collection_recipe_evidence(value)
        self.assertEqual(receipt["rawOnlySupplemental"][0]["callCount"], 1)
        self.assertEqual(receipt["supplemental"][0]["callCount"], 0)
        value["toolEvidence"][-1]["input"]["nodeId"] = "9:3"
        with self.assertRaises(ValueError): collection_recipe_receipt(value)

    def test_candidate_schema_loader_errors_and_truncation_are_not_unsupported_success(self):
        for output in [{"message": "{}", "isError": True}, {"message": "{}", "truncated": True},
                       {"message": "{}", "isTruncated": True}, {"message": "{}", "hasMore": True}, "malformed"]:
            policy = FigmaToolPolicy(SERVER, "FixtureFile", "1:2")
            policy.supplemental_only = True
            policy.update({"sessionUpdate": "tool_call", "toolCallId": "schema", "rawInput": {
                "id": f"tool::{SERVER}::get_variable_defs"}, "_meta": {"kiro": {"toolOrigin": "default"}}})
            with self.assertRaises(SessionError) as failure:
                policy.update({"sessionUpdate": "tool_call_update", "toolCallId": "schema", "status": "completed",
                               "rawOutput": output})
            self.assertEqual(failure.exception.code, "FIGMA_MCP_EVIDENCE_INCOMPLETE")
            self.assertEqual(failure.exception.evidence_reason, "SUPPLEMENTAL_SCHEMA_UNVERIFIED")

    def test_private_recipe_caches_are_separate_and_legacy_is_not_relabelled(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            baseline = SnapshotStore(root, SCOPE, "same-job", "FixtureFile", "1:2")
            candidate = SnapshotStore(root, SCOPE, "same-job", "FixtureFile", "1:2", recipe_id=ENRICHED_RECIPE_ID)
            self.assertNotEqual(baseline.key, candidate.key)
            legacy = snapshot(CORE_RECIPE_ID, extras={}); del legacy["collectionRecipe"]; del legacy["identity"]
            old = baseline.save(legacy)
            self.assertEqual(old["provenance"]["collectionRecipe"]["status"], "LEGACY_UNPINNED")
            self.assertIsNone(old["provenance"]["collectionRecipe"]["id"])
            self.assertEqual([item["status"] for item in old["coverage"]["enrichment"]["supplemental"]], ["NOT_REQUESTED"] * 2)
            upgraded = snapshot(); del upgraded["identity"]
            saved = candidate.save(upgraded)
            path = candidate.root / (saved["snapshotId"] + ".json")
            original = path.read_bytes()
            self.assertTrue(candidate.load(saved["snapshotId"])["reused"])
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(baseline.load()["snapshotId"], old["snapshotId"])
            with self.assertRaises(SessionError): baseline.load(saved["snapshotId"])
            upgraded["collectionRecipe"]["sha256"] = "0" * 64
            with self.assertRaises(SessionError): candidate.save(upgraded)
            self.assertEqual(candidate.load()["snapshotId"], saved["snapshotId"])


class McpCollectionRecipeFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_candidate_adds_one_prompt_while_core_templates_stay_byte_identical(self):
        results = {}
        with tempfile.TemporaryDirectory() as directory:
            for recipe_id in [CORE_RECIPE_ID, ENRICHED_RECIPE_ID]:
                reader = KiroMcpReader(home=Path(directory), work=Path(directory), server=SERVER, file_key="FixtureFile",
                                       node_id="1:2", key="fixture", recipe_id=recipe_id)
                reader.connected = True
                prompts = []

                async def rpc(method, params):
                    if method == "initialize": return {"agentCapabilities": {"_meta": {"kiro": {"extensionMethods": []}}}}
                    if method == "session/new": return {"sessionId": "fixture-session"}
                    prompts.append(params["prompt"][0]["text"])
                    if reader.collection_stage == "enrichment":
                        for name, output in EXTRA_OUTPUTS.items(): complete(reader, name, output)
                    else:
                        name = {"metadata": "get_metadata", "design-context": "get_design_context", "capture": "get_screenshot"}[reader.collection_stage]
                        complete(reader, name, CORE_OUTPUTS[name])
                    return {"stopReason": "end_turn"}

                reader._rpc = AsyncMock(side_effect=rpc)
                with patch.dict(os.environ, {"NOVA_KIRO_CLI": "/fixture/never-executed"}), \
                     patch(MODULE + ".asyncio.create_subprocess_exec", new=AsyncMock(return_value=SimpleNamespace(returncode=0))), \
                     patch(MODULE + ".OwnedProcesses", return_value=SimpleNamespace()), \
                     patch(MODULE + "._terminate", new=AsyncMock()), patch(MODULE + ".cli_identity", return_value={"version": "synthetic"}):
                    result = await reader.collect()
                results[recipe_id] = (prompts, result)
            old_prompts, old = results[CORE_RECIPE_ID]; new_prompts, new = results[ENRICHED_RECIPE_ID]
            self.assertEqual(new_prompts[:3], old_prompts)
            self.assertEqual(len(new_prompts), len(old_prompts) + 1)
            self.assertEqual(new["acquisitionTemplates"], old["acquisitionTemplates"])
            self.assertEqual([stage["stage"] for stage in new["performance"]["stages"]], ["metadata", "design-context", "capture", "enrichment"])
            self.assertEqual(len(old["toolEvidence"]), 3)
            self.assertEqual(len(new["toolEvidence"]), 5)
            self.assertIn("get_variable_defs", new_prompts[-1]); self.assertIn("get_code_connect_map", new_prompts[-1])


if __name__ == "__main__":
    unittest.main()
