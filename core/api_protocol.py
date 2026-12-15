"""Direct model API calls without the CLIs: request bodies, AWS signing and stream decoding.

Nothing here needs Qt or third-party packages, since QGIS's Python ships neither the
provider SDKs nor boto3; core.api sends what this module builds.
"""
import base64
import configparser
import datetime
import hashlib
import hmac
import json
import os
import struct
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit

from ..i18n import tr
from .models import MODELS
from .protocol import SCHEMA

ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
OPENAI_BASE_URL = "https://api.openai.com/v1"


# A provider's connection ("_endpoint") is "cli", "api" (its own API or a compatible server at
# "_base_url"), or a Bedrock service: "bedrock" for Claude, "amazon-bedrock-runtime" or
# "amazon-bedrock" (Mantle) for Codex.

def uses_api(options, provider):
    """Only the CLI connection runs a CLI; the others call the model API directly."""
    return options[provider + "_endpoint"] != "cli"


def official_service(options, provider):
    """The CLI or the provider's own API, whose models, fast mode and web search Mapsuke knows."""
    endpoint = options[provider + "_endpoint"]
    return endpoint == "cli" or (endpoint == "api" and not options.get(provider + "_base_url"))


def stored_key_name(options, provider):
    """The name of the key the connection sends from the QGIS authentication database, or None."""
    endpoint = options[provider + "_endpoint"]
    if endpoint == "api":
        return provider if options[provider + "_api_auth"] == "api_key" else None
    if endpoint != "cli" and options[provider + "_aws_auth"] == "bedrock_key":
        return provider + "_bedrock"
    if endpoint != "cli" and options.get(provider + "_aws_access_key_id"):
        return provider + "_aws_secret"
    return None


def claude_model_row(model):
    """The table row for a model ID, also inside a Bedrock ID such as global.anthropic.claude-opus-5-5."""
    matches = [known for known in MODELS if known and known in model]
    return MODELS[max(matches, key=len)] if matches else None


def _without_array_bounds(schema):
    # Claude's structured outputs reject maxItems; parse_response still enforces it.
    if isinstance(schema, dict):
        return {key: _without_array_bounds(value) for key, value in schema.items() if key != "maxItems"}
    if isinstance(schema, list):
        return [_without_array_bounds(value) for value in schema]
    return schema


def _images(turn):
    """(media type, base64) per attached image; a deleted image becomes a note instead."""
    for path in turn.get("images", ()):
        try:
            data = base64.b64encode(Path(path).read_bytes()).decode("ascii")
        except OSError:
            yield None, "[Image no longer available: " + path + "]"
            continue
        yield ("image/jpeg" if Path(path).suffix.lower() in (".jpg", ".jpeg") else "image/png"), data


# A transcript is what the CLI would keep as its session: {"role": "user", "text", "images"}
# for each request and {"role": "assistant", "text"} for each reply's JSON. Replies are kept
# as text only, so no thinking block ever needs replaying unchanged.

