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


def shown(dialog, provider, *names):
    """The names of the given rows that are visible."""
    return {name for name in names if not dialog.rows[provider][name][0].isHidden()
            and not dialog.rows[provider][name][1].isHidden()}


ROWS = ("executable", "base_url", "api_auth", "api_key", "authcfg", "aws_auth", "aws_access_key_id", "aws_secret",
        "bedrock_key", "region", "custom_model")

# Settings from before the connection choice move to it: an API key meant the API, else the CLI.
QSettings().setValue("mapsuke/claude_endpoint", "default")
QSettings().setValue("mapsuke/claude_auth", "api_key")
QSettings().setValue("mapsuke/codex_endpoint", "openai-compatible")
QSettings().setValue("mapsuke/codex_base_url", "http://localhost:8000/v1")
migrated = AgentSession(session_path=Path(settings_dir.name) / "migrated.sqlite3")
assert migrated.options["claude_endpoint"] == "api" and migrated.options["claude_api_auth"] == "api_key"
assert migrated.options["codex_endpoint"] == "api" and migrated.options["codex_api_auth"] == "authcfg"
assert migrated.options["codex_base_url"] == "http://localhost:8000/v1"
assert QSettings().value("mapsuke/claude_auth") is None
migrated.shutdown()
for key in ("claude_endpoint", "codex_endpoint", "codex_base_url", "codex_api_auth"):
    QSettings().remove("mapsuke/" + key)
QSettings().setValue("mapsuke/codex_endpoint", "default")
assert AgentSession(session_path=Path(settings_dir.name) / "migrated.sqlite3").options["codex_endpoint"] == "cli"
QSettings().remove("mapsuke/codex_endpoint")
session = AgentSession(session_path=Path(settings_dir.name) / "sessions.sqlite3")
session.restore()
dialog = SettingsDialog(session.options)
assert dialog.web_search['claude'].text() == tr('Allow WebSearch + WebFetch')
assert dialog.web_search['codex'].text() == tr('Allow WebSearch')
for provider in ("claude", "codex"):
    form = dialog.provider_pages[provider].widget(0).layout().itemAt(0).layout()
    assert isinstance(form, QFormLayout)
    assert form.labelForField(dialog.endpoints[provider]).text() == tr("Connection")
    assert form.getWidgetPosition(dialog.endpoints[provider])[0] == 0
    # The CLI shows only its path; skills and connectors stay available.
    assert dialog.endpoints[provider].currentData() == "cli"
    assert shown(dialog, provider, *ROWS) == {"executable"}
    assert dialog.model_lists[provider].isEnabled() and dialog.web_search[provider].isEnabled()
    assert all(dialog.provider_pages[provider].isTabEnabled(i) for i in range(dialog.provider_pages[provider].count()))
    # The API: base URL and authentication, with the key or a QGIS configuration.
    dialog.endpoints[provider].setCurrentIndex(dialog.endpoints[provider].findData("api"))
    assert shown(dialog, provider, *ROWS) == {"base_url", "api_auth", "api_key", "custom_model"}
    assert not any(dialog.provider_pages[provider].isTabEnabled(i) for i in range(1, dialog.provider_pages[provider].count()))
    assert dialog.model_lists[provider].isEnabled()
    dialog.fields[provider]["api_auth"].setCurrentIndex(1)
    assert shown(dialog, provider, *ROWS) == {"base_url", "api_auth", "authcfg", "custom_model"}
    # A compatible server has neither the official models nor web search.
    dialog.fields[provider]["base_url"].setText("http://localhost:8000/v1")
    assert not dialog.model_lists[provider].isEnabled() and not dialog.web_search[provider].isEnabled()
    dialog.fields[provider]["base_url"].clear()
    dialog.fields[provider]["api_auth"].setCurrentIndex(0)
    # Bedrock: AWS credentials or a Bedrock API key, and the Region.
    bedrock = "bedrock" if provider == "claude" else "amazon-bedrock"
    dialog.endpoints[provider].setCurrentIndex(dialog.endpoints[provider].findData(bedrock))
    assert shown(dialog, provider, *ROWS) == {"aws_auth", "aws_access_key_id", "aws_secret", "region", "custom_model"}
    dialog.fields[provider]["aws_auth"].setCurrentIndex(1)
    assert shown(dialog, provider, *ROWS) == {"aws_auth", "bedrock_key", "region", "custom_model"}
    dialog.fields[provider]["aws_auth"].setCurrentIndex(0)
    dialog.endpoints[provider].setCurrentIndex(0)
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
    # Bedrock disables the whole list; returning to the CLI keeps the gray-out.
    gated.endpoints["claude"].setCurrentIndex(gated.endpoints["claude"].findData("bedrock"))
    assert not gated.model_checks["claude-sonnet-5"].isEnabled()
    gated.endpoints["claude"].setCurrentIndex(gated.endpoints["claude"].findData("cli"))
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
# Custom model IDs: added one by one, removed by selection, and a typed ID counts on OK.
models = dialog.fields["claude"]["custom_model"]
for text in ("claude-test", "us.anthropic.old-v1:0, claude-test"):
    models.entry.setText(text)
    models.add_button.click()
