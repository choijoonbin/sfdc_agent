from copy import deepcopy
from hashlib import sha256
import json
import unittest

from screen_analysis_protocol_fixtures import compact, mcp_fields, observations
from sfdc_agent.mcp_prompt_projection import decode_mcp_observations, prepare_mcp_observations, project_mcp_source_sections


class McpProjectionTests(unittest.TestCase):
    def test_exact_roundtrip_preserves_all_sources_values_order_and_ambiguities(self):
        original = observations()
        original["facts"][0]["value"] = {"sourceRef": 999, "source": {"jsonPointer": "literal"}, "$": [0]}
        # The same output hash from another call remains a separate document.
        original["facts"][1]["source"]["callIndex"] = 4
        original["facts"][1]["source"]["callId"] = "another-call"
        before = compact(original)
        encoded, receipt = prepare_mcp_observations(original)
        self.assertEqual(receipt["status"], "PROJECTED")
        self.assertEqual(receipt["documentCount"], 2)
        self.assertLess(receipt["promptBytes"], receipt["originalBytes"])
        self.assertEqual(compact(decode_mcp_observations(encoded)), before)
        self.assertEqual(compact(original), before)
        self.assertEqual(receipt["originalSha256"], sha256(before.encode()).hexdigest())

    def test_raw_sections_and_canonical_context_are_immutable(self):
        fields = mcp_fields()
        original = deepcopy(fields)
        projected = project_mcp_source_sections(fields["sourceSections"], fields["sourceContext"], fields["nodeId"])
        self.assertEqual(projected.receipt["status"], "PROJECTED")
        self.assertEqual(projected.receipt["projectedSections"], 1)
        self.assertEqual(projected.sections[0], fields["sourceSections"][0])
        self.assertEqual(fields, original)
        derived = json.loads(projected.sections[-1]["text"])
        derived["context"]["mcpObservations"] = decode_mcp_observations(derived["context"]["mcpObservations"])
        self.assertEqual(derived, json.loads(original["sourceSections"][-1]["text"]))
        self.assertTrue(projected.receipt["rawSectionsUnchanged"])

    def test_small_and_unknown_shapes_stay_original(self):
        for value, expected in [(observations(1), "NOT_BENEFICIAL"), (observations(0), "NOT_APPLICABLE")]:
            encoded, receipt = prepare_mcp_observations(value)
            self.assertIs(encoded, value)
            self.assertEqual(receipt["status"], expected)
        value = observations()
        value["facts"][0]["source"]["futureProvenance"] = "unrecognized"
        encoded, receipt = prepare_mcp_observations(value)
        self.assertIs(encoded, value)
        self.assertEqual(receipt["status"], "NOT_APPLICABLE")

    def test_digest_reference_pointer_and_envelope_tampering_are_rejected(self):
        encoded, _ = prepare_mcp_observations(observations())
        variants = []
        for change in [lambda x: x.update(sourceSha256="b" * 64),
                       lambda x: x.update(sourceBytes=x["sourceBytes"] + 1),
                       lambda x: x["data"]["facts"][0].update(sourceRef=True),
                       lambda x: x["data"]["facts"][0].update(sourceRef=999),
                       lambda x: x["data"]["facts"][0].update(path="/other"),
                       lambda x: x["documents"][0].update(jsonPointer="/forged"),
                       lambda x: x["documents"].append(deepcopy(x["documents"][0])),
                       lambda x: x.update(untrustedOverride=True)]:
            candidate = deepcopy(encoded)
            change(candidate)
            variants.append(candidate)
        for candidate in variants:
            with self.subTest(keys=list(candidate)), self.assertRaises(ValueError):
                decode_mcp_observations(candidate)

    def test_cross_context_authored_and_unverified_semantics_fail_closed(self):
        for change in [lambda x: x.update(authored=True),
                       lambda x: x["context"]["nodes"][0].update(name="different"),
                       lambda x: x["semantics"].update(coverage="complete")]:
            fields = mcp_fields()
            derived = json.loads(fields["sourceSections"][-1]["text"])
            change(derived)
            fields["sourceSections"][-1]["text"] = compact(derived)
            with self.assertRaises(ValueError):
                project_mcp_source_sections(fields["sourceSections"], fields["sourceContext"], fields["nodeId"])

    def test_provider_sections_are_never_recursively_interpreted_as_wrappers(self):
        fields = mcp_fields()
        fields["sourceSections"] = [{"nodeId": "7:1", "text": compact({"output": {
            "kind": "DERIVED_METADATA_GEOMETRY", "sourceRef": 0}})}]
        prepared = project_mcp_source_sections(fields["sourceSections"], fields["sourceContext"], fields["nodeId"])
        self.assertEqual(prepared.sections, fields["sourceSections"])
        self.assertEqual(prepared.receipt["status"], "NOT_APPLICABLE")

    def test_only_known_late_application_findings_may_extend_canonical_context(self):
        fields = mcp_fields()
        fields["sourceContext"].update(confirmationCandidates=[{"nodeId": "7:2", "confirmed": False}],
                                       findingContract={"schemaVersion": 1})
        before = deepcopy(fields)
        prepared = project_mcp_source_sections(fields["sourceSections"], fields["sourceContext"], fields["nodeId"])
        self.assertEqual(prepared.receipt["status"], "PROJECTED")
        self.assertEqual(fields, before)
        derived = json.loads(prepared.sections[-1]["text"])
        self.assertNotIn("confirmationCandidates", derived["context"])
        self.assertNotIn("findingContract", derived["context"])
        for change in [lambda c: c.update(unverifiedExtra={"complete": True}),
                       lambda c: c.pop("nodes"),
                       lambda c: c["nodes"][0].update(name="mutated"),
                       lambda c: c["mcpObservations"]["facts"][0].update(value="mutated")]:
            candidate = deepcopy(fields)
            change(candidate["sourceContext"])
            with self.assertRaises(ValueError):
                project_mcp_source_sections(candidate["sourceSections"], candidate["sourceContext"], candidate["nodeId"])


if __name__ == "__main__":
    unittest.main()
