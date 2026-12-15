"""Chat presentation and local preferences; no agent or QGIS execution knowledge."""
from ..i18n import tr
from qgis.PyQt.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QTimer, QUrl, pyqtSignal
from configparser import ConfigParser
from math import ceil
import os
from pathlib import Path
import shutil
import tempfile
import threading

from qgis.core import QgsProcessingUtils
from qgis.gui import QgsAuthConfigSelect, QgsCodeEditorPython
from qgis.PyQt.Qsci import QsciScintilla
from qgis.PyQt.QtGui import QColor, QDesktopServices, QIcon, QPainter, QPalette, QPen, QTextOption
from qgis.PyQt.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                                QAbstractItemView, QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel,
                                QLineEdit, QListWidget, QMessageBox,
                                QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSplitter, QSplitterHandle,
                                QTabWidget, QTextBrowser, QToolButton, QVBoxLayout, QWidget)


# Save formats offered by the path picker, grouped so a suggested extension keeps its data type.
VECTOR_FORMATS = (("GeoPackage", ".gpkg"), ("Shapefile", ".shp"), ("GeoJSON", ".geojson"),
                  ("FlatGeobuf", ".fgb"), ("GeoParquet", ".parquet"), ("CSV", ".csv"))
RASTER_FORMATS = (("GeoTIFF", ".tif"),)


def layer_formats(suffix):
    return next((group for group in (VECTOR_FORMATS, RASTER_FORMATS)
                 if suffix.lower() in (ext for _, ext in group)), ())


def local_paths(mime):
    return [url.toLocalFile() for url in mime.urls() if url.isLocalFile()] if mime.hasUrls() else []


def attachable(mime):
    """Files, or an image without text such as a screenshot; spreadsheet cells carry both and stay text."""
    return bool(local_paths(mime)) or (mime.hasImage() and not mime.hasText())


def attachment_paths(mime):
    """Local files, or else the image saved to a temporary PNG."""
    paths = local_paths(mime)
    if paths:
        return paths
    handle, path = tempfile.mkstemp(prefix="pasted-image-", suffix=".png", dir=QgsProcessingUtils.tempFolder())
    os.close(handle)
    return [path] if mime.imageData().save(path, "PNG") else []


class ChatInput(QPlainTextEdit):
    submitted = pyqtSignal()
    files_attached = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.composing = False

    # Dropped or pasted files and screenshots become attachments instead of text.
    def canInsertFromMimeData(self, source):
        return attachable(source) or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        if attachable(source):
            self.files_attached.emit(attachment_paths(source))
        else:
            super().insertFromMimeData(source)

    def inputMethodEvent(self, event):
        self.composing = bool(event.preeditString())
        super().inputMethodEvent(event)

    # Before Qt 6.12 these rectangles leave out the frame and padding around the viewport,
    # so the IME candidate window covers the text. Correct them only when Qt did.
    def inputMethodQuery(self, query):
        value = super().inputMethodQuery(query)
        if (query in (Qt.InputMethodQuery.ImCursorRectangle, Qt.InputMethodQuery.ImAnchorRectangle) and
                super().inputMethodQuery(Qt.InputMethodQuery.ImCursorRectangle).toRect() == self.cursorRect()):
            value = value.translated(QPointF(self.viewport().pos()))
        return value

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            # Let the platform IME consume Enter while converting Japanese text.
            if self.composing:
                super().keyPressEvent(event)
                return
            if not event.isAutoRepeat():
                self.submitted.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class ContextRing(QWidget):
    """Show a context percentage without implying zero when usage is unknown."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.value = None
        self.setFixedSize(24, 24)
        self.setAccessibleName(tr("Context usage"))

    def set_value(self, value):
        self.value = value
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        circle = QRectF(3.5, 3.5, 17, 17)
        painter.setPen(QPen(self.palette().midlight().color(), 3))
        painter.drawEllipse(circle)
        if self.value is not None and self.value > 0:
            progress = QPen(self.palette().highlight().color(), 3)
            progress.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(progress)
            painter.drawArc(circle, 90 * 16, -round(360 * 16 * self.value / 1000))


class ElidedLabel(QLabel):
    """A plain-text line that gives way to its container and ends in an ellipsis; QLabel does neither."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)

    def sizeHint(self):
        # One line of the label's own font whatever the text; QLabel's height follows the text.
        return QSize(super().sizeHint().width(), self.fontMetrics().height())

    def minimumSizeHint(self):
        return QSize(0, self.fontMetrics().height())

    def paintEvent(self, event):
        painter = QPainter(self)
        area = self.contentsRect()
        option = QTextOption(self.alignment())
        option.setWrapMode(QTextOption.WrapMode.NoWrap)
        painter.drawText(QRectF(area), self.fontMetrics().elidedText(
            self.text(), Qt.TextElideMode.ElideRight, area.width()), option)


class GripHandle(QSplitterHandle):
    """Splitter handle with a visible grip bar, since the platform default is a near-invisible line."""

    def __init__(self, orientation, parent):
        super().__init__(orientation, parent)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.palette().highlight() if self.underMouse() else self.palette().mid())
        painter.drawRoundedRect(QRectF(self.width() / 2 - 20, self.height() / 2 - 2, 40, 4), 2, 2)


class GripSplitter(QSplitter):
    def createHandle(self):
        return GripHandle(self.orientation(), self)