assert models.listed() == ["claude-test", "us.anthropic.old-v1:0"] and not models.entry.text()
assert not models.remove_button.isEnabled()
models.list.item(1).setSelected(True)
models.remove_button.click()
assert models.listed() == ["claude-test"]
dialog.fields["codex"]["custom_model"].entry.setText("global.openai.gpt-6-sol")
assert dialog.options()["codex_custom_model"] == "global.openai.gpt-6-sol"
if "--screenshot" in sys.argv:
    dialog.provider_tabs.setCurrentWidget(dialog.provider_pages["claude"])
    dialog.show()
    app.processEvents()
    dialog.grab().save("/tmp/mapsuke-endpoint-settings.png")
assert shown(dialog, "claude", "custom_model")
assert not dialog.model_lists["claude"].isEnabled() and not dialog.model_lists["codex"].isEnabled()
dialog.endpoints["codex"].setCurrentIndex(dialog.endpoints["codex"].findData("amazon-bedrock"))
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
assert values["claude_aws_auth"] == "aws" and values["codex_api_auth"] == "api_key"
dialog.fields["claude"]["region"].setText("eu-west-1")
values = dialog.options()
session.agent_started = True
session.native_session_id = "old-cli-session"
session.update_settings(values)
assert session.options["model"] == ""
assert not session.agent_started and session.native_session_id != "old-cli-session"
assert session.options["claude_custom_model"] == "claude-test"
assert session.options["claude_region"] == "eu-west-1"
restored = SettingsDialog(session.options)
assert QSettings().value('mapsuke/claude_web_search', False, type=bool)
assert restored.web_search["claude"].isChecked() and restored.web_search["codex"].isChecked()
restored.web_search["claude"].setChecked(False)
restored.web_search["codex"].setChecked(False)
restored.reject()
assert session.options['claude_web_search'] is True and session.options['codex_web_search'] is True
assert restored.endpoints["claude"].currentData() == "bedrock"
assert restored.endpoints["codex"].currentData() == "amazon-bedrock-runtime"
assert restored.fields["claude"]["region"].text() == "eu-west-1"
assert restored.mierune_link.textInteractionFlags() & Qt.TextInteractionFlag.LinksAccessibleByKeyboard
restored.close()
from mapsuke_endpoint_ui_test.core import credentials
assert QgsApplication.authManager().setMasterPassword("mapsuke-endpoint-smoke", True)
key_dialog = SettingsDialog(session.options)
key_dialog.endpoints["claude"].setCurrentIndex(key_dialog.endpoints["claude"].findData("api"))
key_dialog.keys["claude"][0].setText("endpoint-smoke-key")
# A Bedrock API key is stored apart from the API key.
key_dialog.fields["codex"]["aws_auth"].setCurrentIndex(1)
from unittest.mock import patch
from qgis.PyQt.QtWidgets import QMessageBox
with patch.object(QMessageBox, "warning") as warning:
    key_dialog.accept()  # No Bedrock API key yet
assert warning.called and key_dialog.result() == 0
key_dialog.keys["codex_bedrock"][0].setText("bedrock-smoke-key")
# An access key ID needs its secret; empty, the AWS credentials come from the environment.
key_dialog.endpoints["claude"].setCurrentIndex(key_dialog.endpoints["claude"].findData("bedrock"))
key_dialog.fields["claude"]["aws_access_key_id"].setText("AKSMOKE")
with patch.object(QMessageBox, "warning") as warning:
    key_dialog.accept()
