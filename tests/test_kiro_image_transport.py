import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from textwrap import dedent
import unittest
from unittest.mock import patch

from sfdc_agent.kiro_headless import HeadlessKiroSession, SessionError, parse_output
from sfdc_agent.kiro_image_guard import guard_image_read
from sfdc_agent.kiro_image_transport import (AGENT_NAME, IMAGE_DELIVERY_REASONS, IMAGE_DELIVERY_STAGE,
                                           ImageDeliveryFailure, prepare_image_workspace, verify_image_delivery)
from image_input_fixtures import event, stream, terminal, validated_image


class ImageAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.transport = prepare_image_workspace(Path(self.directory), validated_image())

    def hook_event(self, phase="PreToolUse", **changes):
        return {"hook_event_name": phase, "tool_name": "read_file", "cwd": str(self.transport.workspace),
                "session_id": "fixture-session", "tool_input": {"path": str(self.transport.workspace / "reference.png")}, **changes}

    def authorize(self):
        guard_image_read(self.transport.manifest, self.hook_event())
        guard_image_read(self.transport.manifest, self.hook_event("PostToolUse"))

    def response(self):
        return stream(event("tool_call", toolCallId="one-image", title="human text is not authorization"),
                      event("tool_call_update", toolCallId="one-image", status="completed"), terminal())

    def test_profile_exposes_only_one_read_file_without_global_trust(self):
        profile = json.loads((self.transport.workspace / ".kiro" / "agents" / f"{AGENT_NAME}.json").read_text())
        self.assertEqual(profile["tools"], ["read_file"])
        self.assertFalse(profile["includeMcpJson"])
        self.assertFalse(profile["includePowers"])
        rules = profile["permissions"]["rules"]
        self.assertEqual([item for item in rules if item["effect"] == "allow"], [
            {"capability": "fs_read", "match": [str(self.transport.workspace / "reference.png")], "effect": "allow"}])
        self.assertIn({"capability": "fs_read", "exclude": [str(self.transport.workspace / "reference.png")], "effect": "deny"}, rules)
        for capability in ("fs_write", "shell", "mcp", "web_fetch", "web_search", "subagent"):
            self.assertIn({"capability": capability, "effect": "deny"}, rules)
        self.assertTrue(all(hook.get("matcher") is None for hook in profile["hooks"]))

    def test_guard_denies_wrong_tool_path_workspace_repeats_and_post_without_pre(self):
        for changes in ({"tool_name": "execute_bash"}, {"tool_input": {"path": "/etc/passwd"}},
                        {"cwd": "/tmp"}, {"session_id": ""}, {"hook_event_name": "PostToolUse"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                guard_image_read(self.transport.manifest, self.hook_event(**changes))
        guard_image_read(self.transport.manifest, self.hook_event())
        with self.assertRaises(FileExistsError):
            guard_image_read(self.transport.manifest, self.hook_event())

    def test_guard_detects_tampering_and_symlink_replacement(self):
        image = self.transport.workspace / "reference.png"
        image.chmod(0o600)
        image.write_bytes(b"different bytes")
        image.chmod(0o400)
        with self.assertRaises(ValueError):
            guard_image_read(self.transport.manifest, self.hook_event())
        image.unlink()
        image.symlink_to("/etc/passwd")
        with self.assertRaises(ValueError):
            guard_image_read(self.transport.manifest, self.hook_event())

    def test_complete_read_requires_stream_and_matching_private_pre_post_receipts(self):
        with self.assertRaises(ImageDeliveryFailure) as missing:
            verify_image_delivery(self.response(), self.transport)
        self.assertEqual(missing.exception.reason, "authority-unavailable")
        self.authorize()
        filtered, receipt = verify_image_delivery(self.response(), self.transport)
        self.assertEqual(parse_output(filtered)["toolCalls"], [])
        self.assertEqual(receipt["status"], "read-verified")
        self.assertEqual(receipt["completedReads"], 1)
        self.assertEqual(receipt["reference"], self.transport.image.receipt())
        self.assertEqual(receipt["modelInputResolution"], "unreported")
        self.assertNotIn(self.directory, json.dumps(receipt))
        self.assertNotIn("image/png", filtered.decode())

    def test_missing_failed_duplicate_and_cross_session_reads_never_become_delivered(self):
        self.authorize()
        responses = [stream(terminal()), stream(event("tool_call", toolCallId="one-image"), terminal()),
                     stream(event("tool_call", toolCallId="one-image"),
                            event("tool_call_update", toolCallId="one-image", status="failed"), terminal()),
                     self.response() + stream(event("tool_call", toolCallId="second-image")),
                     self.response().replace(b"fixture-session", b"different-session")]
        for output in responses:
            with self.subTest(output=len(output)), self.assertRaises(ValueError):
                verify_image_delivery(output, self.transport)

    def test_safe_reasons_identify_stream_predicates_without_retaining_payloads(self):
        self.authorize()
        content = event("agent_message_chunk", content={"type": "text", "text": "private fixture text"})
        examples = {
            "invalid-event": b'{"data": "private fixture text"}\n',
            "missing-read": stream(content, terminal()),
            "incomplete-read": stream(event("tool_call", toolCallId="one-image"), content, terminal()),
            "tool-failed": stream(event("tool_call", toolCallId="one-image", status="failed"), terminal()),
            "session-invalid": self.response() + stream({"type": "message", "data": {"sessionId": "other-session"}}),
            "authority-mismatch": self.response().replace(b"fixture-session", b"different-session"),
        }
        for reason, output in examples.items():
            with self.subTest(reason=reason), self.assertRaises(ImageDeliveryFailure) as raised:
                verify_image_delivery(output, self.transport)
            error = raised.exception
            self.assertEqual(error.reason, reason)
            self.assertEqual(error.receipt(), {"schemaVersion": 1, "status": "failed",
                                             "stage": IMAGE_DELIVERY_STAGE, "reason": reason})
            self.assertNotIn("private fixture text", str(error))
            self.assertNotIn(self.directory, json.dumps(error.receipt()))
        with self.assertRaises(ValueError):
            ImageDeliveryFailure("private fixture text")
        self.assertEqual(len(IMAGE_DELIVERY_REASONS), 11)

    def test_duplicate_read_records_distinct_calls_without_certifying_the_second_tool(self):
        self.authorize()
        output = stream(event("tool_call", toolCallId="first-private-id"),
                        event("tool_call_update", toolCallId="first-private-id", status="completed"),
                        event("tool_call_update", toolCallId="first-private-id", status="completed"),
                        event("tool_call", toolCallId="second-private-id"),
                        event("tool_call_update", toolCallId="second-private-id", status="failed"),
                        terminal())
        with self.assertRaises(ImageDeliveryFailure) as duplicate:
            verify_image_delivery(output, self.transport)
        receipt = duplicate.exception.receipt()
        self.assertEqual(receipt, {"schemaVersion": 1, "status": "failed", "stage": IMAGE_DELIVERY_STAGE,
                                   "reason": "duplicate-read", "toolObservation": {"observedCalls": 2,
                                       "reportedCompleted": 1, "reportedFailedOrCancelled": 1,
                                       "matchingHookReceiptPair": True}})
        self.assertNotIn("private-id", json.dumps(receipt))
        self.assertNotIn(self.directory, json.dumps(receipt))

    def test_invalid_authority_and_changed_reference_have_separate_safe_reasons(self):
        self.authorize()
        pre = self.transport.manifest.with_name("image-read-PreToolUse.json")
        original = pre.read_bytes()
        pre.write_bytes(b'{"private fixture text":')
        with self.assertRaises(ImageDeliveryFailure) as invalid:
            verify_image_delivery(self.response(), self.transport)
        self.assertEqual(invalid.exception.reason, "authority-invalid")
        pre.write_bytes(original)
        image = self.transport.workspace / "reference.png"
        image.chmod(0o600)
        image.write_bytes(b"private fixture text")
        image.chmod(0o400)
        with self.assertRaises(ImageDeliveryFailure) as changed:
            verify_image_delivery(self.response(), self.transport)
        self.assertEqual(changed.exception.reason, "image-changed")


KEY = "ksk_synthetic_image_fixture_only"


class HeadlessImageTests(unittest.IsolatedAsyncioTestCase):
    def fake_cli(self, *, skip_read=False, wait=False, content=False, final_text="{}"):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        executable = directory / "fixture-cli"
        executable.write_text(f"#!{sys.executable}\n" + dedent(f'''\
            import hashlib, json, os, shlex, subprocess, sys, time
            from pathlib import Path
            assert os.environ['KIRO_API_KEY'] == {KEY!r}
            if sys.argv[1] == 'whoami':
                print('Authenticated with API key')
                sys.exit(0)
            assert '--trust-tools=' in sys.argv and '--trust-all-tools' not in sys.argv
            name = sys.argv[sys.argv.index('--agent') + 1]
            profile = json.loads((Path.cwd()/'.kiro'/'agents'/(name+'.json')).read_text())
            prompt = sys.stdin.read()
            events = []
            if profile['tools']:
                assert profile['tools'] == ['read_file']
                assert profile['includeMcpJson'] is False and profile['includePowers'] is False
                reference = Path.cwd()/'reference.png'
                assert str(reference) in prompt and 'fixture domain request' in prompt
                Path(sys.argv[0]).with_name('image-workspace').write_text(str(Path.cwd().parent))
                Path(sys.argv[0]).with_name('image-pid').write_text(str(os.getpid()))
                if {wait!r}:
                    time.sleep(60)
                if not {skip_read!r}:
                    for hook in profile['hooks']:
                        event = {{'hook_event_name':hook['trigger'],'tool_name':'read_file',
                                 'cwd':str(Path.cwd()),'session_id':'fixture-session',
                                 'tool_input':{{'path':str(reference)}}}}
                        result = subprocess.run(shlex.split(hook['action']['command']),
                                                input=json.dumps(event).encode(),capture_output=True)
                        assert result.returncode == 0 and result.stdout == b''
                    events = [{{'type':'sessionUpdate','data':{{'sessionId':'fixture-session','update':{{
                        'sessionUpdate':'tool_call','toolCallId':'one-image','title':'irrelevant title'}}}}}},
                        {{'type':'sessionUpdate','data':{{'sessionId':'fixture-session','update':{{
                        'sessionUpdate':'tool_call_update','toolCallId':'one-image','status':'completed'}}}}}}]
            else:
                assert profile['tools'] == []
            if {content!r}:
                events.append({{'type':'sessionUpdate','data':{{'sessionId':'fixture-session','update':{{
                    'sessionUpdate':'agent_message_chunk','content':{{'type':'text','text':'private fixture text'}}}}}}}})
            events.append({{'type':'runFinished','data':{{'sessionId':'fixture-session','status':'success',
                'stopReason':'end_turn','finalText':{final_text!r},'finalTextTruncated':False}}}})
            for event in events: print(json.dumps(event))
            '''))
        executable.chmod(0o700)
        self.enterContext(patch.dict(os.environ, {"NOVA_KIRO_CLI": str(executable), "HOME": str(directory)}, clear=True))
        return directory

    async def test_image_delivery_is_verified_and_next_text_turn_remains_tool_free(self):
        directory = self.fake_cli()
        session = HeadlessKiroSession(KEY, purpose="screen")
        try:
            image = validated_image()
            result = await session.call("prompt", {"text": "fixture domain request", "image": image}, timeout=8)
            self.assertEqual(result["text"], "{}")
            self.assertEqual(result["toolCalls"], [{"name": "read_file", "kind": "image", "status": "completed", "sha256": image.binding.sha256}])
            receipt = session.provider_receipt
            self.assertTrue(receipt["capabilities"]["images"])
            self.assertEqual(receipt["imageInput"]["status"], "read-verified")
            self.assertNotIn(str(directory), json.dumps(receipt["imageInput"]))
            self.assertFalse(Path((directory / "image-workspace").read_text()).exists())
            result = await session.call("prompt", {"text": "fixture domain request"}, timeout=8)
            self.assertEqual(result["toolCalls"], [])
            self.assertFalse(session.provider_receipt["capabilities"]["images"])
            self.assertNotIn("imageInput", session.provider_receipt)
        finally:
            await session.close()

    async def test_cli_silently_skipping_image_is_an_error_and_never_a_text_fallback(self):
        directory = self.fake_cli(skip_read=True)
        session = HeadlessKiroSession(KEY, purpose="screen")
        try:
            with self.assertRaises(SessionError) as error:
                await session.call("prompt", {"text": "fixture domain request", "image": validated_image()}, timeout=8)
            self.assertEqual(error.exception.code, "KIRO_IMAGE_DELIVERY_UNVERIFIED")
            expected = {"schemaVersion": 1, "status": "failed", "stage": IMAGE_DELIVERY_STAGE,
                        "reason": "missing-read"}
            self.assertEqual(error.exception.image_delivery_validation, expected)
            self.assertEqual(session.provider_receipt["imageDeliveryValidation"], expected)
            self.assertNotIn("imageInput", session.provider_receipt)
            self.assertFalse(session.provider_receipt["capabilities"]["images"])
            self.assertFalse(Path((directory / "image-workspace").read_text()).exists())
        finally:
            await session.close()

    async def test_content_observed_with_zero_parsed_events_is_the_image_gate_boundary(self):
        self.fake_cli(skip_read=True, content=True)
        session = HeadlessKiroSession(KEY, purpose="screen")
        try:
            with self.assertLogs("sfdc_agent.kiro_headless", level="WARNING") as logs:
                with self.assertRaises(SessionError) as error:
                    await session.call("prompt", {"text": "fixture domain request", "image": validated_image()}, timeout=8)
            self.assertEqual(error.exception.image_delivery_validation["reason"], "missing-read")
            self.assertEqual(session.provider_receipt["performance"]["firstContentStatus"], "observed")
            diagnostic = json.loads(logs.records[0].getMessage().split("Kiro headless failure ", 1)[1])
            self.assertEqual(diagnostic["stage"], IMAGE_DELIVERY_STAGE)
            self.assertEqual(diagnostic["reason"], "missing-read")
            self.assertEqual(diagnostic["parsed_events"], 0)
            self.assertNotIn("private fixture text", " ".join(logs.output))
            self.assertNotIn(KEY, " ".join(logs.output))
        finally:
            await session.close()

    async def test_verified_image_evidence_survives_a_later_incomplete_text_result(self):
        self.fake_cli(final_text="")
        session = HeadlessKiroSession(KEY, purpose="screen")
        try:
            with self.assertLogs("sfdc_agent.kiro_headless", level="WARNING") as logs:
                with self.assertRaises(SessionError) as error:
                    await session.call("prompt", {"text": "fixture domain request", "image": validated_image()}, timeout=8)
            self.assertEqual(error.exception.code, "KIRO_HEADLESS_INCOMPLETE")
            self.assertFalse(hasattr(error.exception, "image_delivery_validation"))
            self.assertEqual(session.provider_receipt["imageInput"]["status"], "read-verified")
            self.assertNotIn("imageDeliveryValidation", session.provider_receipt)
            diagnostic = json.loads(logs.records[0].getMessage().split("Kiro headless failure ", 1)[1])
            self.assertEqual(diagnostic["stage"], "parse")
            self.assertNotIn("reason", diagnostic)
            self.assertGreater(diagnostic["parsed_events"], 0)
        finally:
            await session.close()

    async def test_unexpected_verifier_error_is_bounded_and_does_not_expose_the_message(self):
        self.fake_cli()
        session = HeadlessKiroSession(KEY, purpose="screen")
        try:
            with patch("sfdc_agent.kiro_headless.verify_image_delivery", side_effect=ValueError("private fixture text")):
                with self.assertLogs("sfdc_agent.kiro_headless", level="WARNING") as logs:
                    with self.assertRaises(SessionError) as error:
                        await session.call("prompt", {"text": "fixture domain request", "image": validated_image()}, timeout=8)
            self.assertEqual(error.exception.image_delivery_validation["reason"], "validation-error")
            self.assertNotIn("private fixture text", str(error.exception))
            self.assertNotIn("private fixture text", " ".join(logs.output))
        finally:
            await session.close()

    async def test_cancellation_removes_private_image_and_terminates_cli(self):
        directory = self.fake_cli(wait=True)
        session = HeadlessKiroSession(KEY, purpose="screen")
        turn = asyncio.create_task(session.call("prompt", {"text": "fixture domain request", "image": validated_image()}))
        try:
            async with asyncio.timeout(6):
                while not (directory / "image-pid").is_file():
                    await asyncio.sleep(0.02)
            pid = int((directory / "image-pid").read_text())
            private = Path((directory / "image-workspace").read_text())
        finally:
            await session.close()
        with self.assertRaises(SessionError) as error:
            await turn
        self.assertEqual(error.exception.code, "KIRO_ABORTED")
        self.assertFalse(private.exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    async def test_story_and_unvalidated_raw_png_cannot_enable_tools(self):
        session = HeadlessKiroSession(KEY, purpose="story")
        try:
            for params in ({"text": "fixture", "image": validated_image()}, {"text": "fixture", "png": "unvalidated"}):
                with self.assertRaises(SessionError) as error:
                    await session.call("prompt", params)
                self.assertEqual(error.exception.code, "KIRO_TASK_INVALID")
        finally:
            await session.close()


if __name__ == "__main__":
    unittest.main()