def claude_body(transcript, system, model, effort="", fast=False, web_search=False, bedrock=False, extra=()):
    """A streaming Messages request; extra continues a paused turn with its server tool blocks."""
    messages = []
    for turn in transcript:
        content = []
        for media, data in _images(turn):
            content.append({"type": "text", "text": data} if media is None else
                           {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}})
        content.append({"type": "text", "text": turn["text"]})
        messages.append({"role": turn["role"], "content": content})
    messages[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
    body = {"max_tokens": 64000,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages + list(extra),
            "output_config": {"format": {"type": "json_schema", "schema": _without_array_bounds(SCHEMA)}}}
    if bedrock:
        body["anthropic_version"] = "bedrock-2023-05-31"
    else:
        body.update(model=model, stream=True)
    row = claude_model_row(model)
    current = bool(row and row.effort)  # 4.6 and later: adaptive thinking, effort, newer web tools
    if current:
        body["thinking"] = {"type": "adaptive"}
        if effort:
            body["output_config"]["effort"] = effort
    if fast:
        body["speed"] = "fast"
    if web_search:
        body["tools"] = [
            {"type": "web_search_20260318" if current else "web_search_20250305", "name": "web_search"},
            {"type": "web_fetch_20260318" if current else "web_fetch_20250910", "name": "web_fetch"}]
    return body


def openai_body(transcript, system, model, effort="", fast=False, web_search=False):
    """A streaming Responses request that the provider does not store."""
    items = []
    for turn in transcript:
        if turn["role"] == "assistant":
            items.append({"role": "assistant", "content": turn["text"]})
            continue
        content = [{"type": "input_text", "text": data} if media is None else
                   {"type": "input_image", "image_url": "data:" + media + ";base64," + data}
                   for media, data in _images(turn)]
        content.append({"type": "input_text", "text": turn["text"]})
        items.append({"role": "user", "content": content})
    body = {"model": model, "instructions": system, "input": items, "stream": True, "store": False,
            "text": {"format": {"type": "json_schema", "name": "mapsuke_response", "schema": SCHEMA,
                                "strict": True}}}
    if effort:
        body["reasoning"] = {"effort": effort}
    if fast:
        body["service_tier"] = "priority"
    if web_search:
        body["tools"] = [{"type": "web_search"}]
    return body


def models_request(provider, api_key):
    """Return (url, headers) that list the models of the provider's own API."""
    if provider == "claude":
        headers = {"anthropic-version": "2023-06-01", **({"x-api-key": api_key} if api_key else {})}
        return ANTHROPIC_BASE_URL + "/models?limit=1000", headers
    return OPENAI_BASE_URL + "/models", {"authorization": "Bearer " + api_key} if api_key else {}


def model_ids(data):
    """The IDs in a model list from either API."""
    entries = data.get("data") if isinstance(data, dict) else None
    return {entry["id"] for entry in entries or () if isinstance(entry, dict) and isinstance(entry.get("id"), str)}


# Amazon Bedrock

def _ini(path, section, key):
    parser = configparser.RawConfigParser()
    try:
        parser.read(Path(path).expanduser(), encoding="utf-8")
    except (OSError, configparser.Error):
        return ""
    return parser.get(section, key, fallback="").strip()


def _profile():
    return os.environ.get("AWS_PROFILE") or os.environ.get("AWS_DEFAULT_PROFILE") or "default"


def aws_region(region=""):
    """The Region from Mapsuke's settings, else the environment, else the AWS config file."""
    profile = _profile()
    return (region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or
            _ini(os.environ.get("AWS_CONFIG_FILE") or "~/.aws/config",
                 "default" if profile == "default" else "profile " + profile, "region"))


def _require_region(region):
    if not region:
        raise ValueError(tr("No AWS Region is set. Enter one in Mapsuke settings, "
                            "or set AWS_REGION or a region in ~/.aws/config."))
    return region


def aws_auth(region=""):
    """Return (region, bearer token or None, (key, secret, session token) or None) as the CLIs find them.

    Order: AWS_BEARER_TOKEN_BEDROCK, then botocore's full chain when QGIS can import it,
    else static keys from the environment or the shared credentials file. Raises ValueError.
    """
    profile = _profile()
    region = aws_region(region)
    token = os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "").strip()
    keys = None
    if not token:
        try:
            import botocore.session
        except ImportError:
            botocore = None
        if botocore is not None:
            try:
                session = botocore.session.Session()
                found = session.get_credentials()
                frozen = found and found.get_frozen_credentials()
                keys = frozen and (frozen.access_key, frozen.secret_key, frozen.token or "")
                region = region or session.get_config_variable("region") or ""
            except Exception as exc:  # botocore raises its own types for SSO, profiles and so on.
                raise ValueError(tr("Could not read AWS credentials: ") + str(exc)) from exc
        elif os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"):
            keys = (os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"],
                    os.environ.get("AWS_SESSION_TOKEN", ""))
        else:
            # ponytail: static keys only without boto3; SSO, assume-role and credential_process need botocore.
            path = os.environ.get("AWS_SHARED_CREDENTIALS_FILE") or "~/.aws/credentials"
            key, secret = _ini(path, profile, "aws_access_key_id"), _ini(path, profile, "aws_secret_access_key")
            keys = (key, secret, _ini(path, profile, "aws_session_token")) if key and secret else None
    if not token and not keys:
        raise ValueError(tr("No AWS credentials found. Set AWS_BEARER_TOKEN_BEDROCK or AWS access keys, "
                            "or install boto3 in QGIS's Python for SSO and other AWS profiles."))
    return _require_region(region), token or None, keys


