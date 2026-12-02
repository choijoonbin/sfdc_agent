from copy import deepcopy
from hashlib import sha256
import unittest
from unittest.mock import patch

from screen_analysis_protocol_fixtures import mcp_fields, protocol_for
from test_kiro_image_gateway import request, SessionFixture
from sfdc_agent.api import app
from sfdc_agent.kiro_gateway import kiro_lifespan, prompt_session, start_session
from sfdc_agent.kiro_headless import SessionError
from sfdc_agent.screen_analysis_protocol import screen_analysis_protocol_capability


class AnalysisProtocolGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def open(self, session):
        with patch("sfdc_agent.kiro_gateway.read_key", return_value="ksk_synthetic_fixture"), \
                patch("sfdc_agent.kiro_gateway.HeadlessKiroSession", return_value=session):
            return await start_session(request({"fileKey": "SyntheticFile"}))

    async def test_capability_and_receipt_bind_original_source_without_mutation_or_leak(self):
        async with kiro_lifespan(app):
            session = SessionFixture()
            opened = await self.open(session)
            self.assertEqual(opened["screenAnalysisProtocolCapability"], screen_analysis_protocol_capability())
            fields = mcp_fields()
            protocol = protocol_for(fields)
            payload = {"operation": "screen.review-plan", "fields": {**fields, "analysisProtocol": protocol}}
            original = deepcopy(payload)
            response = await prompt_session(request(payload), opened["id"])
            self.assertEqual(payload, original)
            receipt = response["providerReceipt"]
            for key in ("schemaVersion", "policyVersion", "policySha256", "catalogDigest", "sourceSha256"):
                self.assertEqual(receipt["analysisProtocol"][key], protocol[key])
            self.assertEqual(receipt["projection"]["status"], "PROJECTED")
            self.assertLess(receipt["projection"]["promptBytes"], receipt["projection"]["originalBytes"])
            self.assertEqual(response["promptDigest"], sha256(session.calls[0]["text"].encode()).hexdigest())
            for unsafe in ("SyntheticFile", "원본 값", "7:1", "Button"):
                self.assertNotIn(unsafe, str(receipt))
            self.assertNotIn("sourcePromptContext", receipt)
            self.assertNotIn("image", session.calls[0])
            legacy = await prompt_session(request({"operation": "screen.review-plan", "fields": fields}), opened["id"])
            self.assertNotIn("analysisProtocol", legacy["providerReceipt"])
            self.assertNotIn("projection", legacy["providerReceipt"])

    async def test_invalid_negotiation_fails_before_any_provider_call(self):
        async with kiro_lifespan(app):
            session = SessionFixture()
            opened = await self.open(session)
            fields = mcp_fields()
            protocol = protocol_for(fields)
            for candidate in [{**protocol, "policySha256": "f" * 64}, {**protocol, "sourceSha256": "f" * 64},
                              {**protocol, "catalogDigest": "f" * 64}, {**protocol, "unknown": True}]:
                with self.assertRaises(SessionError) as error:
                    await prompt_session(request({"operation": "screen.review-plan", "fields": {
                        **fields, "analysisProtocol": candidate}}), opened["id"])
                self.assertEqual(error.exception.code, "KIRO_TASK_INVALID")
            self.assertEqual(session.calls, [])


if __name__ == "__main__":
    unittest.main()
