"""Call the model APIs directly through QGIS's network stack, with AgentProcess's signals.

QgsNetworkAccessManager applies the user's QGIS proxy and SSL settings and never blocks the
GUI. The session owns the transcript (api_protocol) and saves it, as a CLI keeps its session.
"""
import json
from uuid import uuid4

from qgis.core import QgsApplication, QgsNetworkAccessManager
from qgis.PyQt.QtCore import QByteArray, QObject, QTimer, QUrl, pyqtSignal
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest

from ..i18n import tr
from .api_protocol import (ClaudeTurn, EventStream, OpenAITurn, ServerSentEvents, claude_body,
                           endpoint_request, model_ids, models_request, openai_body)
from .protocol import InvalidResponse, build_system_prompt, parse_response, partial_strings


def list_models(provider, api_key, authcfg, done):
    """List the models of the provider's own API; done() gets their IDs, or None on failure."""
    url, headers = models_request(provider, api_key)
    request = QNetworkRequest(QUrl(url))
    for name, value in headers.items():
        request.setRawHeader(name.encode("ascii"), value.encode("utf-8"))
    if authcfg:
        ok, request = QgsApplication.authManager().updateNetworkRequest(request, authcfg)
        if not ok:
            done(None)
            return
    reply = QgsNetworkAccessManager.instance().get(request)

    def finished():
        ids = None
        if reply.error() == QNetworkReply.NetworkError.NoError:
            try:
                ids = model_ids(json.loads(bytes(reply.readAll())))
            except ValueError:
                pass
        reply.deleteLater()
        done(ids)
    reply.finished.connect(finished)


