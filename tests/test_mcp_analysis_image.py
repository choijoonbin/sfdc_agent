"""Synthetic MCP snapshots exercise the pre-review image trust boundary."""

import base64
import copy
from hashlib import sha256
import json
from types import SimpleNamespace
import unittest

from sfdc_agent.image_input import validate_image_input
from sfdc_agent.mcp_analysis_image import register_mcp_analysis_source
from sfdc_agent.screen_tasks import build_screen_task
from sfdc_agent.mcp_collection_recipe import collection_recipe, ENRICHED_RECIPE_ID
from image_input_fixtures import png
from test_kiro_image_gateway import request, SessionFixture
from sfdc_agent.kiro_gateway import kiro_lifespan, start_session, prompt_session, SessionError
from sfdc_agent.api import app
from unittest.mock import patch


def fixture():
    content = png()
    context = SimpleNamespace(purpose="screen", remote=True, source_acquisition="MCP_ONLY",
                              file_key="FixtureFile", node_id="12:34", alive=lambda: True)
    call = lambda name, blocks: {"name": name, "status": "completed", "input": {
        "fileKey": context.file_key, "nodeId": context.node_id}, "output": {"content": blocks}}
    snapshot = {"provider": "figma-mcp", "snapshotId": "a" * 64,
                "provenance": {"collectionRecipe": {**collection_recipe(ENRICHED_RECIPE_ID).pin(), "status": "PINNED"}}, "toolEvidence": [
        call("get_metadata", [{"type": "text", "text": '<frame id="12:34" width="2" height="2" />'}]),
        call("get_screenshot", [{"type": "image", "mimeType": "image/png", "data": base64.b64encode(content).decode()}]),
    ]}
    before = copy.deepcopy(snapshot["toolEvidence"])
    register_mcp_analysis_source(context, snapshot)
    assert snapshot["toolEvidence"] == before
    receipt = {"schemaVersion": 1, "fileKey": context.file_key, "nodeId": context.node_id,
               "snapshotId": snapshot["snapshotId"], "sourceDigest": snapshot["snapshotId"],
               "dimensions": {"width": 2, "height": 2}, "imageSha256": sha256(content).hexdigest()}
    fields = {"fileKey": context.file_key, "nodeId": context.node_id, "local": False, "sourceKind": "figma-mcp",
              "name": "nextBssMcpImageFixture", "layoutDimensions": receipt["dimensions"], "version": "1.9",
              "tokenDeclarations": "", "typographyGroups": [], "componentVariants": "Button: Default",
              "sourceSections": [{"nodeId": context.node_id, "text": "Synthetic design context"}],
              "analysisSourceReceipt": receipt}
    binding = {"schemaVersion": 1, "mediaType": "image/png", "fileKey": context.file_key, "nodeId": context.node_id,
               "sourceVersion": "mcp-snapshot:" + snapshot["snapshotId"], "analysisSourceDigest": snapshot["snapshotId"],
               "sha256": sha256(content).hexdigest(), "bytes": len(content), "width": 2, "height": 2,
               "scale": 1, "revisionVerified": False, "scaleVerified": False}
    return context, snapshot, fields, binding, base64.b64encode(content).decode()