class MessageText(QTextBrowser):
    """Fit the transcript width and grow vertically with the rendered document."""

    def __init__(self, markdown):
        super().__init__()
        self.markdown = markdown
        self.source = ""
        self.shown = ""
        # Pipe chunks arrive in bursts; reveal streamed text at a steady pace instead.
        self.reveal = QTimer(self)
        self.reveal.setInterval(33)
        self.reveal.timeout.connect(self._reveal_step)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet("background: transparent;")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.setOpenExternalLinks(True)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)
        self.horizontalScrollBar().rangeChanged.connect(self._fit_height)

    def text(self):
        # Session persistence and streaming updates use the original Markdown.
        return self.source

    def setText(self, text, animate=False):
        self.source = text
        if animate and text.startswith(self.shown) and len(text) > len(self.shown):
            if not self.reveal.isActive():
                self.reveal.start()
            return
        self.reveal.stop()
        self._render(text)

    def _reveal_step(self):
        backlog = len(self.source) - len(self.shown)
        # Speed up with the backlog so the display never lags far behind the stream.
        self._render(self.source[:len(self.shown) + max(1, ceil(backlog / 10))])
        if len(self.shown) >= len(self.source):
            self.reveal.stop()

    def _render(self, text):
        self.shown = text
        if self.markdown:
            self.setMarkdown(text)
        else:
            self.setPlainText(text)
        self._fit_height()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_height()

    def _fit_height(self, *args):
        height = ceil(self.document().size().height()) + 2 * self.frameWidth()
        # Wide tables can scroll locally without widening the whole transcript.
        if self.horizontalScrollBar().maximum() > 0:
            height += self.horizontalScrollBar().sizeHint().height()
        self.setFixedHeight(max(1, height))


class MessageBubble(QFrame):
    choice_selected = pyqtSignal(str)

    def __init__(self, role, text):
        super().__init__()
        self.setObjectName("userBubble" if role == tr("You") else "agentBubble")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 12)
        self.role_key = role
        self.role = QLabel(role)
        self.role.setObjectName("messageRole")
        layout.addWidget(self.role)
        # Interrupted replies retain the agent name before the status suffix.
        self.is_agent = role.split(" · ", 1)[0] in ("Mapsuke", "Claude", "Codex")
        self.message = MessageText(self.is_agent)
        layout.addWidget(self.message)
        self.toggle = QToolButton()
        self.toggle.setText(tr("Python code"))
        self.toggle.setCheckable(True)
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle.setArrowType(Qt.ArrowType.RightArrow)
        layout.addWidget(self.toggle)
        # Scintilla editors are heavy; restored sessions create them only for replies with code.
        self.code = None
        self.code_source = ""
        self.question = ""
        self.choices = []
        self.choice_buttons = []
        self.path_request = ""
        self.path_suggestion = ""
        self.suggestion = ""
        self.toggle.toggled.connect(self.expand_code)
        self.toggle.hide()
        self.update_content(text)

    def _code_editor(self):
        if self.code is None:
            # Follows the QGIS Python editor color scheme, including dark themes.
            self.code = QgsCodeEditorPython()
            self.code.setReadOnly(True)
            # A viewer, not an editor: drop editing aids that read as noise in a chat bubble.
            self.code.setWhitespaceVisibility(QsciScintilla.WhitespaceVisibility.WsInvisible)
            self.code.setEdgeMode(QsciScintilla.EdgeMode.EdgeNone)
            self.code.setBraceMatching(QsciScintilla.BraceMatch.NoBraceMatch)
            self.code.setFolding(QsciScintilla.FoldStyle.NoFoldStyle)
            self.code.setCaretLineVisible(False)
            self.code.setMinimumHeight(100)
            self.code.setMaximumHeight(220)
            self.code.hide()
            self.layout().addWidget(self.code)
        return self.code

    def code_text(self):
        return self.code_source

    def set_question(self, question, choices, path_request="", path_suggestion=""):
        self.question, self.choices = question, list(choices)
        self.path_request, self.path_suggestion = path_request, path_suggestion
        prompt = QLabel(question)
        prompt.setObjectName("agentQuestion")
        prompt.setWordWrap(True)
        prompt.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.layout().addWidget(prompt)
        for choice in self.choices:
            button = QPushButton(choice)
            button.setObjectName("agentChoice")
            button.clicked.connect(lambda checked=False, text=choice: self.choice_selected.emit(text))
            self.layout().addWidget(button)
            self.choice_buttons.append(button)
        if path_request == "file" and layer_formats(Path(path_suggestion).suffix):
            temporary = tr("Temporary layer (not saved)")
            button = QPushButton(temporary)
            button.setObjectName("agentChoice")
            button.clicked.connect(lambda checked=False: self.choice_selected.emit(temporary))
            self.layout().addWidget(button)
            self.choice_buttons.append(button)
        if path_request:
            button = QPushButton(tr("Choose folder…") if path_request == "directory" else tr("Choose location…"))
            button.setObjectName("agentChoice")
            button.clicked.connect(self.choose_path)
            self.layout().addWidget(button)
            self.choice_buttons.append(button)
        hint = QLabel(tr("You can also answer freely in the input field.") if self.choices or path_request else tr("Answer in the input field."))
        hint.setObjectName("questionHint")
        self.layout().addWidget(hint)
        self.hint = hint

    def set_approval(self, reason):
        heading = QLabel(tr("Confirm execution"))
        heading.setObjectName("agentQuestion")
        self.layout().addWidget(heading)
        text = QLabel(reason)
        text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.layout().addWidget(text)

    def set_suggestion(self, suggestion):
        # An optional next step: one button, without the question prompt or answer hint.
        self.suggestion = suggestion
        button = QPushButton(suggestion)
        button.setObjectName("agentChoice")
        button.clicked.connect(lambda checked=False: self.choice_selected.emit(suggestion))
        self.layout().addWidget(button)
        self.choice_buttons.append(button)

    def choose_path(self):
        # The native save dialog confirms overwriting, so the chosen path is a deliberate answer.
        if self.path_request == "directory":
            path = QFileDialog.getExistingDirectory(self, self.question, self.path_suggestion)
        else:
            suffix = Path(self.path_suggestion).suffix
            formats = sorted(layer_formats(suffix), key=lambda f: f[1] != suffix.lower())
            filters = ([f"{name} (*{ext})" for name, ext in formats]
                       or ([f"{suffix[1:].upper()} (*{suffix})"] if suffix else [])) + [tr("All files (*)")]
            path, selected = QFileDialog.getSaveFileName(self, self.question, self.path_suggestion, ";;".join(filters))
            ext = selected.rpartition("*")[2].rstrip(")")
            if path and ext and not Path(path).suffix:
                # Non-native dialogs do not append the chosen format's extension.
                path += ext
        if path:
            self.choice_selected.emit(str(Path(path)))

    def close_question(self, answer=None):
        for button in self.choice_buttons:
            button.setEnabled(False)
            if button.text() == answer:
                button.setText("✓ " + answer)
        if self.question:
            self.hint.hide()

    def expand_code(self, expanded):
        if self.code is not None:
            self.code.setVisible(expanded and bool(self.code_source))
        self.toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)

    def update_content(self, message, code="", animate=False):
        self.message.setText(message, animate)
        self.message.setVisible(bool(message))
        self.toggle.setVisible(bool(code))
        if code != self.code_source:
            self.code_source = code
            self._code_editor().setText(code)
        if self.code is not None:
            self.code.setVisible(bool(code) and self.toggle.isChecked())


