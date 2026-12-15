import base64
import datetime
import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mapsuke.core.api_protocol import (ClaudeTurn, EventStream, OpenAITurn, ServerSentEvents, aws_auth,
                                       claude_body, endpoint_request, openai_body, sigv4_headers)

NO_BOTOCORE = {"botocore": None, "botocore.session": None}
TRANSCRIPT = [{"role": "user", "text": "first"}, {"role": "assistant", "text": '{"message": "ok"}'},
              {"role": "user", "text": "second", "images": ["/missing/image.png"]}]


def frame(payload):
    """One AWS event-stream message with no headers, as Bedrock sends a chunk."""
    body = json.dumps(payload).encode()
    return struct.pack(">III", 16 + len(body), 0, 0) + body + b"\0\0\0\0"


class SigningTests(unittest.TestCase):
    def test_matches_the_aws_documentation_example(self):
        headers = sigv4_headers(
            "GET", "https://iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08", b"", "us-east-1", "iam",
            "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "",
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
            now=datetime.datetime(2015, 8, 30, 12, 36, tzinfo=datetime.timezone.utc))
        self.assertTrue(headers["authorization"].endswith(
            "SignedHeaders=content-type;host;x-amz-date, "
            "Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7"))
        self.assertNotIn("host", headers)

    def test_session_token_is_signed(self):
        headers = sigv4_headers("POST", "https://bedrock-runtime.us-east-1.amazonaws.com/model/a%3Ab/x", b"{}",
                                "us-east-1", "bedrock", "AKID", "secret", "token")
        self.assertEqual(headers["x-amz-security-token"], "token")
        self.assertIn("SignedHeaders=host;x-amz-date;x-amz-security-token", headers["authorization"])


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        (root / "credentials").write_text("[work]\naws_access_key_id = AKFILE\naws_secret_access_key = file-secret\n")
        (root / "config").write_text("[profile work]\nregion = ap-northeast-1\n")
        self.files = {"AWS_SHARED_CREDENTIALS_FILE": str(root / "credentials"), "AWS_CONFIG_FILE": str(root / "config")}

    def auth(self, **env):
        with patch.dict(os.environ, {**self.files, **env}, clear=True), patch.dict(sys.modules, NO_BOTOCORE):
            return aws_auth()

    def test_bedrock_api_key_comes_first(self):
        self.assertEqual(self.auth(AWS_BEARER_TOKEN_BEDROCK="bedrock-key", AWS_REGION="us-west-2",
                                   AWS_ACCESS_KEY_ID="AKENV", AWS_SECRET_ACCESS_KEY="env-secret"),
                         ("us-west-2", "bedrock-key", None))

    def test_static_keys_from_environment_then_profile_files(self):
        self.assertEqual(self.auth(AWS_REGION="eu-west-1", AWS_ACCESS_KEY_ID="AKENV",
                                   AWS_SECRET_ACCESS_KEY="env-secret", AWS_SESSION_TOKEN="session"),
                         ("eu-west-1", None, ("AKENV", "env-secret", "session")))
        self.assertEqual(self.auth(AWS_PROFILE="work"), ("ap-northeast-1", None, ("AKFILE", "file-secret", "")))

    def test_missing_credentials_or_region_explain_the_fix(self):
        with self.assertRaisesRegex(ValueError, "boto3"):
            self.auth(AWS_REGION="us-east-1")
        with self.assertRaisesRegex(ValueError, "Region"):
            self.auth(AWS_BEARER_TOKEN_BEDROCK="bedrock-key")