def sigv4_headers(method, url, body, region, service, key, secret, token, headers=None, now=None):
    """Sign a request with AWS Signature Version 4; returns the headers to send, without Host."""
    parts = urlsplit(url)
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    signed = {name.lower(): " ".join(str(value).split()) for name, value in (headers or {}).items()}
    signed.update({"host": parts.netloc, "x-amz-date": stamp})
    if token:
        signed["x-amz-security-token"] = token
    names = sorted(signed)
    query = "&".join(quote(name, safe="-_.~") + "=" + quote(value, safe="-_.~")
                     for name, value in sorted(parse_qsl(parts.query, keep_blank_values=True)))
    # The path is sent percent-encoded once; services other than S3 sign it encoded twice.
    canonical = "\n".join([method, quote(parts.path or "/", safe="/-_.~"), query,
                           "".join(name + ":" + signed[name] + "\n" for name in names),
                           ";".join(names), hashlib.sha256(body).hexdigest()])
    scope = "/".join([stamp[:8], region, service, "aws4_request"])
    text = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    signing_key = ("AWS4" + secret).encode()
    for part in scope.split("/"):
        signing_key = hmac.new(signing_key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(signing_key, text.encode(), hashlib.sha256).hexdigest()
    signed["authorization"] = ("AWS4-HMAC-SHA256 Credential=" + key + "/" + scope +
                               ", SignedHeaders=" + ";".join(names) + ", Signature=" + signature)
    del signed["host"]
    return signed


def endpoint_request(provider, endpoint, model, api_key, body, base_url="", region="", aws_keys=None):
    """Return (url, headers) for a JSON body; raises ValueError when credentials are missing.

    api_key is the stored API key or Bedrock API key, or "" for none. Without one, "api" sends
    no credentials (core.api applies a chosen QGIS authentication configuration) and Bedrock
    signs with aws_keys, the (key, secret, session token) from settings, else the AWS credentials.
    """
    headers = {"content-type": "application/json"}
    if endpoint == "api":
        if provider == "claude":
            headers["anthropic-version"] = "2023-06-01"
            if api_key:
                headers["x-api-key"] = api_key
            return (base_url or ANTHROPIC_BASE_URL).rstrip("/") + "/messages", headers
        if api_key:
            headers["authorization"] = "Bearer " + api_key
        return (base_url or OPENAI_BASE_URL).rstrip("/") + "/responses", headers
    if api_key or aws_keys:
        region, token, keys = _require_region(aws_region(region)), api_key or None, aws_keys
    else:
        region, token, keys = aws_auth(region)
    if provider == "claude":
        url = ("https://bedrock-runtime." + region + ".amazonaws.com/model/" + quote(model, safe="") +
               "/invoke-with-response-stream")
        service = "bedrock"
    elif endpoint == "amazon-bedrock-runtime":
        url, service = "https://bedrock-runtime." + region + ".amazonaws.com/openai/v1/responses", "bedrock"
    else:  # Mantle
        url, service = "https://bedrock-mantle." + region + ".api.aws/v1/responses", "bedrock-mantle"
    if token:
        return url, {**headers, "authorization": "Bearer " + token}
    return url, sigv4_headers("POST", url, body, region, service, *keys, headers=headers)


# Streams

class ServerSentEvents:
    """Decode the JSON data of server-sent events across arbitrary network chunks."""
    def __init__(self):
        self.buffer = bytearray()
        self.data = []

    def feed(self, chunk):
        self.buffer.extend(chunk)
        *lines, rest = self.buffer.split(b"\n")
        self.buffer = bytearray(rest)
        events = []
        for line in lines:
            line = line.rstrip(b"\r")
            if line.startswith(b"data:"):
                self.data.append(line[5:].lstrip(b" "))
            elif not line and self.data:
                data, self.data = b"\n".join(self.data), []
                if data != b"[DONE]":
                    events.append(json.loads(data))
        return events


class EventStream:
    """Decode AWS event-stream frames; Bedrock wraps each Messages event in base64 "bytes"."""
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, chunk):
        self.buffer.extend(chunk)
        events = []
        while len(self.buffer) >= 12:
            total, header_length = struct.unpack(">II", self.buffer[:8])
            if total < 16:
                raise ValueError(tr("Invalid Bedrock event stream"))
            if len(self.buffer) < total:
                break
            payload = json.loads(bytes(self.buffer[12 + header_length:total - 4]) or b"{}")
            del self.buffer[:total]
            # TLS already guards integrity, so the frame CRCs are not checked.
            if "bytes" in payload:
                events.append(json.loads(base64.b64decode(payload["bytes"])))
            else:
                events.append({"type": "error", "error": {"message": payload.get("message") or json.dumps(payload)}})
        return events