class LoginCard(QFrame):
    """Prompt to sign in; the dock owns the login process and drives the states."""
    login_clicked = pyqtSignal()
    code_submitted = pyqtSignal(str)
    cancel_clicked = pyqtSignal()

    def __init__(self, label, accepts_code, detail=""):
        super().__init__()
        self.setObjectName("agentBubble")
        self.agent = label
        self.accepts_code = accepts_code
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 12)
        role = QLabel(label + tr(" · Sign-in required"))
        role.setObjectName("messageRole")
        layout.addWidget(role)
        self.text = QLabel()
        self.text.setWordWrap(True)
        self.text.setToolTip(detail)
        layout.addWidget(self.text)
        self.link = QLabel()
        self.link.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.link.linkActivated.connect(self._open_link)
        layout.addWidget(self.link)
        code_row = QHBoxLayout()
        self.code = QLineEdit()
        self.code.setPlaceholderText(tr("Paste the code shown in your browser"))
        self.send_code = QPushButton(tr("Submit code"))
        code_row.addWidget(self.code, 1)
        code_row.addWidget(self.send_code)
        self.code_row = QWidget()
        self.code_row.setLayout(code_row)
        code_row.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.code_row)
        buttons = QHBoxLayout()
        self.login = QPushButton(label + tr(" sign in"))
        self.cancel = QPushButton(tr("Cancel"))
        buttons.addWidget(self.login)
        buttons.addWidget(self.cancel)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.login.clicked.connect(self.login_clicked)
        self.cancel.clicked.connect(self.cancel_clicked)
        self.send_code.clicked.connect(self._submit_code)
        self.code.returnPressed.connect(self._submit_code)
        self.set_idle(label + tr(" account. When sign-in is complete, the interrupted message will be resent automatically."))

    def _open_link(self, url):
        QDesktopServices.openUrl(QUrl(url))
        # Only this fallback page shows a code; the CLI-opened page returns via localhost.
        if self.accepts_code:
            self.text.setText(tr("Sign in on the opened page and paste the displayed code."))
            self.code_row.show()
            self.code.setFocus()

    def _submit_code(self):
        code = self.code.text().strip()
        if code:
            self.code.clear()
            self.code_submitted.emit(code)
            self.text.setText(tr("Checking code…"))

    def set_idle(self, message):
        self.text.setText(message)
        self.link.hide()
        self.code_row.hide()
        self.login.show()
        self.login.setEnabled(True)
        self.cancel.hide()

    def set_waiting(self):
        self.text.setText(tr("Sign in in your browser. Return here when finished."))
        self.login.hide()
        self.cancel.show()

    def set_url(self, url):
        self.link.setText(tr('If the browser does not open, <a href="{0}">open this link</a>').format(
            url.replace("&", "&amp;").replace('"', "&quot;")))
        self.link.show()

    def set_done(self, message):
        self.text.setText(message)
        self.link.hide()
        self.code_row.hide()
        self.login.hide()
        self.cancel.hide()


def repolish(widget):
    # Descendant selectors in the dock style sheet change when a row is reparented.
    for item in [widget] + widget.findChildren(QWidget):
        item.style().unpolish(item)
        item.style().polish(item)


class StepsGroup(QWidget):
    """Collapsed, muted rows between a turn's first reply and its latest one."""

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.toggle = QToolButton()
        self.toggle.setObjectName("stepsToggle")
        self.toggle.setCheckable(True)
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.toggle.toggled.connect(self.expand)
        layout.addWidget(self.toggle)
        self.body = QWidget()
        self.body.setObjectName("stepsBody")
        self.steps = QVBoxLayout(self.body)
        self.steps.setContentsMargins(12, 0, 0, 0)
        self.steps.setSpacing(6)
        self.body.hide()
        layout.addWidget(self.body)
        self.muted = None
        self._apply_muted_color()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange:
            self._apply_muted_color()

    def _apply_muted_color(self):
        # Palette roles like mid are near the background in dark themes; blend text toward it instead.
        text, base = self.palette().color(QPalette.ColorRole.Text), self.palette().color(QPalette.ColorRole.Base)
        muted = QColor(*(round(a * 0.6 + b * 0.4) for a, b in
                         zip(text.getRgb()[:3], base.getRgb()[:3]))).name()
        if muted != self.muted:
            self.muted = muted
            self.setStyleSheet(f"QToolButton#stepsToggle, QLabel#messageRole {{ color: {muted}; }}")

    def add(self, row):
        self.steps.addWidget(row)
        repolish(row)
        self.toggle.setText(tr("Intermediate steps ({0})").format(self.steps.count()))

    def expand(self, expanded):
        self.body.setVisible(expanded)
        self.toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)


