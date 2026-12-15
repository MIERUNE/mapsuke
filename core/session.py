"""One conversation with an agent CLI and the live QGIS runtime, independent of widgets.

Front ends render ``messages`` and react to signals; persistence, CLI turns, approval
decisions and Python execution all happen here, so a GUI dock and a future headless
front end share the same behavior.
"""
from ..i18n import tr
from pathlib import Path
from qgis.core import QgsApplication, QgsProcessingException
from qgis.PyQt.QtCore import QObject, QSettings, QTimer, pyqtSignal
from .agent import AgentProcess, default_executable, default_codex_executable
from .api import ApiAgent, list_models
from .api_protocol import claude_model_row, official_service, stored_key_name, uses_api
from .credentials import api_key
from .protocol import build_prompt
from .environment import environment
from .processing_provider import IMAGE_LIMIT, prepare_image
from .runtime import QgisRuntime
from .session_store import SessionStore
from .model_compat import custom_models, known_models, unavailable_reason
from .models import default_effort, has_effort, has_fast_mode
import json
from uuid import uuid4

# Replies speak as Mapsuke whichever CLI runs; older sessions stored the CLI name.
SPEAKER = "Mapsuke"
AGENT_ROLES = (SPEAKER, "Claude", "Codex")


IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")


def default_session_path():
    return Path(QgsApplication.qgisSettingsDirPath()) / "mapsuke/sessions.sqlite3"


def user_text(entry):
    """How a user entry reads in the transcript: its text, then any attached paths."""
    lines = [entry["content"]] if entry["content"] else []
    return "\n".join(lines + [tr("Attached: ") + path for path in entry.get("attachments", [])])


def new_message(role, text, code=""):
    """A saved transcript entry; question fields stay empty unless the agent asked."""
    return {"role": role, "text": text, "code": code, "question": "", "choices": [],
            "path_request": "", "path_suggestion": "", "suggestion": "", "approval": ""}


# (provider, QGIS authentication config ID) -> model IDs its API lists, or None while listing or after a failure.
LISTED_MODELS = {}