class RequestTests(unittest.TestCase):
    def test_claude_body(self):
        body = claude_body(TRANSCRIPT, "system", "claude-opus-5-5", effort="high", fast=True, web_search=True)
        self.assertEqual((body["model"], body["stream"], body["speed"]), ("claude-opus-5-5", True, "fast"))
        self.assertEqual(body["thinking"], {"type": "adaptive"})
        self.assertEqual(body["output_config"]["effort"], "high")
        self.assertNotIn("maxItems", json.dumps(body["output_config"]["format"]))
        self.assertEqual([tool["type"] for tool in body["tools"]], ["web_search_20260318", "web_fetch_20260318"])
        last = body["messages"][-1]["content"]
        self.assertEqual(last[0], {"type": "text", "text": "[Image no longer available: /missing/image.png]"})
        self.assertEqual(last[-1]["cache_control"], {"type": "ephemeral"})
        self.assertEqual([message["role"] for message in body["messages"]], ["user", "assistant", "user"])

    def test_claude_body_on_bedrock_and_older_models(self):
        body = claude_body(TRANSCRIPT, "system", "global.anthropic.claude-opus-5-5-v1:0", effort="max", bedrock=True)
        self.assertEqual(body["anthropic_version"], "bedrock-2023-05-31")
        self.assertNotIn("model", body)
        self.assertNotIn("stream", body)
        self.assertEqual(body["output_config"]["effort"], "max")
        old = claude_body(TRANSCRIPT, "system", "claude-sonnet-4-5", effort="high", web_search=True)
        self.assertNotIn("thinking", old)
        self.assertNotIn("effort", old["output_config"])
        self.assertEqual(old["tools"][0]["type"], "web_search_20250305")

    def test_claude_image(self):
        with tempfile.NamedTemporaryFile(suffix=".jpg") as image:
            image.write(b"jpeg")
            image.flush()
            body = claude_body([{"role": "user", "text": "look", "images": [image.name]}], "s", "claude-opus-5-5")
        self.assertEqual(body["messages"][0]["content"][0]["source"],
                         {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(b"jpeg").decode()})

    def test_openai_body(self):
        body = openai_body(TRANSCRIPT, "system", "gpt-test", effort="medium", fast=True, web_search=True)
        self.assertEqual((body["instructions"], body["store"], body["service_tier"]), ("system", False, "priority"))
        self.assertEqual(body["reasoning"], {"effort": "medium"})
        self.assertEqual(body["text"]["format"]["strict"], True)
        self.assertEqual(body["input"][1], {"role": "assistant", "content": '{"message": "ok"}'})
        self.assertEqual(body["input"][2]["content"][-1], {"type": "input_text", "text": "second"})
        self.assertEqual(body["tools"], [{"type": "web_search"}])

    def test_endpoints(self):
        url, headers = endpoint_request("claude", "api", "claude-opus-5-5", "sk-ant", b"{}")
        self.assertEqual((url, headers["x-api-key"]), ("https://api.anthropic.com/v1/messages", "sk-ant"))
        url, headers = endpoint_request("codex", "api", "gpt", "sk-openai", b"{}")
        self.assertEqual((url, headers["authorization"]), ("https://api.openai.com/v1/responses", "Bearer sk-openai"))
        # A compatible server, with no key: QGIS authentication (core.api) or nothing.
        url, headers = endpoint_request("codex", "api", "m", "", b"{}", "http://localhost:8000/v1/")
        self.assertEqual(url, "http://localhost:8000/v1/responses")
        self.assertNotIn("authorization", headers)
        url, headers = endpoint_request("claude", "api", "m", "", b"{}", "http://proxy/v1")
        self.assertEqual(url, "http://proxy/v1/messages")
        self.assertNotIn("x-api-key", headers)
        # A Bedrock API key from settings needs no AWS credentials; the Region setting wins.
        with patch.dict(os.environ, {"AWS_REGION": "us-east-1"}, clear=True):
            url, headers = endpoint_request("codex", "amazon-bedrock", "m", "stored-key", b"{}", region="eu-west-1")
        self.assertEqual((url, headers["authorization"]),
                         ("https://bedrock-mantle.eu-west-1.api.aws/v1/responses", "Bearer stored-key"))
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            endpoint_request("codex", "amazon-bedrock", "m", "stored-key", b"{}")
        # Access keys from settings sign the request instead of the environment's credentials.
        env = {"AWS_REGION": "us-east-1", "AWS_BEARER_TOKEN_BEDROCK": "env-key"}
        with patch.dict(os.environ, env, clear=True):
            headers = endpoint_request("claude", "bedrock", "m", "", b"{}", aws_keys=("AKSETTINGS", "secret", ""))[1]
        self.assertTrue(headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKSETTINGS/"))
        self.assertIn("/us-east-1/bedrock/aws4_request", headers["authorization"])
        env = {"AWS_BEARER_TOKEN_BEDROCK": "bedrock-key", "AWS_REGION": "us-east-1"}
        with patch.dict(os.environ, env, clear=True):
            url, headers = endpoint_request("claude", "bedrock", "us.anthropic.claude:0", "", b"{}")
            self.assertEqual(url, "https://bedrock-runtime.us-east-1.amazonaws.com/model/"
                                  "us.anthropic.claude%3A0/invoke-with-response-stream")
            self.assertEqual(headers["authorization"], "Bearer bedrock-key")
            self.assertEqual(endpoint_request("codex", "amazon-bedrock-runtime", "m", "", b"{}")[0],
                             "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/responses")
            self.assertEqual(endpoint_request("codex", "amazon-bedrock", "m", "", b"{}")[0],
                             "https://bedrock-mantle.us-east-1.api.aws/v1/responses")
        env = {"AWS_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "AK", "AWS_SECRET_ACCESS_KEY": "secret"}
        with patch.dict(os.environ, env, clear=True), patch.dict(sys.modules, NO_BOTOCORE):
            headers = endpoint_request("codex", "amazon-bedrock", "m", "", b"{}")[1]
        self.assertIn("/us-east-1/bedrock-mantle/aws4_request", headers["authorization"])


class StreamTests(unittest.TestCase):
    def test_server_sent_events_across_chunks(self):
        stream = ServerSentEvents()
        wire = b'event: a\r\ndata: {"type": "one"}\r\n\r\ndata: {"type"'
        events = [event for i in range(len(wire)) for event in stream.feed(wire[i:i + 1])]
        events += stream.feed(b': "two"}\n\ndata: [DONE]\n\n')
        self.assertEqual(events, [{"type": "one"}, {"type": "two"}])

    def test_bedrock_event_stream(self):
        event = {"type": "message_stop"}
        wire = frame({"bytes": base64.b64encode(json.dumps(event).encode()).decode()}) + frame({"message": "Throttled"})
        stream = EventStream()
        self.assertEqual(stream.feed(wire[:10]), [])
        self.assertEqual(stream.feed(wire[10:]), [event, {"type": "error", "error": {"message": "Throttled"}}])

    def test_claude_turn(self):
        turn = ClaudeTurn()
        for event in (
                {"type": "message_start", "message": {"model": "claude-opus-5-5", "usage": {
                    "input_tokens": 3, "cache_read_input_tokens": 4, "cache_creation_input_tokens": None}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "s"}},
                {"type": "content_block_start", "index": 1, "content_block": {"type": "server_tool_use", "input": {}}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"q":'}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '"x"}'}},
                {"type": "content_block_stop", "index": 1},
                {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": '{"message"'}},
                {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": ': "hi"}'}},
                {"type": "message_delta", "delta": {"stop_reason": "pause_turn"}}):
            turn.apply(event)
        self.assertEqual(turn.usage, {"tokens": 7, "model": "claude-opus-5-5", "source": "request"})
        self.assertEqual(turn.text, '{"message": "hi"}')
        self.assertEqual(turn.content[1]["input"], {"q": "x"})
        self.assertEqual(turn.content[0]["signature"], "s")
        self.assertEqual(turn.stop_reason, "pause_turn")

    def test_openai_turn(self):
        turn = OpenAITurn()
        for event in ({"type": "response.output_text.delta", "delta": '{"a"'},
                      {"type": "response.output_text.delta", "delta": ": 1}"},
                      {"type": "response.completed", "response": {"model": "gpt", "usage": {"input_tokens": 9}}}):
            turn.apply(event)
        self.assertEqual((turn.text, turn.done, turn.error), ('{"a": 1}', True, None))
        self.assertEqual(turn.usage, {"tokens": 9, "model": "gpt", "source": "turn"})
        failed = OpenAITurn()
        failed.apply({"type": "error", "message": "bad"})
        self.assertEqual(failed.error, "bad")


if __name__ == "__main__":
    unittest.main()