assert warning.called and key_dialog.result() == 0
key_dialog.keys["claude_aws_secret"][0].setText("aws-secret-smoke")
key_dialog.accept()
assert credentials.api_key("claude_aws_secret") == "aws-secret-smoke"
assert key_dialog.options()["claude_aws_access_key_id"] == "AKSMOKE"
assert credentials.remove_api_key("claude_aws_secret")
assert credentials.api_key("claude") == "endpoint-smoke-key"
assert credentials.api_key("codex_bedrock") == "bedrock-smoke-key" and not credentials.has_api_key("codex")
assert key_dialog.options()["codex_aws_auth"] == "bedrock_key"
assert credentials.remove_api_key("claude") and credentials.remove_api_key("codex_bedrock")
# A compatible server with a QGIS authentication configuration needs no key.
compatible = SettingsDialog(session.options)
compatible.endpoints["codex"].setCurrentIndex(compatible.endpoints["codex"].findData("api"))
compatible.fields["codex"]["api_auth"].setCurrentIndex(compatible.fields["codex"]["api_auth"].findData("authcfg"))
compatible.fields["codex"]["base_url"].setText("http://localhost:8000/v1")
from qgis.core import QgsAuthMethodConfig
config = QgsAuthMethodConfig("Basic")
config.setName("compatible")
config.setConfig("username", "user")
config.setConfig("password", "pass")
ok, config = QgsApplication.authManager().storeAuthenticationConfig(config)
assert ok
compatible.fields["codex"]["authcfg"].setConfigId(config.id())
compatible.accept()
assert compatible.result() == 1
values = compatible.options()
assert values["codex_endpoint"] == "api" and values["codex_authcfg"] == config.id()
assert values["codex_base_url"] == "http://localhost:8000/v1"
# The CLI needs its path.
compatible = SettingsDialog({**session.options, "provider": "codex", "codex_endpoint": "cli", "codex_executable": ""})
with patch.object(QMessageBox, "warning") as warning:
    compatible.accept()
assert warning.called and compatible.result() == 0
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
dock.session.update_settings({"claude_endpoint": "cli"})
assert "claude-test" not in picker_models() and "claude-sonnet-5" in picker_models()
# The official API lists its models after the custom one; a compatible server only the custom one.
dock.session.update_settings({"claude_endpoint": "api"})
assert {"claude-test", "claude-sonnet-5"} <= picker_models()
dock.session.update_settings({"claude_base_url": "http://localhost:4000/v1"})
assert picker_models() == {"claude-test", ""}, picker_models()
dock.session.update_settings({"claude_endpoint": "bedrock", "claude_base_url": ""})
assert picker_models() == {"claude-test", ""}, picker_models()
# Effort reaches the API only for table models that take it.
dock.session.set_model("claude-test")
assert not dock.session.effort_available() and not dock.effort_selector.isEnabled()
dock.session.set_model("global.anthropic.claude-opus-5-5")
assert dock.session.effort_available()
dock.session.set_model("claude-opus-4-5")
assert not dock.session.effort_available()
dock.session.update_settings({"claude_endpoint": "cli"})
dock.session.set_model("claude-test")
assert dock.session.effort_available()
dock.session.set_model("")
dock.session.new_chat("codex")
assert dock.session.options["provider"] == "codex"
assert picker_models() == {"global.openai.gpt-6-sol", ""}, picker_models()
dock.session.update_settings({"codex_endpoint": "amazon-bedrock"})
assert picker_models() == {"global.openai.gpt-6-sol", ""}, picker_models()
dock.session.update_settings({"codex_endpoint": "cli"})
assert "global.openai.gpt-6-sol" not in picker_models()
dock.session.update_settings({"claude_web_search": False, "codex_web_search": False})
assert not QSettings().value("mapsuke/claude_web_search", True, type=bool)
assert not QSettings().value("mapsuke/codex_web_search", True, type=bool)
dock.session.shutdown()
dock.close()
print("PASS: endpoint settings UI and persistence")
os._exit(0)