class ChatTranscript(QScrollArea):
    send_now_requested = pyqtSignal(int)
    cancel_requested = pyqtSignal(int)

    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content = QWidget()
        self.rows = QVBoxLayout(self.content)
        self.rows.setContentsMargins(8, 12, 8, 12)
        self.rows.setSpacing(12)
        # Messages sent while busy stay below the conversation until they are sent.
        self.queue = QWidget()
        self.queued_rows = QVBoxLayout(self.queue)
        self.queued_rows.setContentsMargins(0, 0, 0, 0)
        self.queued_rows.setSpacing(12)
        self.rows.addWidget(self.queue)
        self.rows.addStretch()
        self.setWidget(self.content)
        self.messages = []
        self.login_card = None
        self.follow_tail = True
        self.reset_turn()
        self.verticalScrollBar().valueChanged.connect(self._scroll_changed)
        self.verticalScrollBar().rangeChanged.connect(self._range_changed)

    def _scroll_changed(self, value):
        self.follow_tail = value >= self.verticalScrollBar().maximum() - 24

    def _range_changed(self, minimum, maximum):
        if self.follow_tail:
            self.verticalScrollBar().setValue(maximum)

    def reset_turn(self, open_turn=False):
        # tail holds the rows after the first reply that are still shown; None outside a turn.
        self.first_reply = None
        self.steps = None
        self.tail = [] if open_turn else None

    def add_message(self, role, text):
        bubble = MessageBubble(role, text)
        row = self._add_row(bubble, role)
        self.messages.append(bubble)
        if role == tr("You"):
            self.reset_turn(open_turn=True)
        elif self.tail is not None:
            if self.first_reply is None:
                if bubble.is_agent:
                    self.first_reply = row
            else:
                if bubble.is_agent:
                    self._collapse_tail()
                self.tail.append(row)
        return bubble

    def _collapse_tail(self):
        """Fold earlier steps away; reasoning shown for the incoming reply stays with it."""
        end = max((index + 1 for index, row in enumerate(self.tail)
                   if row.objectName() != "systemNotice"), default=0)
        if not end:
            return
        if self.steps is None:
            self.steps = StepsGroup()
            self.rows.insertWidget(self.rows.indexOf(self.first_reply) + 1, self.steps)
        for row in self.tail[:end]:
            self.rows.removeWidget(row)
            self.steps.add(row)
        del self.tail[:end]

    def show_notice(self, text, step=False):
        """Display transient session information outside saved chat bubbles.

        A step notice belongs to the running turn and is folded away with its steps.
        """
        notice = QLabel(text)
        notice.setObjectName("systemNotice")
        notice.setTextFormat(Qt.TextFormat.PlainText)
        notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        notice.setWordWrap(True)
        notice.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        notice.setStyleSheet("color: palette(text); font-size: 11px;")
        self.rows.insertWidget(self.rows.indexOf(self.queue), notice)
        if step and self.first_reply is not None:
            self.tail.append(notice)
        return notice

    def show_login(self, label, accepts_code, detail=""):
        # A single prompt at the tail; earlier ones would offer a stale flow.
        if self.login_card is not None:
            self.login_card.parentWidget().hide()
            self.login_card.parentWidget().deleteLater()
        self.login_card = LoginCard(label, accepts_code, detail)
        self._add_row(self.login_card, label)
        return self.login_card

    def set_queue(self, texts):
        while self.queued_rows.count():
            widget = self.queued_rows.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        for index, text in enumerate(texts):
            bubble = MessageBubble(tr("You"), text)
            bubble.role.setText(tr("You") + " · " + tr("Queued"))
            # Fade the bubble's colors rather than the whole widget, so its buttons stay solid.
            background, text = (bubble.palette().color(role).getRgb()[:3] for role in
                                (QPalette.ColorRole.Highlight, QPalette.ColorRole.HighlightedText))
            bubble.setStyleSheet("QFrame#userBubble {{ background: rgba({}, {}, {}, 140); }}"
                                 "QLabel, QTextBrowser {{ color: rgba({}, {}, {}, 230); }}".format(*background, *text))
            cancel = QPushButton(tr("Cancel"))
            cancel.setToolTip(tr("Remove this message from the queue"))
            cancel.clicked.connect(lambda checked=False, index=index: self.cancel_requested.emit(index))
            send_now = QPushButton(tr("Send now"))
            send_now.setToolTip(tr("Stop the current step and send this message"))
            send_now.clicked.connect(lambda checked=False, index=index: self.send_now_requested.emit(index))
            buttons = QHBoxLayout()
            buttons.addStretch()
            buttons.addWidget(cancel)
            buttons.addWidget(send_now)
            bubble.layout().addLayout(buttons)
            self.queued_rows.addWidget(self._row(bubble, tr("You")))

    def _add_row(self, bubble, role):
        row = self._row(bubble, role)
        self.rows.insertWidget(self.rows.indexOf(self.queue), row)
        return row

    def _row(self, bubble, role):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        if role == tr("You"):
            layout.addSpacing(36)
        layout.addWidget(bubble)
        if role != tr("You"):
            layout.addSpacing(20)
        return row

    def clear(self):
        self.messages.clear()
        self.login_card = None
        while self.rows.count() > 2:
            widget = self.rows.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        self.reset_turn()
        self.follow_tail = True

    def toPlainText(self):
        return "\n".join(b.role.text() + "\n" + b.message.text() for b in self.messages)


