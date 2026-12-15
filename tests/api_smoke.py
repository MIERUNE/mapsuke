"""Drive API-key and Bedrock sessions through QGIS's network stack against a local stand-in server."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
auth_dir = tempfile.TemporaryDirectory()
os.environ["QGIS_AUTH_DB_DIR_PATH"] = auth_dir.name
for name in ("AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
    os.environ.pop(name, None)
from qgis.core import QgsApplication
from qgis.PyQt.QtCore import QSettings
from qgis.PyQt.QtGui import QColor, QImage

root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("mapsuke_api_test", root / "__init__.py",
                                              submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
app = QgsApplication([], False)
app.initQgis()
sys.path.insert(0, str(Path(QgsApplication.pkgDataPath()) / "python/plugins"))
app.setOrganizationName("MapsukeApiTests")
app.setApplicationName("Smoke")
settings_dir = tempfile.TemporaryDirectory()
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, settings_dir.name)
QSettings().setValue("locale/overrideFlag", True)
QSettings().setValue("locale/userLocale", "ja_JP")

from mapsuke_api_test.core import api, credentials
from mapsuke_api_test.core.session import AgentSession

calls = []


def reply(message):
    return json.dumps({"message": message, "title": "Smoke", "action": {"kind": "finish", "suggestion": ""}})


def sse(*events):
    return b"".join(b"event: x\ndata: " + json.dumps(event).encode() + b"\n\n" for event in events)


def claude_events(text, stop="end_turn", extra=()):
    return [{"type": "message_start", "message": {"model": "claude-opus-5-5", "usage": {
                "input_tokens": 10, "cache_read_input_tokens": 5}}},
            *extra,
            {"type": "content_block_start", "index": len(extra), "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": len(extra), "delta": {"type": "text_delta", "text": text[:9]}},
            {"type": "ping"},
            {"type": "content_block_delta", "index": len(extra), "delta": {"type": "text_delta", "text": text[9:]}},
            {"type": "content_block_stop", "index": len(extra)},
            {"type": "message_delta", "delta": {"stop_reason": stop}}, {"type": "message_stop"}]


def frame(event):
    body = json.dumps({"bytes": base64.b64encode(json.dumps(event).encode()).decode()}).encode()
    return struct.pack(">III", 16 + len(body), 0, 0) + body + b"\0\0\0\0"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, data, kind="text/event-stream"):
        self.send_response(status)
        self.send_header("content-type", kind)
        self.end_headers()
        for start in range(0, len(data), 7):  # Small writes exercise decoding across chunks.
            self.wfile.write(data[start:start + 7])
            self.wfile.flush()

    def do_GET(self):
        calls.append({"path": self.path, "headers": {name.lower(): value for name, value in self.headers.items()}})
        ids = ["gpt-6-sol", "text-embedding-9"] if self.path == "/v1/models" else ["claude-sonnet-5"]
        self.send(200, json.dumps({"data": [{"id": model} for model in ids]}).encode(), "application/json")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        # Header name casing differs between Qt builds.
        headers = {name.lower(): value for name, value in self.headers.items()}
        calls.append({"path": self.path, "headers": headers, "body": body})
        auth = self.headers.get("x-api-key") or self.headers.get("authorization")
        if auth in ("sk-ant-wrong", "Bearer sk-openai-wrong"):
            self.send(401, json.dumps({"type": "error", "error": {"message": "invalid x-api-key"}}).encode(),
                      "application/json")
        elif self.path == "/v1/messages":
            if body.get("tools") and body["messages"][-1]["role"] == "user":
                tool = [{"type": "content_block_start", "index": 0, "content_block": {
                            "type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {}}},
                        {"type": "content_block_delta", "index": 0, "delta": {
                            "type": "input_json_delta", "partial_json": '{"query": "sapporo"}'}},
                        {"type": "content_block_stop", "index": 0}]
                self.send(200, sse(*claude_events("", "pause_turn", tool)[:1], *tool,
                                   {"type": "message_delta", "delta": {"stop_reason": "pause_turn"}}))
            else:
                self.send(200, sse(*claude_events(reply("Claude OK"))))
        elif self.path.startswith("/model/"):
            self.send(200, b"".join(frame(event) for event in claude_events(reply("Bedrock OK"))),
                      "application/vnd.amazon.eventstream")
        else:
            text = reply("Codex OK")
            self.send(200, sse({"type": "response.created", "response": {}},
                               {"type": "response.output_text.delta", "delta": text[:5]},
                               {"type": "response.output_text.delta", "delta": text[5:]},
                               {"type": "response.completed", "response": {
                                   "model": "gpt-smoke", "usage": {"input_tokens": 42}}}) + b"data: [DONE]\n\n")


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
local = "http://127.0.0.1:" + str(server.server_port)
real_endpoint_request = api.endpoint_request


def locally(*args):
    """Send every service's request, official APIs and Bedrock alike, to the stand-in server."""
    url, headers = real_endpoint_request(*args)
    return local + "/" + url.split("/", 3)[3], headers


