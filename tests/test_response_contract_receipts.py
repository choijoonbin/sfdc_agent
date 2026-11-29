import json
import os
import unittest
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError

from sfdc_agent.providers import KiroProvider, OpenAIProvider, ProviderError
from sfdc_agent.provider_capabilities import provider_capabilities, response_contract_receipt


SCHEMA = {"type": "object", "properties": {"result": {"type": "string", "description": "private-source-schema"}},
          "required": ["result"], "additionalProperties": False}


def response(content='{"result":"ok"}', **changes):
    return {"status": "completed", "model": "reported-model", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": content}]}], **changes}


class ResponseContractTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-key"}))
        self.transport = self.enterContext(patch("sfdc_agent.providers.build_opener")).return_value.open
        self.transport.return_value.__enter__.return_value.read.side_effect = lambda *_: json.dumps(response()).encode()

    def test_capability_is_not_an_unconditional_provider_claim(self):
        self.assertFalse(provider_capabilities("openai")["strictSchema"])
        provider = OpenAIProvider("test-model", 10)
        provider.complete("Review", {"private-source": True}, SCHEMA)
        self.assertEqual(json.loads(self.transport.call_args.args[0].data)["text"]["format"]["type"], "json_schema")
        receipt = provider.provider_receipt
        self.assertTrue(receipt["capabilities"]["strictSchema"])
        contract = receipt["responseContract"]
        self.assertEqual(contract["entryPoint"], "complete")
        self.assertEqual(contract["status"], "completed")
        self.assertEqual(contract["semanticValidation"], "not-certified")
        self.assertEqual(contract["visualValidation"], "not-certified")
        self.assertRegex(contract["schemaSha256"], r"^[a-f0-9]{64}$")
        self.assertNotIn("private-source", json.dumps(receipt))

        provider.complete_rendered("private-source-rendered")
        self.assertEqual(json.loads(self.transport.call_args.args[0].data)["text"]["format"], {"type": "json_object"})
        self.assertFalse(provider.provider_receipt["capabilities"]["strictSchema"])
        self.assertFalse(provider.provider_receipt["responseContract"]["strictSchemaRequested"])
        self.assertEqual(provider.provider_receipt["responseContract"]["entryPoint"], "complete_rendered")
        self.assertNotIn("schemaSha256", provider.provider_receipt["responseContract"])

    def test_non_closed_schema_is_reported_as_json_only(self):
        provider = OpenAIProvider("test-model", 10)
        provider.complete("Review", {}, {"type": "object"})
        self.assertEqual(provider.provider_receipt["responseContract"]["requestFormat"], "json_object")
        self.assertFalse(provider.provider_receipt["capabilities"]["strictSchema"])

    def test_failure_cannot_retain_the_previous_successful_strict_receipt(self):
        provider = OpenAIProvider("test-model", 10)
        provider.complete("Review", {}, SCHEMA)
        self.transport.side_effect = HTTPError("https://synthetic.invalid", 400, "private-upstream", {}, None)
        with self.assertRaises(ProviderError) as caught:
            provider.complete("Review", {}, SCHEMA)
        self.assertEqual(caught.exception.code, "OPENAI_HTTP_400")
        self.assertEqual(provider.provider_receipt["responseContract"]["status"], "failed")
        self.assertTrue(provider.provider_receipt["responseContract"]["strictSchemaRequested"])
        self.assertFalse(provider.provider_receipt["capabilities"]["strictSchema"])
        self.assertEqual(self.transport.call_count, 2)
        self.assertNotIn("private-upstream", str(caught.exception))

    def test_invalid_success_envelopes_have_safe_parse_codes(self):
        cases = [response(output=None), response(output=["private-response"]),
                 response(output=[{"type": "message", "content": None}]),
                 response(output=[{"type": "message", "content": ["private-response"]}]),
                 response(output=[{"type": "message", "content": [{"type": "output_text", "text": {}}]}])]
        for payload in cases:
            self.transport.return_value.__enter__.return_value.read.side_effect = lambda *_, p=payload: json.dumps(p).encode()
            provider = OpenAIProvider("test-model", 10)
            with self.subTest(payload=cases.index(payload)), self.assertRaises(ProviderError) as caught:
                provider.complete("Review", {}, SCHEMA)
            self.assertEqual(caught.exception.code, "MODEL_INVALID_RESPONSE")
            self.assertEqual(provider.provider_receipt["responseContract"]["status"], "failed")
            self.assertNotIn("private-response", str(caught.exception))

    def test_kiro_schema_is_prompt_only_and_transport_remains_unchanged(self):
        with patch("sfdc_agent.kiro_headless.read_key", return_value="synthetic-key"), \
             patch("sfdc_agent.kiro_headless.HeadlessKiroSession") as factory:
            session = factory.return_value
            session.call = AsyncMock(return_value={"text": '{"result":"ok"}'})
            session.close = AsyncMock()
            session.provider_receipt = {"schemaVersion": 1, "provider": "kiro", "capabilities": {"strictSchema": False}}
            provider = KiroProvider(10)
            provider.complete("Review", {}, SCHEMA)
            self.assertEqual(provider.provider_receipt["responseContract"]["requestFormat"], "prompt")
            self.assertFalse(provider.provider_receipt["responseContract"]["strictSchemaRequested"])
            provider.complete_rendered("exact rendered text")
            self.assertEqual(session.call.await_args.args, ("prompt", {"text": "exact rendered text"}))
            self.assertEqual(provider.provider_receipt["responseContract"]["entryPoint"], "complete_rendered")
            self.assertEqual(session.close.await_count, 2)
        self.transport.assert_not_called()

    def test_contract_receipt_rejects_unbounded_external_labels(self):
        for args in [("private-source", "json_object"), ("complete", "private-source")]:
            with self.assertRaises(ValueError):
                response_contract_receipt(*args)


if __name__ == "__main__":
    unittest.main()