class AgentSession(QObject):
    # Transcript entries, by index into messages.
    message_added = pyqtSignal(int)
    message_changed = pyqtSignal(int)
    question_asked = pyqtSignal(int)
    approval_requested = pyqtSignal(int)
    # Transient information that is shown but never saved.
    notice = pyqtSignal(str)
    reasoning = pyqtSignal(str)
    status_changed = pyqtSignal(str)
    # Turn lifecycle.
    submitted = pyqtSignal(str)
    # Messages sent while busy wait in queued and join later CLI calls one at a time; on a stop they are
    # handed back as (text, attachments) for the input box.
    queue_changed = pyqtSignal()
    queue_returned = pyqtSignal(str, list)
    turn_started = pyqtSignal()
    busy_changed = pyqtSignal(bool)
    # The turn ended or is waiting on the user (answer or approval); carries a short summary.
    attention_needed = pyqtSignal(str)
    waiting_changed = pyqtSignal(bool)
    login_required = pyqtSignal(str)
    usage_changed = pyqtSignal()
    saved = pyqtSignal()
    # Another session was loaded or started; rebuild the transcript from messages.
    reset = pyqtSignal()
    # A chat was started or restored, including explicit reuse of an untouched chat.
    # Settings or the session list changed.
    changed = pyqtSignal()

    def __init__(self, parent=None, iface=None, session_path=None):
        super().__init__(parent)
        self.runtime = QgisRuntime(iface)
        session_path = Path(session_path or default_session_path())
        # API keys and Bedrock call the API directly; subscriptions run the CLI. self.agent is
        # whichever handled the latest request, so stopping reaches the one in flight.
        self.cli = AgentProcess(self, workdir=session_path.parent / "claude-workspace")
        self.api = ApiAgent(self)
        for agent in (self.cli, self.api):
            agent.session_opened.connect(self.on_session_opened)
            agent.completed.connect(self.on_response)
            agent.usage_updated.connect(self.on_usage_updated)
            agent.failed.connect(self.on_failure)
            agent.invalid_response.connect(self.on_invalid_response)
            agent.progress.connect(self.on_progress)
            agent.login_required.connect(self.on_login_required)
        self.agent = self.cli
        # The API conversation, kept as the CLI keeps its session; see api_protocol.
        self.api_messages = []
        settings = QSettings()
        self.options = {"executable": settings.value("mapsuke/executable", default_executable()),
                        "approval_mode": settings.value("mapsuke/approval_mode", "ask")}
        if self.options["approval_mode"] not in ("ask", "auto", "full_auto"):
            self.options["approval_mode"] = "ask"
        # Previously saved automatic modes have not necessarily received informed consent.
        if (self.options["approval_mode"] != "ask" and
                settings.value("mapsuke/consented_approval_mode", "") != self.options["approval_mode"]):
            self.options["approval_mode"] = "ask"
        settings.setValue("mapsuke/approval_mode", self.options["approval_mode"])
        self.options["provider"] = "claude"
        self.options["codex_capabilities"] = json.loads(settings.value("mapsuke/codex_capabilities", "{}"))
        self.options["codex_executable"] = settings.value("mapsuke/codex_executable", default_codex_executable())
        self.options["model"] = settings.value("mapsuke/model", "")
        self.options["effort"] = settings.value("mapsuke/claude_effort", "") or default_effort("claude", self.options["model"])
        self.options["fast_mode"] = settings.value("mapsuke/claude_fast_mode", False, type=bool)
        # New chats follow CLI availability; older chats retain their saved gates until edited.
        self.options["enable_skills"] = True
        self.options["claude_skills"] = {}
        self.options["claude_connectors"] = {}
        self.options["enable_connectors"] = True
        self.options["custom_prompt"] = settings.value("mapsuke/custom_prompt", "")
        for provider in ("claude", "codex"):
            self.options[provider + "_web_search"] = settings.value("mapsuke/" + provider + "_web_search", False, type=bool)
            endpoint = settings.value("mapsuke/" + provider + "_endpoint", "cli")
            # Earlier releases: "default" with subscription or API-key auth, and Codex's "openai-compatible".
            if endpoint in ("default", "openai-compatible"):
                if endpoint == "openai-compatible":
                    settings.setValue("mapsuke/" + provider + "_api_auth", "authcfg")
                else:
                    settings.remove("mapsuke/" + provider + "_base_url")
                endpoint = "api" if endpoint == "openai-compatible" or settings.value(
                    "mapsuke/" + provider + "_auth") == "api_key" else "cli"
                settings.setValue("mapsuke/" + provider + "_endpoint", endpoint)
                settings.remove("mapsuke/" + provider + "_auth")
            choices = ("cli", "api", "bedrock") if provider == "claude" else (
                "cli", "api", "amazon-bedrock-runtime", "amazon-bedrock")
            self.options[provider + "_endpoint"] = endpoint if endpoint in choices else "cli"
            for key, choices in (("api_auth", ("api_key", "authcfg")), ("aws_auth", ("aws", "bedrock_key"))):
                value = settings.value("mapsuke/" + provider + "_" + key, choices[0])
                self.options[provider + "_" + key] = value if value in choices else choices[0]
            # base_url: empty for the provider's own API. authcfg: QGIS authentication config ID.
            # aws_access_key_id: empty for the AWS credentials from the environment; its secret is in the auth DB.
            for key in ("custom_model", "base_url", "authcfg", "region", "aws_access_key_id"):
                self.options[provider + "_" + key] = settings.value("mapsuke/" + provider + "_" + key, "")
        self.options["notifications"] = settings.value("mapsuke/notifications", True, type=bool)
        # Hidden rather than enabled, so models added in later releases appear by default.
        self.options["disabled_models"] = json.loads(settings.value("mapsuke/disabled_models", "[]"))
        self.session_id = None
        self.session_title = ""
        self.context_usage = None
        self.store = SessionStore(session_path)
        self.agent_started = False
        self.native_session_id = None
        self.sent_history = 0
        self.request_history_end = 0
        self.history = []
        self.messages = []
        self.draft = ""
        self.streaming_index = None
        self.pending_code = None
        self.jobs = []
        self.queued = []
        self.running = False
        # One correction request per invalid reply; a valid reply or a stopped turn resets it.
        self.repair_attempted = False
        self.continuation = QTimer(self)
        self.continuation.setSingleShot(True)
        self.continuation.timeout.connect(self.request)

    def restore(self):
        """Open the last selected session, or persist a fresh one on first use."""
        last = QSettings().value("mapsuke/last_session", "")
        initial = last if last and self.store.exists(last) else self.store.latest_id()
        if initial:
            self.load(initial)
        else:
            self.save()

    @property
    def agent_label(self):
        return "Codex" if self.options["provider"] == "codex" else "Claude"

    @property
    def listed_title(self):
        title = self.session_title or next((
            (item["content"] or Path(item.get("attachments", [""])[0]).name)[:50].replace("\n", " ")
            for item in self.history if item["role"] == "user"), tr("New session"))
        return "[" + self.agent_label + "] " + title

    def log(self, role, text, code=""):
        self.messages.append(new_message(role, text, code))
        index = len(self.messages) - 1
        self.message_added.emit(index)
        return index

    def set_status(self, text):
        self.status_changed.emit(text)

    def set_running(self, busy):
        self.running = busy
        if not busy:
            self.waiting_changed.emit(False)
        self.busy_changed.emit(busy)

    # Settings

    def fast_mode_available(self):
        return has_fast_mode(official_service(self.options, self.options["provider"]),
                             self.known_models().get(self.options["model"]))

    def known_models(self):
        provider = self.options["provider"]
        return known_models(provider, self.options["codex_executable" if provider == "codex" else "executable"],
                            api=self.options[provider + "_endpoint"] == "api")

    def listed_api_models(self, on_ready):
        """The model IDs the provider's own API lists for this account, or None until listed.

        Listing never prompts for the QGIS master password: it starts only once the
        authentication database is unlocked, such as by the first request. on_ready()
        runs when a listing ends; a failed one stays None until the settings change.
        """
        provider = self.options["provider"]
        if self.options[provider + "_endpoint"] != "api" or not official_service(self.options, provider):
            return None
        authcfg = self.options[provider + "_authcfg"] if self.options[provider + "_api_auth"] == "authcfg" else ""
        cache_key = (provider, authcfg)
        if cache_key in LISTED_MODELS:
            return LISTED_MODELS[cache_key]
        if not QgsApplication.authManager().masterPasswordIsSet():
            return None
        name = stored_key_name(self.options, provider)
        key = api_key(name) if name else ""
        if name and not key:
            return None
        LISTED_MODELS[cache_key] = None

        def done(ids):
            LISTED_MODELS[cache_key] = ids
            on_ready()
        list_models(provider, key, authcfg, done)
        return None

    def effort_available(self):
        provider = self.options["provider"]
        if provider == "claude" and uses_api(self.options, provider):
            # The Messages API body carries effort only for table models that take it.
            try:
                row = claude_model_row(self.api_model())
            except ValueError:
                return False
            return bool(row and row.effort)
        return has_effort(provider, self.options["model"])

    def set_model(self, model):
        if self.running:
            return
        followed_default = self.options["effort"] == default_effort(self.options["provider"], self.options["model"])
        self.options["model"] = model
        QSettings().setValue("mapsuke/" + ("codex_model" if self.options["provider"] == "codex" else "model"), model)
        if followed_default:
            self.options["effort"] = default_effort(self.options["provider"], model)
            QSettings().setValue("mapsuke/" + self.options["provider"] + "_effort", self.options["effort"])
        if not self.fast_mode_available():
            self.options["fast_mode"] = False
        self.save()
        self.changed.emit()

    def set_effort(self, effort):
        if self.running:
            return
        self.options["effort"] = effort
        QSettings().setValue("mapsuke/" + self.options["provider"] + "_effort", effort)
        self.save()

    def set_fast_mode(self, enabled):
        if self.running or not self.fast_mode_available():
            return
        self.options["fast_mode"] = enabled
        QSettings().setValue("mapsuke/" + self.options["provider"] + "_fast_mode", enabled)
        self.save()

    def set_approval_mode(self, mode, record_consent=True):
        """The caller obtains informed consent before passing an automatic mode."""
        self.options["approval_mode"] = mode
        settings = QSettings()
        settings.setValue("mapsuke/approval_mode", mode)
        if record_consent:
            settings.setValue("mapsuke/consented_approval_mode", mode if mode != "ask" else "")

    def update_settings(self, values):
        LISTED_MODELS.clear()  # A new key or configuration may list other models.
        active_provider = self.options["provider"]
        next_options = {**self.options, **values}
        changed_routes = {provider for provider in ("claude", "codex")
                          if self.options[provider + "_endpoint"] != next_options[provider + "_endpoint"]}
        changed_backend = uses_api(self.options, active_provider) != uses_api(next_options, active_provider)
        self.options.update(values)
        settings = QSettings()
        for provider in changed_routes:
            settings.setValue("mapsuke/" + ("codex_model" if provider == "codex" else "model"), "")
        if active_provider in changed_routes or changed_backend:
            # Native CLI sessions cannot be resumed against a different model service, or by
            # the API; the next request sends the whole history instead.
            self.agent_started = False
            self.native_session_id = str(uuid4()) if active_provider == "claude" else None
            self.sent_history = 0
        if active_provider in changed_routes:
            self.options["model"] = ""
        for key, value in values.items():
            if key not in ("claude_skills", "claude_connectors", "enable_skills", "enable_connectors"):
                settings.setValue("mapsuke/" + key, json.dumps(value) if key in ("codex_capabilities", "disabled_models") else value)
        self.save()
        self.changed.emit()

    # Turns

    def submit(self, message, attachments=()):
        """Send a user message with dropped file paths; returns False when it was not accepted.

        While a turn runs, the message is queued. Queued messages join later CLI calls one
        at a time: after a Python run (steering) or as the next turn when one ends.
        """
        message = message.strip()
        attachments = list(dict.fromkeys(str(path) for path in attachments))
        if not (message or attachments):
            return False
        executable_key = "codex_executable" if self.options["provider"] == "codex" else "executable"
        if not uses_api(self.options, self.options["provider"]):
            if not self.options[executable_key]:
                self.log(tr("Error"), self.agent_label + tr(" executable path is required"))
                return False
            issue = unavailable_reason(self.options["provider"], self.options[executable_key],
                                       self.options["model"])
            if issue:
                self.log(tr("Error"), issue + tr(". Choose another model or update the CLI."))
                return False
        entry = {"role": "user", "content": message}
        if attachments:
            entry["attachments"] = attachments
            images = []
            for path in attachments:
                if Path(path).suffix.lower() in IMAGE_SUFFIXES and len(images) < IMAGE_LIMIT:
                    try:
                        images.append(prepare_image(path))
                    except QgsProcessingException:
                        pass
            if images:
                entry["attached_images"] = images
        self.submitted.emit(message)
        if self.running:
            self.queued.append(entry)
            self.queue_changed.emit()
            if self.pending_code is not None:
                # Answering an approval prompt with a message declines the code.
                self.send_now(len(self.queued) - 1)
            return True
        self.add_user_entry(entry)
        self.set_running(True)
        if not self.save():
            self.set_running(False)
            return False
        self.changed.emit()
        self.request()
        return True

    def add_user_entry(self, entry):
        self.history.append(entry)
        self.log(tr("You"), user_text(entry))

    def return_queued(self):
        if not self.queued:
            return
        entries, self.queued = self.queued, []
        self.queue_changed.emit()
        self.queue_returned.emit("\n\n".join(entry["content"] for entry in entries if entry["content"]),
                                 [path for entry in entries for path in entry.get("attachments", [])])

    def cancel_queued(self, index):
        if 0 <= index < len(self.queued):
            del self.queued[index]
            self.queue_changed.emit()

    def send_now(self, index):
        """Stop the current step and send queued message index next."""
        if not self.running or not 0 <= index < len(self.queued):
            return
        self.queued.insert(0, self.queued.pop(index))
        self.continuation.stop()
        if self.jobs or self.pending_code is not None or self.agent.process is not None:
            for job in self.jobs:
                job.cancel()
            self.jobs = []
            self.pending_code = None
            self.agent.cancel(notify=False)
            self.mark_interrupted()
            self.history.append({"role": "bridge", "content": (
                "Interrupted by a new user message. Work in progress (a response being generated, "
                "code awaiting approval or background Processing) was stopped and did not complete.")})
            self.log("QGIS", tr("Interrupted by your message."))
        self.request()

    def resume(self):
        """Resend the pending conversation, e.g. after signing in."""
        if self.running or not self.history:
            return
        self.set_running(True)
        self.request()

    def request(self):
        if not self.running:
            return
        if self.queued:
            # One message per CLI call, so each gets its own response.
            self.add_user_entry(self.queued.pop(0))
            self.queue_changed.emit()
        self.streaming_index = None
        self.turn_started.emit()
        self.set_status(SPEAKER + tr(" is working…"))
        self.waiting_changed.emit(True)
        try:
            delta = self.history[self.sent_history:] if self.agent_started else self.history
            if self.agent_started:
                delta = [entry for entry in delta if entry["role"] != "assistant"]
            prompt = build_prompt(delta, None if self.agent_started else environment(), generate_title=
                                  not self.session_title and not any(item["role"] == "assistant" for item in self.history),
                                  approval_mode=self.options["approval_mode"])
            images = [path for entry in delta
                      for path in (entry["content"].get("attached_images", [])
                                   if entry["role"] == "bridge" and isinstance(entry["content"], dict)
                                   else entry.get("attached_images", []) if entry["role"] == "user" else [])
                      if Path(path).is_file()]
            self.request_history_end = len(self.history)
            if len(prompt.encode("utf-8")) > 500000:
                raise ValueError(tr("Conversation limit reached. Start a new session."))
            provider = self.options["provider"]
            executable_key = "codex_executable" if provider == "codex" else "executable"
            key = ""
            endpoint = self.options[provider + "_endpoint"]
            key_name = stored_key_name(self.options, provider)
            if key_name:
                key = api_key(key_name)
                if not key:
                    raise ValueError(tr("No API key is available. Enter one in Mapsuke settings."))
            aws_keys = None
            if key_name == provider + "_aws_secret":
                aws_keys, key = (self.options[provider + "_aws_access_key_id"], key, ""), ""
            effort = self.options["effort"] if self.effort_available() else ""
            fast_mode = self.options["fast_mode"] and self.fast_mode_available()
            if uses_api(self.options, provider):
                if not self.agent_started:
                    self.api_messages = []
                self.agent = self.api
                api = endpoint == "api"
                # Bedrock and compatible servers offer no hosted web search Mapsuke can rely on.
                self.api.request(self.api_messages, prompt, images, provider, endpoint, self.api_model(),
                                 api_key=key, effort=effort, fast_mode=fast_mode,
                                 web_search=self.options[provider + "_web_search"] and official_service(self.options, provider),
                                 custom_prompt=self.options["custom_prompt"],
                                 base_url=self.options[provider + "_base_url"] if api else "",
                                 authcfg=self.options[provider + "_authcfg"]
                                 if api and self.options[provider + "_api_auth"] == "authcfg" else "",
                                 region="" if api else self.options[provider + "_region"], aws_keys=aws_keys)
                return
            self.agent = self.cli
            self.agent.request(self.options[executable_key], prompt, self.options["model"],
                               self.native_session_id or self.session_id, resume=self.agent_started,
                               provider=self.options["provider"],
                               enable_skills=self.options["enable_skills"],
                               claude_skills=self.options["claude_skills"],
                               claude_connectors=self.options["claude_connectors"],
                               web_search=self.options[self.options["provider"] + "_web_search"],
                               enable_connectors=self.options["enable_connectors"],
                               codex_capabilities=self.options["codex_capabilities"],
                               effort=effort, fast_mode=fast_mode,
                               custom_prompt=self.options["custom_prompt"], images=images)
        except Exception as exc:
            self.on_failure(str(exc))

    def api_model(self):
        """The model for an API call, which has no CLI default to fall back on."""
        provider = self.options["provider"]
        model = self.options["model"] or next(iter(custom_models(self.options[provider + "_custom_model"])), "")
        if not model and official_service(self.options, provider):
            # Claude's table and Codex's catalog list the newest model first.
            model = next(iter(self.known_models()), "")
        if not model:
            raise ValueError(tr("Choose a model. API calls have no default model."))
        return model

    def on_session_opened(self, session_id):
        # An init event means the CLI owns this session, including interrupted turns.
        self.agent_started = True
        self.native_session_id = session_id
        self.sent_history = self.request_history_end
        if not self.save():
            self.agent.cancel(tr("Could not save the session state"))

    def on_progress(self, preview):
        if not self.running or not any(preview.values()):
            return
        if preview.get("reasoning", ""):
            self.reasoning.emit(preview["reasoning"])
        if preview.get("message") or preview.get("code"):
            if self.streaming_index is None:
                self.streaming_index = self.log(SPEAKER, "")
            self.messages[self.streaming_index].update(text=preview["message"], code=preview["code"])
            self.message_changed.emit(self.streaming_index)
            self.waiting_changed.emit(False)
            self.set_status(SPEAKER + tr(" is responding…"))

    def on_response(self, response):
        if not self.running:
            return
        self.waiting_changed.emit(False)
        self.repair_attempted = False
        if not self.agent_started:
            self.on_session_opened(self.session_id)
        if not self.session_title and not any(item["role"] == "assistant" for item in self.history):
            self.session_title = " ".join(response.get("title", "").split())[:50]
        self.history.append({"role": "assistant", "content": response})
        index = self.log(SPEAKER, "") if self.streaming_index is None else self.streaming_index
        self.streaming_index = None
        self.messages[index].update(text=response["message"], code=response["code"])
        self.message_changed.emit(index)
        if not response["code"].strip():
            # Messages sent during the turn start the next one right away.
            if not self.queued:
                self.set_running(False)
            summary = response["message"]
            if response.get("question", "").strip():
                self.messages[index].update(
                    question=response["question"].strip(), choices=list(response.get("choices", [])),
                    path_request=response.get("path_request", ""),
                    path_suggestion=response.get("path_suggestion", ""))
                self.question_asked.emit(index)
                self.set_status(SPEAKER + tr(" is waiting for your answer"))
                summary = response["question"].strip()
            elif response.get("suggestion", "").strip():
                self.messages[index]["suggestion"] = response["suggestion"].strip()
                self.question_asked.emit(index)
            self.save()
            if self.queued:
                self.request()
                return
            self.attention_needed.emit(summary)
            return
        self.pending_code = response["code"]
        if not self.save():
            self.on_failure(tr("Code was not run because the session could not be saved"))
            return
        mode = self.options["approval_mode"]
        # A stated risk asks for approval in Auto; so does a reply with no assessment at all.
        risk = response.get("risk")
        needs_approval = mode == "ask" or (mode == "auto" and (risk is None or bool(risk.strip())))
        if not needs_approval:
            self.execute()
            return
        reason = (risk or "").strip()
        if not reason:
            reason = tr("Ask mode requires confirmation before running.") if mode == "ask" else tr("No AI risk assessment was provided, so confirmation is required.")
        # The reason stays on the code's own message as a record of what was approved.
        self.messages[index]["approval"] = reason
        self.approval_requested.emit(index)
        self.set_status(tr("Waiting for execution approval"))
        self.save()
        self.attention_needed.emit(tr("Waiting for execution approval") + ": " + reason)

    def execute(self):
        """Run the pending code; the front end calls this once the user approves."""
        if self.pending_code is None or not self.running:
            return
        self.waiting_changed.emit(False)
        code, self.pending_code = self.pending_code, None
        self.set_status(tr("Running Python…"))
        result = self.runtime.execute(code)
        jobs = self.runtime.take_jobs()
        self.history.append({"role": "bridge", "content": result})
        attached = "".join(tr("Image shown to the agent: ") + path + "\n"
                           for path in result.get("attached_images", []))
        self.log("QGIS · " + (tr("Run succeeded") if result["ok"] else tr("Run error")),
                 result["output"] + (result["error"] or "") + attached or tr("(No output)"))
        if not jobs:
            self.continue_after_execution()
        elif not self.save():
            for job in jobs:
                job.cancel()
            self.on_failure(tr("Stopped because execution results could not be saved"))
        else:
            self.jobs = jobs
            for job in jobs:
                job.on_done = self.on_job_done
            self.waiting_changed.emit(True)

    def on_job_done(self, job):
        if job not in self.jobs or not self.running:
            return
        summary = job.summary()
        content = {"background_processing": summary}
        if job.images:
            content["attached_images"] = list(job.images)
        self.history.append({"role": "bridge", "content": content})
        status = (tr("Background run succeeded") if summary["ok"] else
                  tr("Background run canceled") if summary["canceled"] else tr("Background run error"))
        self.log("QGIS · " + status, job.algorithm_id + "\n" +
                 json.dumps(summary["results"], ensure_ascii=False, indent=1) +
                 ("\n" + summary["log"] if summary["log"] else "") +
                 "".join("\n" + tr("Image shown to the agent: ") + path for path in job.images))
        self.runtime.refresh_canvas()
        if not all(other.done for other in self.jobs):
            self.save()
            return
        self.jobs = []
        self.waiting_changed.emit(False)
        self.continue_after_execution()

    def continue_after_execution(self):
        self.set_status(SPEAKER + tr(" is receiving execution results…"))
        # Yield to Qt so the canvas refresh and stop requests can be processed.
        if self.save():
            self.continuation.start(0)
        else:
            self.on_failure(tr("Stopped because execution results could not be saved"))

    def on_invalid_response(self, error):
        """Ask once, in the same CLI session, for a corrected reply; the rejected one never runs."""
        if not self.running:
            return
        if self.repair_attempted:
            self.on_failure(error)
            return
        self.repair_attempted = True
        if not self.agent_started:
            self.on_session_opened(self.session_id)
        self.mark_interrupted()
        self.history.append({"role": "bridge", "content": (
            "Your reply was rejected and nothing from it was run: " + error +
            "\nReply again with one response that follows the response schema and its field rules.")})
        self.log(tr("Response format error"),
                 error + tr("\nAsking the agent to correct its reply. Nothing from the rejected reply was run."))
        self.continue_after_execution()

    def on_failure(self, message, show=True):
        self.continuation.stop()
        self.repair_attempted = False
        self.waiting_changed.emit(False)
        self.pending_code = None
        self.history.append({"role": "bridge", "content": "Interaction stopped: " + message})
        self.mark_interrupted()
        if show:
            self.log(tr("Error / stopped"), message)
        self.set_running(False)
        self.return_queued()
        self.save()

    def mark_interrupted(self):
        if self.streaming_index is not None:
            index, self.streaming_index = self.streaming_index, None
            self.messages[index]["role"] = SPEAKER + " · " + tr("Response interrupted (not run)")
            self.message_changed.emit(index)

    def on_login_required(self, detail):
        self.on_failure(detail, show=False)
        self.login_required.emit(detail)

    def on_usage_updated(self, usage):
        self.context_usage = usage
        self.usage_changed.emit()

    def cancel(self):
        self.continuation.stop()
        if self.jobs:
            for job in self.jobs:
                job.cancel()
            self.jobs = []
            self.on_failure(tr("Stopped. The background Processing run was canceled."))
        elif self.agent.process is not None:
            self.agent.cancel()
        else:
            self.on_failure(tr("Stopped. Pending code was not run."))

    # Persistence

    def save(self):
        payload = {"version": 1, "title": self.session_title, "history": self.history, "model": self.options["model"],
                   "effort": self.options["effort"], "fast_mode": self.options["fast_mode"],
                   "draft": self.draft, "interrupted": self.running,
                   "agent_started": self.agent_started, "sent_history": self.sent_history,
                   "provider": self.options["provider"], "native_session_id": self.native_session_id,
                   "model_service": {"endpoint": self.options[self.options["provider"] + "_endpoint"],
                                     "api": uses_api(self.options, self.options["provider"])},
                   "api_messages": self.api_messages,
                   "context_usage": self.context_usage,
                   "codex_capabilities": self.options["codex_capabilities"],
                   "claude_skills": self.options["claude_skills"],
                   "claude_connectors": self.options["claude_connectors"],
                   "enable_skills": self.options["enable_skills"],
                   "enable_connectors": self.options["enable_connectors"],
                   "messages": [dict(message) for index, message in enumerate(self.messages)
                                if index != self.streaming_index]}
        try:
            self.session_id = self.store.save(self.session_id, self.listed_title, payload)
            QSettings().setValue("mapsuke/last_session", self.session_id)
            self.saved.emit()
            return True
        except Exception as exc:
            self.log(tr("Save error"), str(exc))
            self.set_status(tr("Could not save the session"))
            return False

    def load(self, session_id):
        try:
            payload = self.store.load(session_id)
        except Exception as exc:
            self.log(tr("Load error"), str(exc))
            return False
        self.session_id = session_id
        self.session_title = payload.get("title", "")
        self.context_usage = payload.get("context_usage")
        self.history = payload["history"]
        self.sent_history = payload.get("sent_history", 0)
        self.options["provider"] = payload.get("provider", "claude")
        self.options["codex_capabilities"] = payload.get("codex_capabilities", {})
        self.options["claude_skills"] = payload.get("claude_skills", {})
        self.options["claude_connectors"] = payload.get("claude_connectors", {})
        self.agent_started = payload.get("agent_started", False)
        self.native_session_id = payload.get("native_session_id")
        self.options["model"] = payload.get("model", "")
        self.api_messages = payload.get("api_messages", [])
        service = payload.get("model_service", {})
        # Earlier releases saved "default" for both the CLI and an API key, and "openai-compatible".
        saved = {"default": "api" if service.get("api") else "cli", "openai-compatible": "api"}.get(
            service.get("endpoint", "default"), service.get("endpoint"))
        moved = saved != self.options[self.options["provider"] + "_endpoint"]
        if moved or service.get("api", False) != uses_api(self.options, self.options["provider"]):
            self.agent_started = False
            self.native_session_id = str(uuid4()) if self.options["provider"] == "claude" else None
            self.sent_history = 0
        if moved:
            self.options["model"] = ""
        self.options["effort"] = payload.get("effort") or default_effort(self.options["provider"], self.options["model"])
        self.options["fast_mode"] = payload.get("fast_mode", False)
        for key in ("enable_skills", "enable_connectors"):
            self.options[key] = payload.get(key, False)
        self.draft = payload.get("draft", "")
        self.pending_code = None
        self.streaming_index = None
        self.runtime = QgisRuntime(self.runtime.iface)
        self.messages = []
        for message in payload["messages"]:
            entry = new_message(message["role"], message["text"], message["code"])
            if message.get("question"):
                entry.update(question=message["question"], choices=list(message.get("choices", [])),
                             path_request=message.get("path_request", ""),
                             path_suggestion=message.get("path_suggestion", ""))
            elif message.get("suggestion"):
                entry["suggestion"] = message["suggestion"]
            entry["approval"] = message.get("approval", "")
            self.messages.append(entry)
        self.reset.emit()
        if self.history:
            note = tr("Session restored. Work continues on the current QGIS project.")
            if payload.get("interrupted"):
                note += tr(" The previous operation ended early; some changes may have been applied.")
            self.notice.emit(note)
        self.save()
        self.changed.emit()
        return True

    def open_question_index(self):
        """The latest agent question or suggestion that can still be answered, if any."""
        for index in range(len(self.messages) - 1, -1, -1):
            message = self.messages[index]
            if message["role"] in (tr("You"),) + AGENT_ROLES:
                return index if message["role"] != tr("You") and (
                    message["question"] or message["suggestion"]) else None
        return None

    def switch_to(self, session_id):
        if self.running or not session_id or session_id == self.session_id:
            return
        if self.save():
            self.load(session_id)

    def delete_past_sessions(self):
        if self.running:
            return False
        if not self.save():
            return False
        self.store.delete_others(self.session_id)
        self.changed.emit()
        return True

    def new_chat(self, provider=None):
        """Start a session; an untouched one is reused, switching its provider if asked."""
        if self.running:
            return
        provider = provider or self.options["provider"]
        if not self.history and not self.agent_started and not self.draft.strip():
            if provider != self.options["provider"]:
                previous = {key: self.options[key] for key in ("provider", "model", "effort", "fast_mode")}
                self.options["provider"] = provider
                self.options["model"] = QSettings().value("mapsuke/" + ("codex_model" if provider == "codex" else "model"), "")
                self.options["effort"] = (QSettings().value("mapsuke/" + provider + "_effort", "")
                                          or default_effort(provider, self.options["model"]))
                self.options["fast_mode"] = QSettings().value("mapsuke/" + provider + "_fast_mode", False, type=bool)
                if not self.save():
                    self.options.update(previous)
                self.changed.emit()
            return
        if self.save():
            self.start(provider)

    def start(self, provider=None):
        self.options["codex_capabilities"] = json.loads(QSettings().value("mapsuke/codex_capabilities", "{}"))
        if provider is not None:
            self.options["provider"] = provider
        self.agent_started = False
        self.native_session_id = None
        self.sent_history = 0
        self.api_messages = []
        self.session_id = None
        self.session_title = ""
        self.context_usage = None
        self.history = []
        self.messages = []
        self.draft = ""
        self.pending_code = None
        self.streaming_index = None
        self.runtime = QgisRuntime(self.runtime.iface)
        self.options["model"] = QSettings().value("mapsuke/" + ("codex_model" if self.options["provider"] == "codex" else "model"), "")
        self.options["effort"] = (QSettings().value("mapsuke/" + self.options["provider"] + "_effort", "")
                                  or default_effort(self.options["provider"], self.options["model"]))
        self.options["fast_mode"] = QSettings().value("mapsuke/" + self.options["provider"] + "_fast_mode", False, type=bool)
        self.options["enable_skills"] = True
        self.options["claude_skills"] = {}
        self.options["claude_connectors"] = {}
        self.options["enable_connectors"] = True
        self.reset.emit()
        self.notice.emit(tr("Started a new session."))
        self.save()
        self.changed.emit()

    def shutdown(self):
        self.continuation.stop()
        if self.running:
            self.cancel()
        self.save()
        self.cli.close()
        self.api.close()
        self.store.close()
