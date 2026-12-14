"""Exercise endpoint settings and model selection in the installed QGIS Qt runtime."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
auth_dir = tempfile.TemporaryDirectory()
os.environ["QGIS_AUTH_DB_DIR_PATH"] = auth_dir.name
from qgis.core import QgsApplication
from qgis.PyQt.QtCore import QSettings, Qt
import qgis

sys.path.insert(0, str(Path(qgis.__file__).resolve().parents[1] / "plugins"))

root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("mapsuke_endpoint_ui_test", root / "__init__.py",
                                              submodule_search_locations=[str(root)])
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
app = QgsApplication([], False)
app.initQgis()
sys.path.insert(0, str(Path(QgsApplication.pkgDataPath()) / "python/plugins"))
app.setOrganizationName("MapsukeEndpointTests")
app.setApplicationName("Smoke")
settings_dir = tempfile.TemporaryDirectory()
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, settings_dir.name)
QSettings().setValue("locale/overrideFlag", True)
QSettings().setValue("locale/userLocale", "ja_JP")

from mapsuke_endpoint_ui_test.core.session import AgentSession
from mapsuke_endpoint_ui_test.ui.chat import SettingsDialog
from mapsuke_endpoint_ui_test.i18n import tr
from qgis.PyQt.QtWidgets import QFormLayout, QMainWindow

session = AgentSession(session_path=Path(settings_dir.name) / "sessions.sqlite3")
session.restore()
dialog = SettingsDialog(session.options)
assert dialog.web_search['claude'].text() == tr('Allow WebSearch + WebFetch')
assert dialog.web_search['codex'].text() == tr('Allow WebSearch')
for provider in ("claude", "codex"):
    form = dialog.provider_pages[provider].widget(0).layout().itemAt(0).layout()
    assert isinstance(form, QFormLayout)
    rows = [form.labelForField(widget).text() for widget in
            (dialog.endpoints[provider], dialog.auth[provider])]
    assert rows == [tr("Model service"), tr("Authentication")], rows
    assert form.getWidgetPosition(dialog.endpoints[provider])[0] < form.getWidgetPosition(dialog.auth[provider])[0]
    assert [dialog.auth[provider].itemData(i) for i in range(dialog.auth[provider].count())] == [
        "subscription", "api_key"]
    assert dialog.auth[provider].isEnabled()
    assert dialog.model_lists[provider].isEnabled()
    assert dialog.api_key_rows[provider].isHidden()
    assert dialog.custom_models[provider].isHidden()
# The model list grays out what the picker hides and keeps the checks.
with tempfile.TemporaryDirectory() as directory:
    clis = {}
    for name, output in (("old-claude", "2.1.238 (Claude Code)"), ("new-claude", "2.1.300 (Claude Code)"),
                         ("codex", json.dumps({"models": [{"slug": "gpt-5.5", "visibility": "list"}]}))):
        clis[name] = Path(directory) / name
        clis[name].write_text("#!/bin/sh\necho '" + output + "'\n")
        clis[name].chmod(0o755)
    gated = SettingsDialog({**session.options, "executable": str(clis["old-claude"]),
                            "codex_executable": str(clis["codex"])})
    opus = gated.model_checks["claude-opus-5-5"]
    def inspected(check, enabled):
        # The CLI is inspected off the GUI thread.
        deadline = time.monotonic() + 10
        while check.isEnabled() != enabled and time.monotonic() < deadline:
            app.processEvents()
        return check.isEnabled() == enabled
    assert inspected(opus, False)
    # Codex's list is the CLI's catalog, filled in once inspected.
    deadline = time.monotonic() + 10
    while "gpt-5.5" not in gated.model_checks and time.monotonic() < deadline:
        app.processEvents()
    assert gated.provider_models["codex"] == ["gpt-5.5"]
    assert not opus.isEnabled() and opus.isChecked() and "2.1.280" in opus.toolTip()
    assert gated.model_checks["claude-sonnet-5"].isEnabled() and not gated.model_checks["claude-sonnet-5"].toolTip()
    assert gated.model_checks["gpt-5.5"].isEnabled()
    assert gated.options()["disabled_models"] == []
    # Bedrock disables the whole list; returning to Default keeps the gray-out.
    gated.endpoints["claude"].setCurrentIndex(gated.endpoints["claude"].findData("bedrock"))
    assert not gated.model_checks["claude-sonnet-5"].isEnabled()
    gated.endpoints["claude"].setCurrentIndex(gated.endpoints["claude"].findData("default"))
    assert gated.model_checks["claude-sonnet-5"].isEnabled() and not opus.isEnabled()
    gated.executable.setText(str(clis["new-claude"]))
    gated.executable.editingFinished.emit()
    assert inspected(opus, True) and not opus.toolTip()
    # A missing CLI cannot run any model, even on the default service.
    gated.executable.setText(str(Path(directory) / "missing-claude"))
    gated.executable.editingFinished.emit()
    assert not any(gated.model_checks[model].isEnabled() for model in gated.provider_models["claude"])
    assert "missing-claude" in opus.toolTip() and opus.isChecked()
    gated.reject()
# Changing the inactive provider must clear its saved model without resetting this chat.
session.set_model("claude-sonnet-5")
QSettings().setValue("mapsuke/codex_model", "gpt-6-astra")
session.agent_started = True
session.native_session_id = "active-claude"
session.update_settings({"codex_endpoint": "amazon-bedrock-runtime"})
assert session.options["model"] == "claude-sonnet-5"
assert session.agent_started and session.native_session_id == "active-claude"
assert QSettings().value("mapsuke/codex_model") == ""
session.agent_started = False
if "--screenshot" in sys.argv:
    dialog.provider_tabs.setCurrentWidget(dialog.provider_pages["claude"])
    dialog.show()
    app.processEvents()
    dialog.grab().save("/tmp/mapsuke-endpoint-settings-default.png")
for provider, mode in (("claude", "bedrock"), ("codex", "amazon-bedrock-runtime")):
    selector = dialog.endpoints[provider]
    selector.setCurrentIndex(selector.findData(mode))
    assert selector.currentData() == mode
dialog.custom_models["claude"].setText("claude-test")
dialog.custom_models["codex"].setText("global.openai.gpt-6-sol")
if "--screenshot" in sys.argv:
    dialog.provider_tabs.setCurrentWidget(dialog.provider_pages["claude"])
    dialog.show()
    app.processEvents()
    dialog.grab().save("/tmp/mapsuke-endpoint-settings.png")
assert not dialog.custom_models["claude"].isHidden()
assert not dialog.model_lists["claude"].isEnabled() and not dialog.model_lists["codex"].isEnabled()
assert dialog.auth["claude"].currentData() == "aws"
assert dialog.api_key_rows["claude"].isHidden()
assert dialog.auth["codex"].currentData() == "aws"
assert dialog.api_key_rows["codex"].isHidden()
assert dialog.auth["codex"].isEnabled()
dialog.endpoints["codex"].setCurrentIndex(dialog.endpoints["codex"].findData("amazon-bedrock"))
assert dialog.auth["codex"].currentData() == "aws" and dialog.api_key_rows["codex"].isHidden()
dialog.endpoints["codex"].setCurrentIndex(dialog.endpoints["codex"].findData("amazon-bedrock-runtime"))
if "--screenshot" in sys.argv:
    dialog.provider_tabs.setCurrentWidget(dialog.provider_pages["codex"])
    app.processEvents()
    dialog.grab().save("/tmp/mapsuke-endpoint-settings-bedrock.png")
for provider in ('claude', 'codex'):
    assert not dialog.web_search[provider].isChecked()
    assert dialog.provider_pages[provider].widget(0).isAncestorOf(dialog.web_search[provider])
assert dialog.provider_pages['claude'].widget(0).isAncestorOf(dialog.web_search["claude"])
dialog.web_search["claude"].setChecked(True)
assert not dialog.web_search["codex"].isChecked()
dialog.web_search["codex"].setChecked(True)
values = dialog.options()
assert values['claude_web_search'] is True and values['codex_web_search'] is True
assert values["claude_endpoint"] == "bedrock"
assert values["codex_endpoint"] == "amazon-bedrock-runtime"
assert values["claude_auth"] == "subscription" and values["codex_auth"] == "subscription"
dialog.endpoints["claude"].setCurrentIndex(dialog.endpoints["claude"].findData("default"))
dialog.auth["claude"].setCurrentIndex(dialog.auth["claude"].findData("api_key"))
dialog.endpoints["claude"].setCurrentIndex(dialog.endpoints["claude"].findData("bedrock"))
assert dialog.options()["claude_auth"] == "api_key"
dialog.endpoints["claude"].setCurrentIndex(dialog.endpoints["claude"].findData("default"))
assert dialog.auth["claude"].currentData() == "api_key"
dialog.endpoints["claude"].setCurrentIndex(dialog.endpoints["claude"].findData("bedrock"))
values = dialog.options()
session.agent_started = True
session.native_session_id = "old-cli-session"
session.update_settings(values)
assert session.options["model"] == ""
assert not session.agent_started and session.native_session_id != "old-cli-session"
assert session.options["claude_custom_model"] == "claude-test"
assert session.options["claude_auth"] == "api_key"
restored = SettingsDialog(session.options)
assert QSettings().value('mapsuke/claude_web_search', False, type=bool)
assert restored.web_search["claude"].isChecked() and restored.web_search["codex"].isChecked()
restored.web_search["claude"].setChecked(False)
restored.web_search["codex"].setChecked(False)
restored.reject()
assert session.options['claude_web_search'] is True and session.options['codex_web_search'] is True
assert restored.endpoints["claude"].currentData() == "bedrock"
assert restored.endpoints["codex"].currentData() == "amazon-bedrock-runtime"
assert restored.auth["claude"].currentData() == "aws"
assert restored.auth["codex"].currentData() == "aws"
assert restored.mierune_link.textInteractionFlags() & Qt.TextInteractionFlag.LinksAccessibleByKeyboard
restored.endpoints["claude"].setCurrentIndex(restored.endpoints["claude"].findData("default"))
assert restored.auth["claude"].currentData() == "api_key"
restored.close()
from mapsuke_endpoint_ui_test.core import credentials
assert QgsApplication.authManager().setMasterPassword("mapsuke-endpoint-smoke", True)
key_dialog = SettingsDialog(session.options)
key_dialog.endpoints["claude"].setCurrentIndex(key_dialog.endpoints["claude"].findData("default"))
key_dialog.api_keys["claude"][0].setText("endpoint-smoke-key")
key_dialog.accept()
assert credentials.api_key("claude") == "endpoint-smoke-key"
assert credentials.remove_api_key("claude")
# OpenAI compatible: only the base URL and QGIS auth rows, and the config's headers.
from qgis.core import QgsAuthMethodConfig
config = QgsAuthMethodConfig("Basic")
config.setName("compatible")
config.setConfig("username", "user")
config.setConfig("password", "pass")
ok, config = QgsApplication.authManager().storeAuthenticationConfig(config)
assert ok and config.id()
assert credentials.auth_headers("") == {}
# Qt 6 lowercases header names; HTTP treats them case-insensitively.
headers = {name.lower(): value for name, value in credentials.auth_headers(config.id()).items()}
assert headers == {"authorization": "Basic dXNlcjpwYXNz"}, headers
compatible = SettingsDialog(session.options)
compatible.endpoints["codex"].setCurrentIndex(compatible.endpoints["codex"].findData("openai-compatible"))
assert compatible.auth["codex"].isHidden() and not compatible.base_url.isHidden()
assert not compatible.authcfg.isHidden() and not compatible.custom_models["codex"].isHidden()
from unittest.mock import patch
from qgis.PyQt.QtWidgets import QMessageBox
with patch.object(QMessageBox, "warning") as warning:
    compatible.accept()  # No base URL yet
assert warning.called and compatible.result() == 0
compatible.base_url.setText("http://localhost:8000/v1")
compatible.authcfg.setConfigId(config.id())
compatible.accept()
values = compatible.options()
assert values["codex_endpoint"] == "openai-compatible" and values["codex_authcfg"] == config.id()
assert values["codex_base_url"] == "http://localhost:8000/v1"
compatible.endpoints["codex"].setCurrentIndex(compatible.endpoints["codex"].findData("default"))
assert not compatible.auth["codex"].isHidden() and compatible.base_url.isHidden()
compatible.close()
session.shutdown()
dialog.close()
from mapsuke_endpoint_ui_test.ui.dock import AgentDock
class DockIface:
    def __init__(self):
        self.window = QMainWindow()
    def mainWindow(self):
        return self.window
iface = DockIface()
dock = AgentDock(iface, Path(settings_dir.name) / "dock.sqlite3")
assert dock.session.options["claude_web_search"] is True and dock.session.options["codex_web_search"] is True
def picker_models():
    return {dock.model_selector.itemData(index) for index in range(dock.model_selector.count())}
assert picker_models() == {"claude-test", ""}, picker_models()
dock.session.update_settings({"claude_endpoint": "default"})
assert "claude-test" not in picker_models()
dock.session.update_settings({"claude_endpoint": "bedrock"})
assert picker_models() == {"claude-test", ""}, picker_models()
dock.session.new_chat("codex")
assert dock.session.options["provider"] == "codex"
assert picker_models() == {"global.openai.gpt-6-sol", ""}, picker_models()
dock.session.update_settings({"codex_endpoint": "amazon-bedrock"})
assert picker_models() == {"global.openai.gpt-6-sol", ""}, picker_models()
dock.session.update_settings({"codex_endpoint": "default"})
assert "global.openai.gpt-6-sol" not in picker_models()
dock.session.update_settings({"claude_web_search": False, "codex_web_search": False})
assert not QSettings().value("mapsuke/claude_web_search", True, type=bool)
assert not QSettings().value("mapsuke/codex_web_search", True, type=bool)
dock.session.shutdown()
dock.close()
print("PASS: endpoint settings UI and persistence")
os._exit(0)