class ModelIdList(QWidget):
    """The custom model IDs: a list, and a field with buttons to add and remove IDs."""

    def __init__(self, text):
        from ..core.model_compat import custom_models
        super().__init__()
        self.split = custom_models
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.list = QListWidget()
        self.list.setAccessibleName(tr("Custom model IDs"))
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setMaximumHeight(96)
        self.list.addItems(custom_models(text))
        layout.addWidget(self.list)
        row = QHBoxLayout()
        self.entry = QLineEdit()
        self.entry.setPlaceholderText(tr("Model ID to add to the model picker"))
        self.add_button = QPushButton(tr("Add"))
        self.remove_button = QPushButton(tr("Remove"))
        self.remove_button.setEnabled(False)
        row.addWidget(self.entry)
        row.addWidget(self.add_button)
        row.addWidget(self.remove_button)
        layout.addLayout(row)
        self.add_button.clicked.connect(self.add)
        self.remove_button.clicked.connect(self.remove)
        self.list.itemSelectionChanged.connect(
            lambda: self.remove_button.setEnabled(bool(self.list.selectedItems())))

    def listed(self):
        return [self.list.item(row).text() for row in range(self.list.count())]

    def add(self):
        present = self.listed()
        self.list.addItems([model for model in self.split(self.entry.text()) if model not in present])
        self.entry.clear()

    def remove(self):
        for item in self.list.selectedItems():
            self.list.takeItem(self.list.row(item))

    def ids(self):
        """The listed IDs, then any typed but not yet added, as OK may be pressed before Add."""
        return list(dict.fromkeys(self.listed() + self.split(self.entry.text())))