class ApiAgent(QObject):
    completed = pyqtSignal(dict)
    usage_updated = pyqtSignal(dict)
    progress = pyqtSignal(dict)
    session_opened = pyqtSignal(str)
    failed = pyqtSignal(str)
    invalid_response = pyqtSignal(str)
    # Never emitted: no CLI sign-in can fix a rejected key; AgentSession connects both agents alike.
    login_required = pyqtSignal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self.process = None  # The reply in flight; named as AgentProcess's for AgentSession.
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self.cancel(self.label + tr(" response did not finish within 5 minutes")))

    def request(self, transcript, prompt, images, provider, endpoint, model, api_key="", effort="",
                fast_mode=False, web_search=False, custom_prompt="", base_url="", authcfg="", region="",
                aws_keys=None):
        """Append the request to transcript and send it; the reply is appended when it completes."""
        if self.process is not None:
            raise RuntimeError(tr("Already waiting for a response"))
        self.label = "Codex" if provider == "codex" else "Claude"
        self.settings = dict(provider=provider, endpoint=endpoint, model=model, api_key=api_key,
                             base_url=base_url, authcfg=authcfg, region=region, aws_keys=aws_keys,
                             effort=effort, fast=fast_mode, web_search=web_search,
                             system=build_system_prompt(provider, custom_prompt))
        self.transcript = transcript
        transcript.append({"role": "user", "text": prompt, **({"images": list(images)} if images else {})})
        self.paused = []
        try:
            self._post()
        except Exception:
            transcript.pop()  # Never sent, so the next request starts from the same transcript.
            raise
        # Like a CLI session, the transcript now holds this request even if the reply fails.
        self.session_opened.emit(str(uuid4()))
        if self.process is not None:
            self.timer.start(300000)

    def _post(self):
        s = self.settings
        claude = s["provider"] == "claude"
        if claude:
            body = claude_body(self.transcript, s["system"], s["model"], s["effort"], s["fast"], s["web_search"],
                               bedrock=s["endpoint"] == "bedrock", extra=self.paused)
        else:
            body = openai_body(self.transcript, s["system"], s["model"], s["effort"], s["fast"], s["web_search"])
        data = json.dumps(body).encode("utf-8")
        url, headers = endpoint_request(s["provider"], s["endpoint"], s["model"], s["api_key"], data,
                                        s["base_url"], s["region"], s["aws_keys"])
        # Strict parsing keeps the encoded model ID in a Bedrock path exactly as signed.
        request = QNetworkRequest(QUrl.fromEncoded(QByteArray(url.encode("ascii")), QUrl.ParsingMode.StrictMode))
        for name, value in headers.items():
            request.setRawHeader(name.encode("ascii"), value.encode("utf-8"))
        if s["authcfg"]:
            # Any QGIS method applies: headers (Basic, API header, OAuth2) or client certificates.
            ok, request = QgsApplication.authManager().updateNetworkRequest(request, s["authcfg"])
            if not ok:
                raise ValueError(tr("Could not apply the QGIS authentication configuration. "
                                    "Check it in Mapsuke settings and the QGIS master password."))
        self.turn = ClaudeTurn() if claude else OpenAITurn()
        self.decoder = EventStream() if s["endpoint"] == "bedrock" else ServerSentEvents()
        self.received = 0
        self.error_body = bytearray()
        reply = QgsNetworkAccessManager.instance().post(request, QByteArray(data))
        # QGIS aborts a reply after its network timeout without data, but a model can reason
        # silently for longer; self.timer bounds the whole turn instead.
        quiet = reply.findChild(QTimer, "timeoutTimer")
        if quiet is not None:
            quiet.deleteLater()
        reply.readyRead.connect(self._read)
        reply.finished.connect(self._finished)
        self.process = reply

    def _status(self):
        return self.process.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)

    def _read(self):
        if self.process is None:
            return
        chunk = bytes(self.process.readAll())
        status = self._status()
        if status is not None and status >= 400:
            self.error_body.extend(chunk[:16000 - len(self.error_body)])
            return
        self.received += len(chunk)
        if self.received > 2_000_000:
            self.cancel(self.label + tr(" response exceeded the size limit"))
            return
        try:
            for event in self.decoder.feed(chunk):
                self.turn.apply(event)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            self.cancel(tr("Could not parse streamed response: ") + str(exc))
            return
        fields = partial_strings(self.turn.text)
        self.progress.emit({"message": fields.get("message", ""), "code": fields.get("code", "")})

    def _finished(self):
        if self.process is None:
            return
        self._read()
        if self.process is None:
            return
        reply = self.process
        status, error, error_text = self._status(), reply.error(), reply.errorString()
        self.process = None
        reply.deleteLater()
        if status is not None and status >= 400:
            try:
                data = json.loads(bytes(self.error_body))
                problem = data.get("error", data) if isinstance(data, dict) else data
                detail = problem.get("message") if isinstance(problem, dict) else None
                detail = detail or json.dumps(data)
            except ValueError:
                detail = bytes(self.error_body).decode("utf-8", errors="replace") or error_text
            detail = "HTTP " + str(status) + ": " + detail
            self.timer.stop()
            if status in (401, 403):
                self.failed.emit(self.label + (
                    tr(" rejected the API key. Check it in Mapsuke settings: ") if self.settings["api_key"]
                    else tr(" could not authenticate with the configured model service: ")) + detail)
            else:
                self.failed.emit(detail)
            return
        if error != QNetworkReply.NetworkError.NoError:
            self.timer.stop()
            self.failed.emit(error_text)
            return
        turn = self.turn
        if turn.usage:
            self.usage_updated.emit({**turn.usage, "model": turn.usage["model"] or self.settings["model"]})
        if isinstance(turn, ClaudeTurn) and turn.stop_reason == "pause_turn" and not turn.error:
            # A server tool (web search) paused the turn; resend so the model continues it.
            self.paused.append({"role": "assistant", "content": turn.content})
            try:
                self._post()
            except ValueError as exc:
                self.timer.stop()
                self.failed.emit(str(exc))
            return
        self.timer.stop()
        if turn.error or getattr(turn, "stop_reason", None) == "refusal":
            self.failed.emit(turn.error or tr("The model declined this request."))
            return
        if isinstance(turn, OpenAITurn) and not turn.done:
            self.failed.emit(self.label + tr(" response ended before completion"))
            return
        self.transcript.append({"role": "assistant", "text": turn.text or "{}"})
        try:
            response = parse_response(json.dumps({"result": turn.text}))
        except InvalidResponse as exc:
            self.invalid_response.emit(str(exc))
            return
        except ValueError as exc:
            self.failed.emit(str(exc))
            return
        self.completed.emit(response)

    def cancel(self, reason=tr("Stopped"), notify=True):
        if self.process is None:
            return
        reply, self.process = self.process, None
        self.timer.stop()
        reply.abort()
        reply.deleteLater()
        if notify:
            self.failed.emit(reason)

    def close(self):
        self.cancel()