class ClaudeTurn:
    """Rebuild a Messages response from its stream events."""
    def __init__(self):
        self.blocks = {}
        self.inputs = {}
        self.stop_reason = None
        self.usage = None
        self.error = None

    def apply(self, event):
        kind = event.get("type")
        index = event.get("index")
        if kind == "message_start":
            message = event.get("message", {})
            usage = message.get("usage") or {}
            self.usage = {"tokens": sum(usage.get(key) or 0 for key in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
                "model": message.get("model", ""), "source": "request"}
        elif kind == "content_block_start":
            self.blocks[index] = dict(event["content_block"])
        elif kind == "content_block_delta":
            block, delta = self.blocks[index], event["delta"]
            if delta["type"] == "text_delta":
                block["text"] = block.get("text", "") + delta["text"]
            elif delta["type"] == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta["thinking"]
            elif delta["type"] == "signature_delta":
                block["signature"] = delta["signature"]
            elif delta["type"] == "input_json_delta":
                self.inputs[index] = self.inputs.get(index, "") + delta["partial_json"]
            elif delta["type"] == "citations_delta":
                block.setdefault("citations", []).append(delta["citation"])
        elif kind == "content_block_stop" and index in self.inputs:
            self.blocks[index]["input"] = json.loads(self.inputs.pop(index) or "{}")
        elif kind == "message_delta":
            self.stop_reason = event.get("delta", {}).get("stop_reason") or self.stop_reason
        elif kind == "error":
            self.error = event.get("error", {}).get("message") or json.dumps(event)

    @property
    def content(self):
        return [self.blocks[index] for index in sorted(self.blocks)]

    @property
    def text(self):
        return "".join(block.get("text", "") for block in self.content if block.get("type") == "text")


class OpenAITurn:
    """Collect a Responses stream's output text, usage and failure."""
    def __init__(self):
        self.text = ""
        self.usage = None
        self.error = None
        self.done = False

    def apply(self, event):
        kind = event.get("type")
        response = event.get("response") or {}
        if kind == "response.output_text.delta":
            self.text += event.get("delta", "")
        elif kind == "response.refusal.done":
            self.error = tr("The model declined: ") + event.get("refusal", "")
        elif kind == "response.completed":
            self.done = True
            usage = response.get("usage") or {}
            if type(usage.get("input_tokens")) is int:
                self.usage = {"tokens": usage["input_tokens"], "model": response.get("model", ""), "source": "turn"}
        elif kind == "response.incomplete":
            reason = (response.get("incomplete_details") or {}).get("reason", "")
            self.error = tr("The response ended early: ") + reason
        elif kind in ("response.failed", "error"):
            error = response.get("error") or event.get("error") or event
            self.error = (error.get("message") if isinstance(error, dict) else str(error)) or json.dumps(event)