class McpAnalysisImageTests(unittest.TestCase):
    def test_collector_binds_exact_snapshot_bytes_to_attempt_and_keeps_raw_unchanged(self):
        context, snapshot, fields, binding, image = fixture()
        self.assertEqual(snapshot["provenance"]["analysisVisualReference"]["status"], "READY")
        result = validate_image_input(image, binding, operation="screen.review-plan", fields=fields, context=context)
        self.assertEqual(result.content, png())
        self.assertFalse(result.binding.revisionVerified)
        self.assertFalse(result.binding.scaleVerified)

        self.assertNotIn(image, json.dumps(context.mcp_analysis_image_source))
        prompt = build_screen_task("screen.review-plan", fields)
        self.assertIn("VISUAL_REFERENCE_ONLY", prompt)
        self.assertIn('"identityStyleBehaviorProof":false', prompt)
        self.assertNotIn(image, prompt)

    def test_pre_review_receipt_is_not_generation_approval(self):
        context, _, fields, binding, image = fixture()
        with self.assertRaises(ValueError):
            validate_image_input(image, binding, operation="screen.generate", fields=fields, context=context)
        fields["reviewedAnalysis"] = {"sourceDigest": "a" * 64}
        with self.assertRaises(ValueError):
            validate_image_input(image, binding, operation="screen.review-plan", fields=fields, context=context)

    def test_a_receipt_without_image_bytes_cannot_claim_a_visual_reference(self):
        context, _, fields, binding, image = fixture()
        for content, proof in ((None, None), (image, None), (None, binding)):
            with self.subTest(image=content is not None, binding=proof is not None), self.assertRaises(ValueError):
                validate_image_input(content, proof, operation="screen.review-plan", fields=fields, context=context)

    def test_cross_source_changes_and_remote_revision_or_scale_claims_fail_before_model(self):
        for key, value in (("snapshotId", "b" * 64), ("fileKey", "OtherFile"), ("nodeId", "12:35"),
                           ("sourceDigest", "b" * 64), ("imageSha256", "b" * 64),
                           ("dimensions", {"width": 3, "height": 2})):
            context, _, fields, binding, image = fixture()
            fields["analysisSourceReceipt"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_image_input(image, binding, operation="screen.review-plan", fields=fields, context=context)
        for key in ("revisionVerified", "scaleVerified"):
            context, _, fields, binding, image = fixture()
            binding[key] = True
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_image_input(image, binding, operation="screen.review-plan", fields=fields, context=context)

    def test_missing_expired_or_different_attempt_collection_is_not_accepted(self):
        context, _, fields, binding, image = fixture()
        for other in (None, SimpleNamespace(**{**vars(context), "mcp_analysis_image_source": None}),
                      SimpleNamespace(**{**vars(context), "alive": lambda: False}),
                      SimpleNamespace(**{**vars(context), "source_acquisition": "REST_ONLY"})):
            with self.subTest(context=other is None), self.assertRaises(ValueError):
                validate_image_input(image, binding, operation="screen.review-plan", fields=fields, context=other)

    def test_core_legacy_or_changed_recipe_cannot_register_or_reuse_analysis_image(self):
        for collection in ({}, {**collection_recipe().pin(), "status": "PINNED"},
                           {**collection_recipe(ENRICHED_RECIPE_ID).pin(), "sha256": "b" * 64, "status": "PINNED"}):
            context, snapshot, fields, binding, image = fixture()
            snapshot["provenance"]["collectionRecipe"] = collection
            register_mcp_analysis_source(context, snapshot)
            self.assertIsNone(context.mcp_analysis_image_source)
            with self.assertRaises(ValueError):
                validate_image_input(image, binding, operation="screen.review-plan", fields=fields, context=context)

    def test_missing_ambiguous_or_invalid_png_is_unavailable_without_mutating_core_evidence(self):
        for invalid in ("missing", "ambiguous", "corrupt", "other-node"):
            context, snapshot, _, _, _ = fixture()
            if invalid == "missing":
                snapshot["toolEvidence"].pop()
            elif invalid == "ambiguous":
                snapshot["toolEvidence"][1]["output"]["content"].append({"type": "image", "mimeType": "image/png",
                    "data": base64.b64encode(png(3, 2)).decode()})
            elif invalid == "corrupt":
                snapshot["toolEvidence"][1]["output"]["content"][0]["data"] = "eA=="
            else:
                snapshot["toolEvidence"][1]["input"]["nodeId"] = "12:35"
            before = copy.deepcopy(snapshot["toolEvidence"])
            register_mcp_analysis_source(context, snapshot)
            self.assertIsNone(context.mcp_analysis_image_source)
            self.assertEqual(snapshot["provenance"]["analysisVisualReference"]["status"], "UNAVAILABLE")
            self.assertEqual(snapshot["toolEvidence"], before)

    def test_scaled_reference_retains_real_png_size_and_unverified_scale(self):
        context, snapshot, fields, binding, image = fixture()
        snapshot["toolEvidence"][0]["output"]["content"][0]["text"] = '<frame id="12:34" width="4" height="4" />'
        register_mcp_analysis_source(context, snapshot)
        fields["layoutDimensions"] = fields["analysisSourceReceipt"]["dimensions"] = {"width": 4, "height": 4}
        result = validate_image_input(image, binding, operation="screen.review-plan", fields=fields, context=context)
        self.assertEqual(result.binding.width, 2)
        self.assertFalse(result.binding.scaleVerified)


class McpAnalysisImageGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def open(self, session, context):
        with patch("sfdc_agent.kiro_gateway.read_key", return_value="ksk_synthetic_fixture"), \
                patch("sfdc_agent.kiro_gateway.HeadlessKiroSession", return_value=session):
            opened = await start_session(request({"fileKey": "FixtureFile"}))
        context.phase = lambda _phase: None
        context.ai_message = lambda *_args: None
        session.managed_execution_context = context
        return opened

    async def test_only_registered_png_reaches_model_and_verified_delivery_is_required(self):
        for deliver in (True, False):
            async with kiro_lifespan(app):
                context, _, fields, binding, image = fixture()
                session = SessionFixture(deliver=deliver)
                opened = await self.open(session, context)
                self.assertEqual(opened["mcpAnalysisImageInputContractVersion"], 1)
                payload = {"operation": "screen.review-plan", "fields": fields, "png": image, "imageBinding": binding}
                if deliver:
                    result = await prompt_session(request(payload), opened["id"])
                    self.assertEqual(result["providerReceipt"]["imageInput"]["status"], "read-verified")
                    self.assertEqual(session.calls[0]["image"].content, png())
                    self.assertNotIn(image, session.calls[0]["text"])
                else:
                    with self.assertRaises(SessionError) as caught:
                        await prompt_session(request(payload), opened["id"])
                    self.assertEqual(caught.exception.code, "KIRO_IMAGE_DELIVERY_UNVERIFIED")

    async def test_cross_source_and_unpaired_receipt_fail_before_model_execution(self):
        async with kiro_lifespan(app):
            context, _, fields, binding, image = fixture()
            session = SessionFixture()
            opened = await self.open(session, context)
            missing = {"operation": "screen.review-plan", "fields": fields}
            wrong = {"operation": "screen.review-plan", "fields": copy.deepcopy(fields), "png": image, "imageBinding": binding}
            wrong["fields"]["analysisSourceReceipt"]["snapshotId"] = "b" * 64
            for payload in (missing, wrong):
                with self.assertRaises(SessionError) as caught:
                    await prompt_session(request(payload), opened["id"])
                self.assertEqual(caught.exception.code, "KIRO_TASK_INVALID")
            self.assertEqual(session.calls, [])