api.endpoint_request = locally
real_models_request = api.models_request
api.models_request = lambda *args: (local + "/" + real_models_request(*args)[0].split("/", 3)[3],
                                    real_models_request(*args)[1])


def wait_until(predicate, seconds=15):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert predicate(), "Timed out waiting for Qt"


def turn(session, text, attachments=()):
    calls.clear()
    assert session.submit(text, attachments)
    wait_until(lambda: not session.running)
    return session.messages[-1]["text"]


assert QgsApplication.authManager().setMasterPassword("mapsuke-api-smoke", True)
assert credentials.store_api_key("claude", "sk-ant-smoke") and credentials.store_api_key("codex", "sk-openai-smoke")
os.environ["ANTHROPIC_API_KEY"] = "inherited-must-not-be-used"
with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "sessions.sqlite3"
    session = AgentSession(session_path=path)
    logins = []
    session.login_required.connect(logins.append)
    session.restore()
    # No CLI is needed for API calls.
    session.options.update(executable="", custom_prompt="Reply tersely.")
    session.update_settings({"claude_endpoint": "api"})
    image = QImage(4, 4, QImage.Format.Format_RGB32)
    image.fill(QColor("red"))
    image.save(str(Path(directory) / "red.png"))
    assert turn(session, "hello", [str(Path(directory) / "red.png")]) == "Claude OK", session.messages
    call = calls[0]
    assert call["headers"]["x-api-key"] == "sk-ant-smoke" and call["headers"]["anthropic-version"] == "2023-06-01"
    body = call["body"]
    assert body["model"] == "claude-opus-5-5" and body["stream"] and body["thinking"] == {"type": "adaptive"}
    assert "Reply tersely." in body["system"][0]["text"]
    assert [block["type"] for block in body["messages"][0]["content"]] == ["image", "text"]
    assert "hello" in body["messages"][0]["content"][-1]["text"]
    assert session.agent_started and len(session.api_messages) == 2
    assert session.context_usage["tokens"] == 15

    # Later requests send only what is new, after the saved transcript, as a CLI resume does.
    assert turn(session, "again") == "Claude OK"
    messages = calls[0]["body"]["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert "again" in messages[-1]["content"][-1]["text"] and "hello" not in messages[-1]["content"][-1]["text"]

    # A paused server tool turn is resent with its blocks until the model finishes.
    session.update_settings({"claude_web_search": True})
    assert turn(session, "search") == "Claude OK"
    assert len(calls) == 2
    resent = calls[1]["body"]["messages"][-1]
    assert resent["role"] == "assistant" and resent["content"][0]["input"] == {"query": "sapporo"}
    assert [tool["name"] for tool in calls[1]["body"]["tools"]] == ["web_search", "web_fetch"]
    session.update_settings({"claude_web_search": False})

    # A restored session continues the same transcript.
    session.shutdown()
    session = AgentSession(session_path=path)
    session.login_required.connect(logins.append)
    session.restore()
    assert session.agent_started and len(session.api_messages) == 6
    assert turn(session, "restored") == "Claude OK"
    assert len(calls[0]["body"]["messages"]) == 7

    # A rejected key is an error to fix in settings, not a browser sign-in.
    assert credentials.store_api_key("claude", "sk-ant-wrong")
    assert "APIキー" in turn(session, "wrong key") and not logins, session.messages

    # Switching to the subscription CLI cannot resume the API conversation.
    session.update_settings({"claude_endpoint": "cli"})
    assert not session.agent_started
    session.update_settings({"claude_endpoint": "api"})
    assert credentials.store_api_key("claude", "sk-ant-smoke")
    assert turn(session, "fresh") == "Claude OK"
    assert len(calls[0]["body"]["messages"]) == 1 and "restored" in calls[0]["body"]["messages"][0]["content"][-1]["text"]

    # Bedrock: the model ID stays percent-encoded in the path, and the Bedrock API key is sent.
    os.environ.update(AWS_BEARER_TOKEN_BEDROCK="bedrock-key", AWS_REGION="us-west-2")
    session.update_settings({"claude_endpoint": "bedrock", "claude_custom_model": "us.anthropic.claude-opus-5-5-v1:0"})
    assert turn(session, "bedrock") == "Bedrock OK", session.messages
    assert calls[0]["path"] == "/model/us.anthropic.claude-opus-5-5-v1%3A0/invoke-with-response-stream", calls[0]["path"]
    assert calls[0]["headers"]["authorization"] == "Bearer bedrock-key"
    assert calls[0]["body"]["anthropic_version"] == "bedrock-2023-05-31" and "tools" not in calls[0]["body"]

    # Codex: the Responses API with the OpenAI key, then Bedrock Mantle.
    session.new_chat("codex")
    session.update_settings({"codex_endpoint": "api", "codex_web_search": True})
    session.set_model("gpt-smoke")
    assert turn(session, "codex") == "Codex OK", session.messages
    call = calls[0]
    assert call["path"] == "/v1/responses" and call["headers"]["authorization"] == "Bearer sk-openai-smoke"
    assert call["body"]["model"] == "gpt-smoke" and call["body"]["store"] is False
    assert call["body"]["tools"] == [{"type": "web_search"}]
    # The official API lists the account's models with the same key, once.
    ready = []
    assert session.listed_api_models(lambda: ready.append(True)) is None
    wait_until(lambda: ready)
    assert session.listed_api_models(None) == {"gpt-6-sol", "text-embedding-9"}
    assert calls[-1]["path"] == "/v1/models" and calls[-1]["headers"]["authorization"] == "Bearer sk-openai-smoke"
    assert len([call for call in calls if call["path"] == "/v1/models"]) == 1
    assert session.context_usage["tokens"] == 42
    session.update_settings({"codex_endpoint": "amazon-bedrock", "codex_custom_model": "openai.gpt-smoke"})
    assert turn(session, "mantle") == "Codex OK", session.messages
    assert calls[0]["path"] == "/v1/responses" and calls[0]["body"]["model"] == "openai.gpt-smoke"
    assert calls[0]["headers"]["authorization"] == "Bearer bedrock-key" and "tools" not in calls[0]["body"]

    # OpenAI compatible: the base URL with a QGIS authentication configuration, then none.
    from qgis.core import QgsAuthMethodConfig
    config = QgsAuthMethodConfig("Basic")
    config.setName("compatible")
    config.setConfig("username", "user")
    config.setConfig("password", "pass")
    ok, config = QgsApplication.authManager().storeAuthenticationConfig(config)
    assert ok
    session.update_settings({"codex_endpoint": "api", "codex_custom_model": "local-model", "codex_api_auth": "authcfg",
                             "codex_base_url": local + "/v1/", "codex_authcfg": config.id()})
    assert turn(session, "compatible") == "Codex OK", session.messages
    assert calls[0]["path"] == "/v1/responses" and calls[0]["body"]["model"] == "local-model"
    assert calls[0]["headers"]["authorization"] == "Basic dXNlcjpwYXNz" and "tools" not in calls[0]["body"]
    session.update_settings({"codex_authcfg": ""})
    assert turn(session, "no auth") == "Codex OK", session.messages
    assert "authorization" not in calls[0]["headers"]

    # A Bedrock API key from settings takes the place of the AWS credentials.
    assert credentials.store_api_key("codex_bedrock", "stored-bedrock-key")
    session.update_settings({"codex_endpoint": "amazon-bedrock", "codex_aws_auth": "bedrock_key",
                             "codex_region": "eu-west-1"})
    assert turn(session, "stored bedrock key") == "Codex OK", session.messages
    assert calls[0]["headers"]["authorization"] == "Bearer stored-bedrock-key"
    # An access key from settings signs the request, even with a Bedrock API key in the environment.
    assert credentials.store_api_key("codex_aws_secret", "settings-secret")
    session.update_settings({"codex_aws_auth": "aws", "codex_aws_access_key_id": "AKSETTINGS"})
    assert turn(session, "access key") == "Codex OK", session.messages
    assert calls[0]["headers"]["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKSETTINGS/")
    assert "/eu-west-1/bedrock-mantle/aws4_request" in calls[0]["headers"]["authorization"]
    session.shutdown()
server.shutdown()
print("PASS: API sessions")
