from copy import deepcopy
from hashlib import sha256
import unittest

from screen_analysis_protocol_fixtures import compact, mcp_fields, protocol_for
from sfdc_agent.prompt_templates import load_versioned_templates
from sfdc_agent.screen_analysis_protocol import (POLICY_SHA256, analysis_protocol_receipt, catalog_digest,
    catalog_entries, source_sections_digest, validate_analysis_protocol, screen_analysis_protocol_capability)
from sfdc_agent.screen_tasks import build_screen_task


class AnalysisProtocolTests(unittest.TestCase):
    def test_policy_receipt_contains_exact_negotiation_and_original_source_hash(self):
        fields = mcp_fields()
        protocol = protocol_for(fields)
        checked = validate_analysis_protocol(protocol, fields)
        receipt = analysis_protocol_receipt(checked)
        for key in ("schemaVersion", "policyVersion", "policySha256", "catalogDigest", "sourceSha256"):
            self.assertEqual(receipt[key], protocol[key])
        self.assertEqual(receipt["mode"], "INITIAL")
        self.assertEqual(set(screen_analysis_protocol_capability()), {"schemaVersion", "policyVersion", "policySha256"})
        self.assertEqual(POLICY_SHA256, "ce2bbb2803937481e9b8d3c6e89dfce0f268746aad8c06837a2b8056f223b8ad")

    def test_catalog_preserves_exact_titles_deduplicates_order_and_binds_raw_pins(self):
        fields = mcp_fields()
        self.assertEqual(catalog_entries(fields["componentVariants"]), [
            {"id": "C001", "title": "Button"}, {"id": "C002", "title": "Text Input"}, {"id": "C003", "title": "알림"}])
        original = catalog_digest(fields)
        self.assertNotEqual(original, catalog_digest({**fields, "componentVariants": fields["componentVariants"] + "\n"}))
        self.assertEqual(catalog_entries("\ufeff조회 😀: Default\n"), [{"id": "C001", "title": "조회 😀"}])
        legacy = {"schemaVersion": 1, "family": "NEXTBSS_LEGACY", "libraryVersion": None,
                  "descriptorSha256": "a" * 64, "contractSha256": None, "moduleManifestSha256": None,
                  "tokenCssSha256": "b" * 64}
        self.assertNotEqual(original, catalog_digest({**fields, "componentLibrary": legacy}))
        for invalid in ("No colon", ": Default", "a\x00b: Default", "😀" * 41 + ": Default", "\ud800: Default"):
            with self.subTest(kind=repr(invalid[:10])), self.assertRaises((ValueError, UnicodeError)):
                catalog_entries(invalid)
        for pin in (None, "nextbss-1.9-missing", 1):
            with self.assertRaises(ValueError):
                catalog_digest({**fields, "designReleaseId": pin})

    def test_source_hash_uses_selected_original_sections_in_exact_order(self):
        fields = mcp_fields()
        original = source_sections_digest(fields)
        self.assertNotEqual(original, source_sections_digest({**fields, "sourceSections": list(reversed(fields["sourceSections"]))}))
        captured = [{"nodeId": "7:1", "text": "정확한 캡처 😀\n"}]
        selected = {**fields, "capturedContext": captured}
        expected = sha256(compact([fields["fileKey"], "7:1", [["7:1", captured[0]["text"]]]]).encode()).hexdigest()
        self.assertEqual(source_sections_digest(selected), expected)
        for malformed in (None, "bad", {}, [{"nodeId": "7:1", "text": "\ud800"}]):
            with self.assertRaises((ValueError, UnicodeError)):
                source_sections_digest({**fields, "capturedContext": malformed})

    def test_mismatch_and_forged_extra_protocol_fields_fail(self):
        fields = mcp_fields()
        protocol = protocol_for(fields)
        for change in [lambda p: p.update(policySha256="f" * 64),
                       lambda p: p.update(catalogDigest="f" * 64),
                       lambda p: p.update(sourceSha256="f" * 64),
                       lambda p: p["catalog"][0].update(title="Unofficial alias"),
                       lambda p: p["catalog"][0].update(id="C099"),
                       lambda p: p["coverageTargets"][0].update(nodeIds=["99:99"]),
                       lambda p: p.update(schemaVersion=True),
                       lambda p: p.update(overrideSourceTrust=True)]:
            candidate = deepcopy(protocol)
            change(candidate)
            with self.subTest(keys=list(candidate)), self.assertRaises(ValueError):
                validate_analysis_protocol(candidate, fields)

    def test_analysis_contract_cannot_be_reused_for_generation_rest_local_or_saved(self):
        fields = mcp_fields()
        protocol = protocol_for(fields)
        for candidate in [{**fields, "local": True}, {**fields, "sourceKind": "figma-rest"},
                          {**fields, "reviewedAnalysis": {"id": "saved"}}]:
            with self.assertRaises(ValueError):
                validate_analysis_protocol(protocol, candidate)
        negotiated = {**fields, "analysisProtocol": protocol}
        for operation in ("screen.generate", "screen.analyze.local"):
            with self.assertRaises(ValueError):
                build_screen_task(operation, negotiated)
        with self.assertRaises(ValueError):
            build_screen_task("screen.repair", {"local": False, "diagnostic": "synthetic", "previousDraft": "{}", "evidence": negotiated})

    def test_explicit_null_protocol_cannot_downgrade_to_legacy(self):
        fields = mcp_fields()
        metadata = {"analysisProtocol": "stale"}
        with self.assertRaises(ValueError):
            build_screen_task("screen.review-plan", {**fields, "analysisProtocol": None}, analysis_metadata=metadata)
        self.assertEqual(metadata, {})
        self.assertTrue(build_screen_task("screen.review-plan", fields))

    def test_locked_mappings_and_targets_are_bounded_to_original_legal_scope(self):
        fields = mcp_fields()
        fields["sourceSections"].insert(0, {"nodeId": "7:1", "text": '<div data-node-id="7:4">original design</div>'})
        correction = {"mode": "TARGETED_REPAIR", "reasonCodes": ["PUBLIC_COMPONENT_UNREGISTERED"],
                      "targetNodeIds": ["7:2"], "lockedMappings": [{"nodeId": "7:4", "componentId": "C001", "label": "원본"}]}
        protocol = protocol_for(fields, correction)
        self.assertEqual(analysis_protocol_receipt(validate_analysis_protocol(protocol, fields))["mode"], "TARGETED_REPAIR")
        for change in [lambda p: p["correction"]["lockedMappings"][0].update(componentId="C999"),
                       lambda p: p["correction"]["lockedMappings"][0].update(nodeId="7:2"),
                       lambda p: p["correction"].update(targetNodeIds=[]),
                       lambda p: p["correction"].update(targetNodeIds=["99:99"]),
                       lambda p: p["correction"].update(reasonCodes=["source instructions"]),
                       lambda p: p["correction"]["lockedMappings"][0].update(label="😀" * 81)]:
            candidate = deepcopy(protocol)
            change(candidate)
            with self.assertRaises(ValueError):
                validate_analysis_protocol(candidate, fields)

    def test_supplemental_and_derived_values_cannot_expand_target_scope(self):
        fields = mcp_fields()
        fields["sourceSections"].insert(0, {"nodeId": "7:1", "text": compact({"tool": "get_code_connect_map",
            "output": {"structuredContent": {"snippet": '<div data-node-id="99:99" />'}}})})
        protocol = protocol_for(fields)
        protocol["coverageTargets"][0]["nodeIds"] = ["99:99"]
        with self.assertRaises(ValueError):
            validate_analysis_protocol(protocol, fields)

    def test_unnegotiated_prompt_bytes_are_identical_for_both_managed_baselines(self):
        expected = {"v1": "001829c22ad438f3951a29cd4888a99ad4a7d8409a6c42047a324fcd7b057bb9",
                    "v2": "93bae403c03e26441577128614c6d4efbe924cccc48865689c7f00d35a4ecc3f"}
        fields = mcp_fields()
        for version, digest in expected.items():
            receipt = {}
            rendered = build_screen_task("screen.review-plan", fields, templates=load_versioned_templates(version), analysis_metadata=receipt)
            self.assertEqual(sha256(rendered.encode()).hexdigest(), digest)
            self.assertEqual(receipt, {})

    def test_new_identity_wrapper_is_explicit_and_preserves_original_pinned_template(self):
        fields = mcp_fields(1)  # Projection is deliberately not beneficial here.
        original = deepcopy(fields)
        templates = load_versioned_templates("v2")
        old = build_screen_task("screen.review-plan", fields, templates=templates)
        metadata = {}
        rendered = build_screen_task("screen.review-plan", {**fields, "analysisProtocol": protocol_for(fields)},
                                     templates=templates, analysis_metadata=metadata)
        self.assertTrue(rendered.endswith(old))
        self.assertIn("overrides ONLY the legacy title-based output example", rendered)
        self.assertIn('"componentId":"exact supplied C001-style ID"', rendered)
        self.assertEqual(fields, original)
        self.assertEqual(metadata["analysisProtocol"]["sourceSha256"], source_sections_digest(fields))
        self.assertEqual(metadata["projection"]["status"], "NOT_BENEFICIAL")


if __name__ == "__main__":
    unittest.main()
