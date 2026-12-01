from ..i18n import tr
from qgis.PyQt.QtCore import Qt, QSize, QTimer, pyqtSignal
from pathlib import Path
from qgis.PyQt.QtWidgets import (QApplication, QBoxLayout, QCheckBox, QComboBox, QDialog, QDockWidget, QFileDialog,
                                QFrame, QHBoxLayout, QMenu, QMessageBox, QLabel, QPushButton, QScrollArea,
                                QSystemTrayIcon, QToolButton, QVBoxLayout, QWidget)
from .chat import (ChatInput, ChatTranscript, ContextRing, ElidedLabel, SettingsDialog, attachable,
                   attachment_paths)
from ..core.auth import LoginProcess
from ..core.session import AgentSession, user_text
from .session_picker import SessionPicker
from .icons import icon
from ..core.usage import context_meter
from ..core.model_compat import picker_models, unavailable_reason


class AgentDock(QDockWidget):
    """Chat dock over one AgentSession; it renders state and forwards user actions."""
    models_inspected = pyqtSignal()

    def __init__(self, iface, session_path=None):
        super().__init__("Mapsuke", iface.mainWindow())
        self.setObjectName("MapsukeDock")
        self.session = session = AgentSession(self, iface, session_path)
        session.message_added.connect(self.on_message_added)
        session.message_changed.connect(self.on_message_changed)
        session.question_asked.connect(self.on_question_asked)
        session.approval_requested.connect(self.on_approval_requested)
        session.notice.connect(self.transcript_notice)
        session.reasoning.connect(self.on_reasoning)
        session.status_changed.connect(self.set_status)
        session.submitted.connect(self.on_submitted)
        session.queue_changed.connect(self.show_queue)
        session.queue_returned.connect(self.on_queue_returned)
        session.turn_started.connect(self.on_turn_started)
        session.attention_needed.connect(self.notify)
        session.busy_changed.connect(self.set_busy)
        session.waiting_changed.connect(self.show_wait_indicator)
        session.login_required.connect(self.on_login_required)
        session.usage_changed.connect(self.update_context_meter)
        session.saved.connect(self.on_saved)
        session.reset.connect(self.on_reset)
        session.changed.connect(self.refresh_sessions)
        session.opened.connect(self.prepare_bundled_skills)
        self.models_inspected.connect(self.refresh_sessions)
        self.login = LoginProcess(self)
        self.login.url_found.connect(self.on_login_url)
        self.login.finished.connect(self.on_login_finished)
        self.reasoning_notice = None
        self.tray = None
        body = QWidget()
        layout = QVBoxLayout(body)
        body.setObjectName("chatBody")
        body.setStyleSheet("""
            QWidget#chatBody { background: palette(base); }
            QFrame#agentBubble { background: palette(alternate-base); border-radius: 12px; }
            QFrame#userBubble { background: palette(highlight); color: palette(highlighted-text); border-radius: 12px; }
            QFrame#userBubble QLabel, QFrame#userBubble QTextBrowser { color: palette(highlighted-text); }
            QLabel#messageRole { font-weight: 600; font-size: 11px; }
            QLabel#agentQuestion { font-weight: 600; padding-top: 4px; }
            QPushButton#agentChoice { text-align: left; color: palette(text); }
            QLabel#questionHint { color: palette(window-text); font-size: 11px; }
            QToolButton#stepsToggle { border: none; font-size: 11px; }
            QWidget#stepsBody QFrame#agentBubble { background: transparent; border-left: 2px solid palette(midlight); border-radius: 0; }
            QWidget#stepsBody QTextBrowser { font-size: 11px; }
            QPlainTextEdit { border: 1px solid palette(mid); border-radius: 8px; padding: 8px; }
            QPushButton { padding: 6px 10px; }
            QComboBox { color: palette(text); }
            QToolButton#iconButton::menu-indicator { image: none; width: 0; }
        """)
        header = QHBoxLayout()
        self.reset = self.icon_button("new_session", tr("New session"))
        self.reset.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        new_menu = QMenu(self.reset)
        for label, provider in (("Claude", "claude"), ("Codex", "codex")):
            new_menu.addAction(label, lambda checked=False, provider=provider: self.session.new_chat(provider))
        self.reset.setMenu(new_menu)
        self.sessions = QComboBox()
        self.sessions.setMinimumContentsLength(12)
        self.sessions.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.sessions.setToolTip(tr("Switch sessions (autosaved)"))
        self.all_sessions_button = self.icon_button("sessions", tr("Sessions"))
        self.settings_button = self.icon_button("settings", tr("Settings"))
        header.addWidget(self.reset)
        header.addWidget(self.sessions, 1)
        header.addWidget(self.all_sessions_button)
        header.addWidget(self.settings_button)
        layout.addLayout(header)
        self.transcript = ChatTranscript()
        self.transcript.send_now_requested.connect(session.send_now)
        self.transcript.cancel_requested.connect(session.cancel_queued)
        layout.addWidget(self.transcript, 1)
        status_row = QHBoxLayout()
        self.status = ElidedLabel()
        self.status.hide()
        status_row.addWidget(self.status)
        self.wait_indicator = QLabel()
        self.wait_indicator.setAccessibleName(tr("Waiting for response"))
        self.wait_indicator.setFixedWidth(self.wait_indicator.fontMetrics().horizontalAdvance("◐") + 4)
        status_row.addWidget(self.wait_indicator)
        status_row.addStretch()
        layout.addLayout(status_row)
        self.wait_frames = ("◐", "◓", "◑", "◒")
        self.wait_frame = 0
        self.wait_timer = QTimer(self)
        self.wait_timer.setInterval(150)
        self.wait_timer.timeout.connect(self.advance_wait_indicator)
        self.wait_indicator.hide()
        self.attachments = []
        self.last_queued = None
        self.attachment_bar = QScrollArea()
        self.attachment_bar.setWidgetResizable(True)
        self.attachment_bar.setFrameShape(QFrame.Shape.NoFrame)
        self.attachment_bar.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.attachment_bar.hide()
        layout.addWidget(self.attachment_bar)
        self.input = ChatInput()
        self.input.setFixedHeight(88)
        layout.addWidget(self.input)
        controls = QHBoxLayout()
        controls.setContentsMargins(2, 0, 2, 0)
        self.attach_button = self.icon_button("add", tr("Attach files or a folder"))
        self.attach_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        attach_menu = QMenu(self.attach_button)
        attach_menu.addAction(tr("Files…"), lambda: self.add_attachments(
            QFileDialog.getOpenFileNames(self, tr("Attach files"))[0]))
        attach_menu.addAction(tr("Folder…"), lambda: self.add_attachments(
            [path for path in [QFileDialog.getExistingDirectory(self, tr("Attach folder"))] if path]))
        self.attach_button.setMenu(attach_menu)
        controls.addWidget(self.attach_button)
        self.context_ring = ContextRing()
        controls.addWidget(self.context_ring)
        self.approval_selector = QComboBox()
        self.approval_selector.setAccessibleName(tr("Approval mode"))
        self.approval_selector.setToolTip(tr("Ask: confirm each run / Auto: AI assesses risk / Full auto: run without confirmation"))
        for label, mode in (("Ask", "ask"), ("Auto", "auto"), ("Full auto", "full_auto")):
            self.approval_selector.addItem(label, mode)
        self.approval_selector.setCurrentIndex(self.approval_selector.findData(session.options["approval_mode"]))
        self.approval_selector.currentIndexChanged.connect(self.select_approval_mode)
        controls.addWidget(self.approval_selector)
        self.model_selector = QComboBox()
        # Room for the model names offered; sized by content, Qt measures it once, possibly while still empty.
        self.model_selector.setMinimumContentsLength(12)
        self.model_selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.model_selector.setAccessibleName(tr("Model"))
        self.model_selector.setToolTip(tr("Model for this session. Default follows the CLI settings."))
        controls.addWidget(self.model_selector)
        self.effort_selector = QComboBox()
        self.effort_selector.setAccessibleName("Effort")
        self.effort_selector.setToolTip(tr("Reasoning effort for the next response. Levels and availability vary by model and CLI."))
        for label, effort in (("Low", "low"), ("Medium", "medium"),
                              ("High", "high"), ("Xhigh", "xhigh"), ("Max", "max")):
            self.effort_selector.addItem(label, effort)
        controls.addWidget(self.effort_selector)
        self.fast_mode = QCheckBox("Fast")
        self.fast_mode.setAccessibleName("Fast mode")
        self.fast_mode.setToolTip(tr("Use fast mode for the next response. Requires a supported model and account."))
        controls.addWidget(self.fast_mode)
        controls.addStretch()
        # Shown under the code awaiting approval, so the control row never widens the dock.
        self.run = QPushButton(tr("Run once"))
        self.run_auto = QPushButton(tr("Run Auto"))
        self.run_auto.setToolTip(tr("Run, then switch to Auto: code the AI considers safe runs without confirmation"))
        self.run_always = QPushButton(tr("Run Full auto"))
        self.run_always.setToolTip(tr("Run, then switch to Full auto: all code runs without confirmation"))
        self.approval_bar = QWidget(self)
        approval_row = QHBoxLayout(self.approval_bar)
        approval_row.setContentsMargins(0, 0, 0, 0)
        approval_row.addStretch()
        for button in (self.run, self.run_auto, self.run_always):
            approval_row.addWidget(button)
        self.send = self.icon_button("send", tr("Send"), 26)
        self.stop = self.icon_button("stop", tr("Stop"), 26)
        # The stop button keeps its room while hidden: QGIS widens a dock whose minimum width grows
        # and never narrows it again.
        policy = self.stop.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.stop.setSizePolicy(policy)
        self.send_row = QHBoxLayout()
        self.send_row.addWidget(self.send)
        self.send_row.addWidget(self.stop)
        controls.addLayout(self.send_row)
        layout.addLayout(controls)
        self.setWidget(body)
        self.send.clicked.connect(self.submit)
        self.input.submitted.connect(self.submit)
        self.input.files_attached.connect(self.add_attachments)
        self.setAcceptDrops(True)
        self.settings_button.clicked.connect(self.open_settings)
        self.run.clicked.connect(self.execute)
        self.run_auto.clicked.connect(lambda: self.run_and_switch("auto"))
        self.run_always.clicked.connect(lambda: self.run_and_switch("full_auto"))
        self.stop.clicked.connect(session.cancel)
        self.sessions.currentIndexChanged.connect(self.switch_session)
        self.all_sessions_button.clicked.connect(self.open_session_picker)
        self.model_selector.currentIndexChanged.connect(self.select_model)
        self.effort_selector.currentIndexChanged.connect(self.select_effort)
        self.fast_mode.toggled.connect(self.select_fast_mode)
        self.set_busy(False)
        session.restore()
        self.refresh_sessions()
        self.draft_timer = QTimer(self)
        self.draft_timer.setSingleShot(True)
        self.draft_timer.timeout.connect(session.save)
        self.input.textChanged.connect(self.on_draft_changed)

    def set_status(self, text):
        # Idle needs no label; hiding it lets the status row collapse.
        # A Processing progress message can run to many lines; the tooltip keeps it whole.
        self.status.setText(" ".join(text.split()))
        self.status.setToolTip(text)
        self.status.setVisible(bool(text))

    def show_approval(self, visible):
        for widget in (self.run, self.run_always, self.approval_bar):
            widget.setEnabled(visible)
            widget.setVisible(visible)
        # Auto already asks only for code it considers risky; offering it again would be a no-op.
        offer_auto = visible and self.session.options["approval_mode"] == "ask"
        self.run_auto.setEnabled(offer_auto)
        self.run_auto.setVisible(offer_auto)

    def icon_button(self, name, label, size=20):
        button = QToolButton()
        button.setObjectName("iconButton")
        button.setIcon(icon(name))
        button.setIconSize(QSize(size, size))
        button.setAutoRaise(True)
        button.setToolTip(label)
        button.setAccessibleName(label)
        return button

    def on_draft_changed(self):
        self.session.draft = self.input.toPlainText()
        self.draft_timer.start(500)

    def select_model(self, index):
        if self.session.running or index < 0:
            return
        self.session.set_model(self.model_selector.itemData(index))

    def select_effort(self, index):
        if self.session.running or index < 0:
            return
        self.session.set_effort(self.effort_selector.itemData(index))

    def select_fast_mode(self, enabled):
        self.session.set_fast_mode(enabled)

    def select_approval_mode(self, index):
        if self.session.running or index < 0:
            return
        self.apply_approval_mode(self.approval_selector.itemData(index))

    def apply_approval_mode(self, mode, fallback="ask"):
        """Switch modes after informed consent; a declined dialog selects fallback."""
        if mode != "ask":
            description = (tr("In Auto mode, the AI runs Python code it considers safe without asking. Its assessment may be wrong.")
                           if mode == "auto" else
                           tr("In Full auto mode, generated Python code runs without prior confirmation."))
            answer = QMessageBox.warning(
                self, tr("Consent to automatic execution"),
                description + tr("\n\nCode runs with QGIS's permissions and can change or delete files or send data externally. "
                "Changes cannot be automatically undone.\n\n"
                "Do you understand these risks and agree to enable this mode?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            declined = answer != QMessageBox.StandardButton.Yes
            if declined:
                mode = fallback
        else:
            declined = False
        self.approval_selector.blockSignals(True)
        self.approval_selector.setCurrentIndex(self.approval_selector.findData(mode))
        self.approval_selector.blockSignals(False)
        # A kept fallback such as Auto retains the consent it received earlier.
        self.session.set_approval_mode(mode, record_consent=not declined or mode == "ask")
        return mode

    def open_settings(self):
        dialog = SettingsDialog(self.session.options, self, self.session.delete_past_sessions)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.session.update_settings(dialog.options())

    def transcript_notice(self, text):
        self.transcript.show_notice(text)

    def on_message_added(self, index):
        message = self.session.messages[index]
        bubble = self.transcript.add_message(message["role"], message["text"])
        if message["code"]:
            bubble.update_content(message["text"], message["code"])
        if message["approval"]:
            bubble.set_approval(message["approval"])

    def on_message_changed(self, index):
        message = self.session.messages[index]
        bubble = self.transcript.messages[index]
        if bubble.role_key != message["role"]:
            bubble.role_key = message["role"]
            bubble.role.setText(message["role"])
        bubble.update_content(message["text"], message["code"], animate=True)

    def on_question_asked(self, index):
        self.show_question(self.transcript.messages[index], self.session.messages[index])

    def show_question(self, bubble, message):
        if message["question"]:
            bubble.set_question(message["question"], message["choices"],
                                message["path_request"], message["path_suggestion"])
        else:
            bubble.set_suggestion(message["suggestion"])
        bubble.choice_selected.connect(self.answer)

    def on_reset(self):
        self.reasoning_notice = None
        self.input.setPlainText(self.session.draft)
        self.set_attachments([])
        # The bar outlives the bubble that held it.
        self.approval_bar.setParent(self)
        self.approval_bar.hide()
        self.transcript.clear()
        for index, message in enumerate(self.session.messages):
            self.on_message_added(index)
            if message["question"] or message["suggestion"]:
                self.show_question(self.transcript.messages[index], message)
        # Only a question that is still the latest turn can be answered after restoring.
        open_index = self.session.open_question_index()
        for index, bubble in enumerate(self.transcript.messages):
            if (bubble.question or bubble.suggestion) and index != open_index:
                bubble.close_question()

    def on_turn_started(self):
        self.reasoning_notice = None
        # A queued message may have superseded an approval prompt or an open question.
        self.close_questions()
        self.show_approval(False)

    def show_queue(self):
        self.transcript.set_queue([user_text(entry) for entry in self.session.queued])

    def on_queue_returned(self, text, attachments):
        draft = self.input.toPlainText().strip()
        self.input.setPlainText("\n\n".join(part for part in (text, draft) if part))
        self.add_attachments(attachments)

    def notify(self, message):
        """Show a desktop notification with the session title when QGIS is in the background."""
        if (not self.session.options["notifications"] or QApplication.activeWindow() is not None or
                not QSystemTrayIcon.isSystemTrayAvailable()):
            return
        if self.tray is None:
            self.tray = QSystemTrayIcon(self.parentWidget().windowIcon(), self)
            self.tray.setToolTip("Mapsuke")
            self.tray.messageClicked.connect(self.on_notification_clicked)
            self.tray.activated.connect(self.on_notification_clicked)
            QApplication.instance().applicationStateChanged.connect(self.on_application_state_changed)
        body = " ".join(message.split())
        self.tray.show()
        self.tray.showMessage(self.session.listed_title, body[:120] + ("…" if len(body) > 120 else ""),
                              QSystemTrayIcon.MessageIcon.Information)

    def on_notification_clicked(self, *args):
        window = self.parentWidget()
        if window.isMinimized():
            window.showNormal()
        window.raise_()
        window.activateWindow()
        self.show()
        self.raise_()

    def on_application_state_changed(self, state):
        # The tray icon only exists to carry notifications; drop it once the user is back.
        if state == Qt.ApplicationState.ApplicationActive and self.tray is not None:
            self.tray.hide()

    def on_reasoning(self, reasoning):
        if self.reasoning_notice is None:
            self.reasoning_notice = self.transcript.show_notice("", step=True)
            self.reasoning_notice.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.reasoning_notice.setText(tr("Reasoning summary\n") + reasoning)

    def advance_wait_indicator(self):
        self.wait_frame = (self.wait_frame + 1) % len(self.wait_frames)
        self.wait_indicator.setText(self.wait_frames[self.wait_frame])
        jobs = self.session.jobs
        if jobs:
            if len(jobs) == 1:
                count, text = "", jobs[0].progress_text
            else:
                count, text = f"{sum(job.done for job in jobs)}/{len(jobs)}", ""
            mean = sum(100 if job.done else job.progress() for job in jobs) / len(jobs)
            progress = f"{mean:.0f}%" if mean else ""
            detail = " · ".join(part for part in (count, progress, text) if part)
            self.set_status(tr("Running Processing in the background… ") + (detail or "0%"))

    def show_wait_indicator(self, waiting):
        if waiting:
            self.wait_frame = 0
            self.wait_indicator.setText(self.wait_frames[0])
            self.wait_indicator.show()
            self.wait_timer.start()
            if self.session.jobs:
                self.advance_wait_indicator()
        else:
            self.wait_timer.stop()
            self.wait_indicator.hide()

    def set_busy(self, busy):
        session = self.session
        if not busy:
            self.show_wait_indicator(False)
        # Input stays open while busy; messages sent then are queued by the session.
        self.input.setPlaceholderText(
            tr("Send a message to steer the current task or queue the next one…") if busy else
            tr("Describe what you want to do in QGIS…\nEnter to send · Shift+Enter for a new line · Drop or paste files to attach"))
        self.settings_button.setEnabled(not busy)
        self.model_selector.setEnabled(not busy)
        self.approval_selector.setEnabled(not busy)
        self.effort_selector.setEnabled(not busy and session.effort_available())
        self.fast_mode.setEnabled(not busy and session.fast_mode_available())
        self.reset.setEnabled(not busy)
        self.sessions.setEnabled(not busy)
        self.all_sessions_button.setEnabled(not busy)
        self.stop.setEnabled(busy)
        self.stop.setVisible(busy)
        # Idle leaves the stop button's room on the far side, so Send stays at the edge.
        self.send_row.setDirection(QBoxLayout.Direction.LeftToRight if busy else QBoxLayout.Direction.RightToLeft)
        self.show_approval(busy and session.pending_code is not None)
        if not busy:
            self.set_status("")
            self.input.setFocus()

    def submit(self):
        queued = self.session.queued
        if not self.input.toPlainText().strip() and not self.attachments:
            # Enter on the empty input sends the message just queued now, while it still waits.
            index = next((i for i, entry in enumerate(queued) if entry is self.last_queued), None)
            if index is not None:
                self.session.send_now(index)
            return
        count = len(queued)
        self.session.submit(self.input.toPlainText(), self.attachments)
        if len(queued) > count:
            self.last_queued = queued[-1]

    def on_submitted(self, message):
        self.close_questions(message)
        self.input.clear()
        self.set_attachments([])

    def dragEnterEvent(self, event):
        if attachable(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        event.acceptProposedAction()
        self.add_attachments(attachment_paths(event.mimeData()))

    def add_attachments(self, paths):
        self.set_attachments(self.attachments + [path for path in paths if path not in self.attachments])

    def set_attachments(self, paths):
        """Show dropped files as chips; clicking a chip removes it before sending."""
        self.attachments = list(paths)
        strip = QWidget()
        row = QHBoxLayout(strip)
        row.setContentsMargins(0, 0, 0, 0)
        for path in self.attachments:
            chip = QToolButton()
            chip.setText(chip.fontMetrics().elidedText(Path(path).name or path, Qt.TextElideMode.ElideMiddle, 160))
            chip.setIcon(icon("close"))
            chip.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            chip.setToolTip(path + "\n" + tr("Click to remove"))
            chip.setAccessibleName(tr("Remove attachment: ") + path)
            chip.clicked.connect(lambda checked=False, path=path:
                                 self.set_attachments([item for item in self.attachments if item != path]))
            row.addWidget(chip)
        row.addStretch()
        self.attachment_bar.setWidget(strip)
        self.attachment_bar.setFixedHeight(strip.sizeHint().height() + 4)
        self.attachment_bar.setVisible(bool(self.attachments))

    def on_approval_requested(self, index):
        bubble = self.transcript.messages[index]
        bubble.toggle.setChecked(True)
        bubble.set_approval(self.session.messages[index]["approval"])
        bubble.layout().addWidget(self.approval_bar)
        self.show_approval(True)

    def execute(self):
        if self.session.pending_code is None or not self.session.running:
            return
        self.show_approval(False)
        self.session.execute()

    def run_and_switch(self, mode):
        if self.session.pending_code is None or not self.session.running:
            return
        if self.apply_approval_mode(mode, fallback=self.session.options["approval_mode"]) == mode:
            self.session.log("QGIS", tr("Switched to Auto. Python code the AI considers safe will run without confirmation.")
                             if mode == "auto" else
                             tr("Switched to Full auto. Future Python code will run without confirmation."))
            self.execute()

    def answer(self, text):
        if self.session.running:
            return
        # A pending draft would be lost otherwise; a choice replaces it only when empty.
        draft, attachments = self.input.toPlainText(), self.attachments
        self.input.setPlainText(text)
        self.attachments = []
        self.submit()
        if draft.strip():
            self.input.setPlainText(draft)
        self.set_attachments(attachments)

    def close_questions(self, answer=None):
        for bubble in self.transcript.messages:
            if bubble.question or bubble.suggestion:
                bubble.close_question(answer)

    def on_login_required(self, detail):
        provider = self.session.options["provider"]
        card = self.transcript.show_login(self.session.agent_label, provider == "claude", detail)
        card.provider = provider
        card.login_clicked.connect(lambda: self.start_login(card))
        card.code_submitted.connect(self.login.submit_code)
        card.cancel_clicked.connect(self.login.cancel)
        if self.login.process is not None:
            card.set_waiting()
        self.set_status(self.session.agent_label + tr(" sign-in required"))

    def start_login(self, card):
        if self.login.process is not None:
            return
        card.set_waiting()
        self.set_status(tr("Sign in in your browser…"))
        executable_key = "codex_executable" if card.provider == "codex" else "executable"
        self.login.start(card.provider, self.session.options[executable_key])

    def on_login_url(self, url):
        if self.transcript.login_card is not None:
            self.transcript.login_card.set_url(url)

    def on_login_finished(self, ok, detail):
        card = self.transcript.login_card
        if not ok:
            if card is not None:
                card.set_idle(tr("Sign-in failed: ") + detail)
            if not self.session.running:
                self.set_status(tr("Sign-in failed"))
            return
        if card is None:
            # The prompt belonged to a session that is no longer shown.
            if not self.session.running:
                self.set_status(tr("Signed in"))
            return
        self.transcript.login_card = None
        card.set_done(card.agent + tr(" signed in. Resending your message."))
        if card.provider == self.session.options["provider"]:
            self.session.resume()

    def on_saved(self):
        index = self.sessions.findData(self.session.session_id)
        if index >= 0:
            self.sessions.setItemText(index, self.session.listed_title)

    def refresh_sessions(self):
        session = self.session
        self.sessions.blockSignals(True)
        self.sessions.clear()
        for session_id, title, updated in session.store.list():
            self.sessions.addItem(title, session_id)
        self.sessions.setCurrentIndex(self.sessions.findData(session.session_id))
        self.sessions.blockSignals(False)
        if session.options["model"] in session.options["disabled_models"] and not session.running:
            # A hidden model must not stay usable; set_model() refreshes again.
            session.set_model("")
            return
        self.model_selector.blockSignals(True)
        self.model_selector.clear()
        provider = session.options["provider"]
        executable = session.options["codex_executable" if provider == "codex" else "executable"]
        endpoint = session.options[provider + "_endpoint"]
        for label, model in picker_models(provider, executable, endpoint,
                                          session.options.get(provider + "_custom_model", ""), self.on_models_inspected):
            if model not in session.options["disabled_models"]:
                self.model_selector.addItem(label, model)
        index = self.model_selector.findData(session.options["model"])
        if index < 0:
            # Keep the saved choice visible, but prevent an incompatible request.
            issue = unavailable_reason(provider, executable, session.options["model"])
            label = tr("Unavailable: ") if issue else tr("Previous setting: ")
            self.model_selector.addItem(label + session.options["model"], session.options["model"])
            if issue:
                self.model_selector.setItemData(self.model_selector.count() - 1, issue, Qt.ItemDataRole.ToolTipRole)
            index = self.model_selector.count() - 1
        self.model_selector.setCurrentIndex(index)
        self.model_selector.blockSignals(False)
        self.effort_selector.blockSignals(True)
        self.effort_selector.setCurrentIndex(max(0, self.effort_selector.findData(session.options["effort"])))
        self.effort_selector.setEnabled(not session.running and session.effort_available())
        self.effort_selector.blockSignals(False)
        self.fast_mode.blockSignals(True)
        self.fast_mode.setChecked(session.options["fast_mode"] and session.fast_mode_available())
        self.fast_mode.setEnabled(not session.running and session.fast_mode_available())
        self.fast_mode.setToolTip(
            tr("Use fast mode for the next response. Additional charges or credits may apply.")
            if session.fast_mode_available() else tr("Fast mode is unavailable for the selected model."))
        self.fast_mode.blockSignals(False)
        self.update_context_meter()

    def update_context_meter(self):
        summary, value = context_meter(self.session.context_usage, self.session.options["model"],
                                       self.session.known_models())
        self.context_ring.set_value(value)
        self.context_ring.setToolTip(summary)

    def on_models_inspected(self):
        # Runs on the inspecting thread; the queued signal redraws the picker.
        try:
            self.models_inspected.emit()
        except RuntimeError:
            pass  # The dock closed first.

    def prepare_bundled_skills(self):
        from ..core.protocol import sync_bundled_skills
        provider = self.session.options["provider"]
        executable = self.session.options["codex_executable" if provider == "codex" else "executable"]
        try:
            missing = sync_bundled_skills(provider, executable)
            if not missing:
                return
            answer = QMessageBox.question(
                self, tr("Save Mapsuke skills"),
                tr("Save the missing Mapsuke skills for {0}?\n\n{1}\n\nSave to: {2}\nExisting Mapsuke skills are updated automatically at each session start.").format(
                    self.session.agent_label, "\n".join(path.name for path in missing), str(missing[0].parent)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer == QMessageBox.StandardButton.Yes:
                sync_bundled_skills(provider, executable, create_missing=True)
        except OSError as exc:
            QMessageBox.warning(self, tr("Save Mapsuke skills"),
                                tr("Could not save the Mapsuke skills: ") + str(exc))

    def open_session_picker(self):
        session = self.session
        if session.running:
            return
        self.draft_timer.stop()
        if not session.save():
            return
        picker = SessionPicker(session.store, self)
        accepted = picker.exec() == QDialog.DialogCode.Accepted
        if not session.store.exists(session.session_id):
            target = picker.selected_id if accepted else session.store.latest_id()
            if target:
                session.load(target)
            else:
                session.start()
        elif accepted and picker.selected_id != session.session_id:
            session.load(picker.selected_id)
        else:
            self.refresh_sessions()

    def switch_session(self, index):
        target = self.sessions.itemData(index)
        if self.session.running or not target or target == self.session.session_id:
            return
        self.session.switch_to(target)
        self.refresh_sessions()

    def shutdown(self):
        self.draft_timer.stop()
        if self.tray is not None:
            QApplication.instance().applicationStateChanged.disconnect(self.on_application_state_changed)
            self.tray.hide()
        self.login.cancel()
        self.session.shutdown()