class SettingsDialog(QDialog):
    models_inspected = pyqtSignal(str, str, list)

    def __init__(self, options, parent=None, delete_past_sessions=None):
        super().__init__(parent)
        self.delete_past_sessions_callback = delete_past_sessions
        self.setWindowTitle(tr("Mapsuke settings"))
        self.provider = options.get("provider", "claude")
        self.resize(820, 520)
        layout = QVBoxLayout(self)
        self.provider_tabs = QTabWidget()
        layout.addWidget(self.provider_tabs)
        from ..core.agent import default_codex_executable
        from ..core.api_protocol import ANTHROPIC_BASE_URL, OPENAI_BASE_URL
        from .capability_tabs import CapabilityTabs, CodexCapabilityTabs
        self.executable = QLineEdit(options["executable"])
        self.codex_executable = QLineEdit(options.get("codex_executable", default_codex_executable()))
        self.provider_pages = {}
        self.model_checks = {}
        self.model_lists = {}
        self.model_grids = {}
        self.provider_models = {"claude": [], "codex": []}
        self.disabled_models = options.get("disabled_models", [])
        self.models_inspected.connect(self.show_inspected)
        self.auth_help = {}
        self.endpoints = {}
        # Per provider: field name -> the widget, and field name -> (widget, its label) for showing rows.
        self.fields = {}
        self.rows = {}
        # Stored key name ("claude", "codex_bedrock", …) -> (line edit, delete button).
        self.keys = {}
        self.web_search = {}
        for provider, label, editor, browse_slot in (
                ("codex", "Codex", self.codex_executable, self.browse_codex),
                ("claude", "Claude", self.executable, self.browse)):
            tabs = QTabWidget()
            self.provider_pages[provider] = tabs
            self.provider_tabs.addTab(tabs, label)
            general = QWidget()
            general_layout = QVBoxLayout(general)
            tabs.addTab(general, tr("General"))
            form = QFormLayout()
            fields, rows = {}, {}

            def add_row(name, title, field, fields=fields, rows=rows, form=form):
                form.addRow(title, field)
                fields[name] = field
                rows[name] = (field, form.labelForField(field))

            endpoint = QComboBox()
            endpoint.addItem(tr("CLI ({0})").format("Claude Code" if provider == "claude" else "Codex"), "cli")
            if provider == "claude":
                endpoint.addItem("Anthropic API", "api")
                endpoint.addItem("Amazon Bedrock", "bedrock")
            else:
                endpoint.addItem("OpenAI API", "api")
                endpoint.addItem("Amazon Bedrock Runtime", "amazon-bedrock-runtime")
                endpoint.addItem("Amazon Bedrock Mantle", "amazon-bedrock")
            endpoint.setCurrentIndex(max(0, endpoint.findData(options.get(provider + "_endpoint", "cli"))))
            form.addRow(tr("Connection"), endpoint)
            path_row = QWidget()
            path_layout = QHBoxLayout(path_row)
            path_layout.setContentsMargins(0, 0, 0, 0)
            browse = QPushButton(tr("Browse…"))
            browse.clicked.connect(browse_slot)
            path_layout.addWidget(editor)
            path_layout.addWidget(browse)
            add_row("executable", tr("Executable"), path_row)
            base_url = QLineEdit(options.get(provider + "_base_url", ""))
            base_url.setPlaceholderText(ANTHROPIC_BASE_URL if provider == "claude" else OPENAI_BASE_URL)
            base_url.setToolTip(tr("Leave empty for the official API, or enter the URL of a compatible server."))
            add_row("base_url", tr("Base URL"), base_url)
            api_auth = QComboBox()
            api_auth.addItem(tr("API key"), "api_key")
            api_auth.addItem(tr("QGIS authentication"), "authcfg")
            api_auth.setCurrentIndex(max(0, api_auth.findData(options.get(provider + "_api_auth", "api_key"))))
            add_row("api_auth", tr("Authentication"), api_auth)
            add_row("api_key", tr("API key"), self.key_row(provider, "sk-ant-…" if provider == "claude" else "sk-…"))
            # Offers "No authentication" itself; core.api applies the config to each request.
            authcfg = QgsAuthConfigSelect()
            authcfg.setConfigId(options.get(provider + "_authcfg", ""))
            add_row("authcfg", tr("QGIS authentication"), authcfg)
            aws_auth = QComboBox()
            aws_auth.addItem(tr("AWS credentials"), "aws")
            aws_auth.addItem(tr("Bedrock API key"), "bedrock_key")
            aws_auth.setCurrentIndex(max(0, aws_auth.findData(options.get(provider + "_aws_auth", "aws"))))
            add_row("aws_auth", tr("Authentication"), aws_auth)
            access_key_id = QLineEdit(options.get(provider + "_aws_access_key_id", ""))
            access_key_id.setPlaceholderText(tr("From environment variables or ~/.aws when empty"))
            add_row("aws_access_key_id", tr("Access key ID"), access_key_id)
            add_row("aws_secret", tr("Secret access key"), self.key_row(provider + "_aws_secret", ""))
            add_row("bedrock_key", tr("Bedrock API key"), self.key_row(provider + "_bedrock", ""))
            region = QLineEdit(options.get(provider + "_region", ""))
            region.setPlaceholderText(tr("From the AWS configuration"))
            add_row("region", tr("Region"), region)
            add_row("custom_model", tr("Custom model IDs"), ModelIdList(options.get(provider + "_custom_model", "")))
            self.endpoints[provider] = endpoint
            self.fields[provider] = fields
            self.rows[provider] = rows
            endpoint.currentIndexChanged.connect(lambda index, provider=provider: self.update_model_checks(provider))
            for changed in (endpoint.currentIndexChanged, api_auth.currentIndexChanged,
                            aws_auth.currentIndexChanged, base_url.textChanged):
                changed.connect(lambda *args, provider=provider: self.update_service_fields(provider))
            general_layout.addLayout(form)
            help_text = QLabel()
            help_text.setWordWrap(True)
            general_layout.addWidget(help_text)
            self.auth_help[provider] = help_text
            web_search = QCheckBox(tr("Allow WebSearch + WebFetch") if provider == "claude" else tr("Allow WebSearch"))
            web_search.setChecked(options.get(provider + "_web_search", False))
            web_search.setToolTip(
                tr("Allow web search and page fetching without a permission prompt. Off disables both WebSearch and WebFetch. Changes apply from the next message and are saved for future chats.")
                if provider == "claude" else
                tr("Allow web search without a permission prompt. Off disables web search. Changes apply from the next message and are saved for future chats."))
            self.web_search[provider] = web_search
            general_layout.addWidget(web_search)
            model_list = QWidget()
            model_list_layout = QVBoxLayout(model_list)
            model_list_layout.setContentsMargins(0, 0, 0, 0)
            models_title = QLabel(tr("Models in the picker"))
            models_title.setStyleSheet("font-weight: 600; padding-top: 8px;")
            model_list_layout.addWidget(models_title)
            models_help = QLabel(tr("Uncheck models you do not use. Grayed-out models cannot be selected with the configured CLI."))
            models_help.setWordWrap(True)
            model_list_layout.addWidget(models_help)
            self.model_grids[provider] = QGridLayout()
            model_list_layout.addLayout(self.model_grids[provider])
            general_layout.addWidget(model_list)
            self.model_lists[provider] = model_list
            editor.editingFinished.connect(lambda provider=provider: self.update_model_checks(provider))
            self.update_model_checks(provider)
            general_layout.addStretch()
        general_page = QWidget()
        general_layout = QVBoxLayout(general_page)
        self.notifications = QCheckBox(tr("Notify when the agent finishes or needs your input while QGIS is in the background"))
        self.notifications.setChecked(options.get("notifications", True))
        general_layout.addWidget(self.notifications)
        prompt_title = QLabel(tr("Custom prompt"))
        prompt_title.setStyleSheet("font-weight: 600; padding-top: 8px;")
        general_layout.addWidget(prompt_title)
        prompt_help = QLabel(tr("These instructions are added to the system prompt for every session and provider. "
                                "Changes take effect with the next message."))
        prompt_help.setWordWrap(True)
        general_layout.addWidget(prompt_help)
        self.custom_prompt = QPlainTextEdit(options.get("custom_prompt", ""))
        self.custom_prompt.setPlaceholderText(tr("Example: Reply in Japanese. Save outputs as GeoPackage in ~/gis/output."))
        # Splitter handle under the editor lets the user drag it taller; the empty pane takes the rest.
        prompt_splitter = GripSplitter(Qt.Orientation.Vertical)
        prompt_splitter.setHandleWidth(12)
        prompt_splitter.setChildrenCollapsible(False)
        prompt_splitter.addWidget(self.custom_prompt)
        prompt_splitter.addWidget(QWidget())
        prompt_splitter.setStretchFactor(1, 1)
        self.custom_prompt.setMinimumHeight(96)
        prompt_splitter.setSizes([96, 1000])
        general_layout.addWidget(prompt_splitter, 1)
        delete_row = QHBoxLayout()
        self.delete_past_sessions_button = QPushButton(tr("Delete all past sessions"))
        self.delete_past_sessions_button.setEnabled(delete_past_sessions is not None)
        self.delete_past_sessions_button.clicked.connect(self.confirm_delete_past_sessions)
        delete_row.addWidget(self.delete_past_sessions_button)
        delete_row.addStretch()
        general_layout.addLayout(delete_row)
        self.provider_tabs.insertTab(0, general_page, tr("General"))
        self.provider_tabs.setCurrentIndex(0)
        about_page = QWidget()
        about_layout = QVBoxLayout(about_page)
        metadata = ConfigParser(interpolation=None)
        metadata.read(Path(__file__).resolve().parents[1] / "metadata.txt", encoding="utf-8")
        name = metadata.get("general", "name", fallback="Mapsuke")
        version = metadata.get("general", "version", fallback="dev")
        about_layout.addStretch()
        about_content = QFrame()
        about_content.setFrameShape(QFrame.Shape.StyledPanel)
        about_content.setMinimumWidth(340)
        about_content.setMaximumWidth(440)
        about_content_layout = QVBoxLayout(about_content)
        about_content_layout.setContentsMargins(36, 28, 36, 28)
        about_content_layout.setSpacing(14)
        logo = QLabel()
        logo.setPixmap(QIcon(str(Path(__file__).resolve().parents[1] / "icon" / "icon.png")).pixmap(96, 96))
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_content_layout.addWidget(logo)
        title = QLabel(name)
        title_font = title.font()
        title_font.setPointSize(24)
        title_font.setBold(True)
        title.setFont(title_font)
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_content_layout.addWidget(title)
        version_label = QLabel(tr("Version: {0}").format(version))
        version_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        about_content_layout.addWidget(version_label)
        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setMaximumWidth(240)
        about_content_layout.addWidget(divider, alignment=Qt.AlignmentFlag.AlignHCenter)
        developer_row = QHBoxLayout()
        developer_row.addStretch()
        developer_row.addWidget(QLabel(tr("Developed by")))
        self.mierune_link = QLabel('<a href="https://www.mierune.co.jp/">MIERUNE Inc. ↗</a>')
        self.mierune_link.setOpenExternalLinks(True)
        self.mierune_link.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse |
                                                  Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
        developer_row.addWidget(self.mierune_link)
        developer_row.addStretch()
        about_content_layout.addLayout(developer_row)
        about_layout.addWidget(about_content, alignment=Qt.AlignmentFlag.AlignHCenter)
        about_layout.addStretch()
        self.provider_tabs.addTab(about_page, tr("About"))
        self.capabilities = CapabilityTabs(self.provider_pages["claude"], self.executable.text, self, options)
        self.codex_capabilities = CodexCapabilityTabs(self.provider_pages["codex"], options)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        for provider in self.endpoints:
            self.update_service_fields(provider)
        layout.addWidget(buttons)

    def key_row(self, name, placeholder):
        """A password field for a key stored encrypted in the QGIS authentication database."""
        from ..core.credentials import has_api_key
        key = QLineEdit()
        key.setEchoMode(QLineEdit.EchoMode.Password)
        key.setAccessibleName(tr("API key"))
        # The stored key is not decrypted here, so opening settings never prompts for the master password.
        key.setPlaceholderText(tr("Saved. Enter a new key to replace it.") if has_api_key(name) else placeholder)
        forget = QPushButton(tr("Delete saved key"))
        forget.setEnabled(has_api_key(name))
        forget.clicked.connect(lambda checked=False: self.forget_api_key(name, placeholder))
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(key)
        layout.addWidget(forget)
        self.keys[name] = (key, forget)
        return row

    def update_service_fields(self, provider):
        """Show the rows the chosen connection uses: the CLI's path, or the API's authentication."""
        fields = self.fields[provider]
        endpoint = self.endpoints[provider].currentData()
        api, aws = endpoint == "api", endpoint not in ("cli", "api")
        visible = {"executable": endpoint == "cli", "base_url": api, "api_auth": api,
                   "api_key": api and fields["api_auth"].currentData() == "api_key",
                   "authcfg": api and fields["api_auth"].currentData() == "authcfg",
                   "aws_auth": aws, "bedrock_key": aws and fields["aws_auth"].currentData() == "bedrock_key",
                   "aws_access_key_id": aws and fields["aws_auth"].currentData() == "aws",
                   "aws_secret": aws and fields["aws_auth"].currentData() == "aws",
                   "region": aws, "custom_model": endpoint != "cli"}
        for name, (field, label) in self.rows[provider].items():
            field.setVisible(visible[name])
            label.setVisible(visible[name])
        # Only the CLI and the provider's own API offer the listed models and web search.
        official = endpoint == "cli" or (api and not fields["base_url"].text().strip())
        self.model_lists[provider].setEnabled(official)
        self.web_search[provider].setEnabled(official)
        pages = self.provider_pages[provider]
        for index in range(1, pages.count()):  # Skills and connectors belong to the CLI.
            pages.setTabEnabled(index, endpoint == "cli")
        if endpoint == "cli":
            self.auth_help[provider].setText(tr(
                "Runs the CLI with its own sign-in. Skills and connectors are available only with the CLI."))
        elif api:
            self.auth_help[provider].setText(tr(
                "Mapsuke calls the API directly. Leave the base URL empty for the official API, or enter the URL "
                "of a compatible server. API keys are stored encrypted in the QGIS authentication database; "
                "a QGIS authentication configuration, or none, can be used instead."))
        else:
            self.auth_help[provider].setText(tr(
                "Mapsuke calls Amazon Bedrock directly with the access key entered here, the AWS credentials "
                "found for QGIS (environment variables, ~/.aws or boto3) when it is empty, or a Bedrock API key. "
                "Secrets are stored encrypted in the QGIS authentication database. "
                "Add Bedrock model IDs to the custom model IDs."))

    def provider_executable(self, provider):
        return (self.codex_executable if provider == "codex" else self.executable).text().strip()

    def update_model_checks(self, provider):
        """List what the default service's picker offers, graying out what the CLI rejects.

        Claude's models are known up front; Codex's come from the CLI, so its list
        fills in once inspected. Other services disable the whole list.
        """
        from ..core.model_compat import api_table
        from ..core.models import CLAUDE_CHOICES
        executable = self.provider_executable(provider)
        if self.endpoints[provider].currentData() == "api":
            # The API's own table; the chat picker narrows it to what the API lists.
            self.show_models(provider, executable, [(row.label, row.id, None) for row in api_table(provider)])
            return
        if shutil.which(os.path.expanduser(executable)) is None:
            missing = tr("Executable not found: ") + executable
            self.show_models(provider, executable,
                             [(label, model, missing) for label, model in CLAUDE_CHOICES if provider == "claude"])
            return
        if provider == "claude" and not self.provider_models[provider]:
            self.show_models(provider, executable, [(label, model, None) for label, model in CLAUDE_CHOICES])
        # Inspecting the CLI runs it, so keep that off the GUI thread.
        threading.Thread(target=self.inspect_models, args=(provider, executable), daemon=True).start()

    def inspect_models(self, provider, executable):
        from ..core.model_compat import offered_models
        entries = offered_models(provider, executable)
        try:
            self.models_inspected.emit(provider, executable, entries)
        except RuntimeError:
            pass  # The dialog closed first.

    def show_inspected(self, provider, executable, entries):
        """Show a CLI's models unless the connection changed to the API meanwhile."""
        if self.endpoints[provider].currentData() != "api":
            self.show_models(provider, executable, entries)

    def show_models(self, provider, executable, entries):
        """Lay out (label, ID, issue) entries, keeping the checks of models still listed."""
        if executable != self.provider_executable(provider):
            return  # The path changed while inspecting.
        grid = self.model_grids[provider]
        previous = {model: self.model_checks.pop(model) for model in self.provider_models[provider]}
        for check in previous.values():
            grid.removeWidget(check)
        for index, (label, model, issue) in enumerate(entries):
            check = previous.pop(model, None)
            if check is None:
                check = QCheckBox(label)
                check.setChecked(model not in self.disabled_models)
            check.setEnabled(not issue)
            check.setToolTip(issue or "")
            grid.addWidget(check, index // 2, index % 2)
            self.model_checks[model] = check
        for check in previous.values():
            check.deleteLater()
        self.provider_models[provider] = [model for _, model, _ in entries]

    def forget_api_key(self, name, placeholder):
        from ..core.credentials import remove_api_key
        key, forget = self.keys[name]
        if not remove_api_key(name):
            QMessageBox.warning(self, tr("API key"), tr("Could not delete the saved API key."))
            return
        key.clear()
        key.setPlaceholderText(placeholder)
        forget.setEnabled(False)

    def accept(self):
        from ..core.api_protocol import stored_key_name
        from ..core.credentials import has_api_key, store_api_key
        values = self.options()
        if values[self.provider + "_endpoint"] == "cli" and not self.provider_executable(self.provider):
            QMessageBox.warning(self, tr("Executable"), tr("Enter the path of the CLI executable."))
            return
        for provider in self.endpoints:
            name = stored_key_name(values, provider)
            if name and not self.keys[name][0].text().strip() and not has_api_key(name):
                QMessageBox.warning(self, tr("API key"), tr("Enter an API key for this model service."))
                self.provider_tabs.setCurrentWidget(self.provider_pages[provider])
                self.keys[name][0].setFocus()
                return
        for name, (key, forget) in self.keys.items():
            if not key.text().strip():
                continue
            if not store_api_key(name, key.text()):
                QMessageBox.warning(self, tr("API key"), tr("Could not save the API key. "
                                                            "Check the QGIS master password and try again."))
                return
            key.clear()
            key.setPlaceholderText(tr("Saved. Enter a new key to replace it."))
            forget.setEnabled(True)
        super().accept()

    def confirm_delete_past_sessions(self):
        if self.delete_past_sessions_callback is None:
            return
        if QMessageBox.question(
                self, tr("Delete all past sessions"),
                tr("Delete all past sessions? The current session, QGIS layers, and agent history will remain."),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        try:
            if not self.delete_past_sessions_callback():
                QMessageBox.warning(self, tr("Delete error"), tr("Could not save the current session."))
        except Exception as exc:
            QMessageBox.warning(self, tr("Delete error"), str(exc))

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("Claude Code executable"))
        if path:
            self.executable.setText(path)
            self.update_model_checks("claude")

    def browse_codex(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("Codex executable"))
        if path:
            self.codex_executable.setText(path)
            self.update_model_checks("codex")

    def options(self):
        return {"executable": self.executable.text().strip(),
                "codex_executable": self.codex_executable.text().strip(),
                "custom_prompt": self.custom_prompt.toPlainText().strip(),
                "notifications": self.notifications.isChecked(),
                **{provider + "_web_search": check.isChecked() for provider, check in self.web_search.items()},
                **{provider + "_endpoint": choice.currentData() for provider, choice in self.endpoints.items()},
                **{provider + "_" + name: fields[name].currentData()
                   for provider, fields in self.fields.items() for name in ("api_auth", "aws_auth")},
                **{provider + "_" + name: fields[name].text().strip()
                   for provider, fields in self.fields.items()
                   for name in ("base_url", "region", "aws_access_key_id")},
                # Saved as one comma-separated setting, as a single ID was before.
                **{provider + "_custom_model": ", ".join(fields["custom_model"].ids())
                   for provider, fields in self.fields.items()},
                **{provider + "_authcfg": fields["authcfg"].configId() for provider, fields in self.fields.items()},
                # Keep hidden models the dialog does not list, such as Codex models the CLI did not list now.
                "disabled_models": [model for model in self.disabled_models if model not in self.model_checks] +
                                   [model for model, check in self.model_checks.items() if not check.isChecked()],
                **self.capabilities.selected_options(),
                "codex_capabilities": self.codex_capabilities.selected_options()}
