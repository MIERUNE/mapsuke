import json
import tempfile
import threading
import unittest
from pathlib import Path

from mapsuke.core import model_compat
from mapsuke.core.model_compat import (_capabilities, custom_models, is_listed, known_models, listed_codex_models, picker_models,
                                       unavailable_reason)
from mapsuke.core.models import DEFAULT_CHOICE, Model


class ModelCompatibilityTests(unittest.TestCase):
    def tearDown(self):
        _capabilities.cache_clear()
        model_compat._inspected.clear()
        model_compat._pending.clear()

    def test_claude_version_blocks_only_models_requiring_newer_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            cli = Path(directory) / "claude"
            cli.write_text("#!/bin/sh\necho '2.1.238 (Claude Code)'\n")
            cli.chmod(0o755)
            self.assertIn("2.1.280", unavailable_reason("claude", str(cli), "claude-opus-5-5"))
            self.assertIn("2.1.257", unavailable_reason("claude", str(cli), "claude-fable-5-1"))
            self.assertIn("2.1.321", unavailable_reason("claude", str(cli), "claude-fable-5-2"))
            self.assertIsNone(unavailable_reason("claude", str(cli), "claude-sonnet-5"))
            self.assertIsNone(unavailable_reason("claude", str(cli), ""))
            cli.write_text("#!/bin/sh\necho '2.1.280 (Claude Code)'\n")
            self.assertIsNone(unavailable_reason("claude", str(cli), "claude-opus-5-5"))
            self.assertIn("2.1.284", unavailable_reason("claude", str(cli), "claude-sonnet-5-5"))
            cli.write_text("#!/bin/sh\necho '2.1.292 (Claude Code)'\n")
            self.assertIn("2.1.293", unavailable_reason("claude", str(cli), "claude-haiku-5-5"))
            cli.write_text("#!/bin/sh\necho '2.1.293 (Claude Code)'\n")
            self.assertIsNone(unavailable_reason("claude", str(cli), "claude-haiku-5-5"))
            for model in ("claude-opus-5-6", "claude-sonnet-5-6"):
                self.assertIn("2.1.354", unavailable_reason("claude", str(cli), model))
            # A CLI from before Opus 4.6 still offers the 4.5 generation.
            cli.write_text("#!/bin/sh\necho '2.0.60 (Claude Code)'\n")
            self.assertIsNone(unavailable_reason("claude", str(cli), "claude-opus-4-5"))
            self.assertIsNone(unavailable_reason("claude", str(cli), "claude-sonnet-4-5"))
            self.assertIsNone(unavailable_reason("claude", str(cli), "claude-haiku-4-5-20251001"))
            for model, version in (("claude-opus-4-6", "2.1.32"), ("claude-sonnet-4-6", "2.1.45"),
                                   ("claude-opus-4-7", "2.1.111"), ("claude-opus-4-8", "2.1.154")):
                self.assertIn(version, unavailable_reason("claude", str(cli), model))

    def test_codex_models_come_from_account_catalog(self):
        with tempfile.TemporaryDirectory() as directory:
            cli = Path(directory) / "codex"
            catalog = json.dumps({"models": [
                {"slug": "gpt-b", "display_name": "GPT B", "priority": 2, "visibility": "list",
                 "context_window": 272000, "additional_speed_tiers": ["fast"]},
                {"slug": "gpt-a", "priority": 1, "visibility": "list"},
                {"slug": "gpt-hidden", "priority": 0, "visibility": "hide"}]})
            # --bundled would hide models the account catalog already serves.
            cli.write_text("#!/bin/sh\n[ \"$*\" = 'debug models' ] || exit 1\necho '" + catalog + "'\n")
            cli.chmod(0o755)
            self.assertEqual(known_models("codex", str(cli)), {})  # Never runs the CLI itself.
            self.assertEqual(listed_codex_models(str(cli)), (
                Model("gpt-a", "gpt-a", None, None, None, False),
                Model("GPT B", "gpt-b", 272000, None, None, True)))
            self.assertEqual(set(known_models("codex", str(cli))), {"gpt-a", "gpt-b"})
            self.assertIsNone(unavailable_reason("codex", str(cli), "gpt-hidden"))
            self.assertIn("claude-opus-5", known_models("claude", str(cli)))

    def test_codex_inspection_with_callback_does_not_block(self):
        with tempfile.TemporaryDirectory() as directory:
            cli = Path(directory) / "codex"
            cli.write_text("#!/bin/sh\nsleep 0.2\necho '{\"models\": [{\"slug\": \"gpt-5.5\", \"visibility\": \"list\"}]}'\n")
            cli.chmod(0o755)
            done = threading.Event()
            self.assertIsNone(listed_codex_models(str(cli), done.set))
            # A second request while inspecting starts no other process.
            self.assertIsNone(listed_codex_models(str(cli), done.set))
            self.assertTrue(done.wait(5))
            self.assertEqual([model.id for model in listed_codex_models(str(cli), done.set)], ["gpt-5.5"])
            self.assertEqual(_capabilities.cache_info().misses, 1)

    def test_picker_offers_what_the_cli_can_run_then_default(self):
        with tempfile.TemporaryDirectory() as directory:
            cli = Path(directory) / "claude"
            cli.write_text("#!/bin/sh\necho '2.1.238 (Claude Code)'\n")
            cli.chmod(0o755)
            picked = picker_models("claude", str(cli), "cli", "")
            self.assertEqual(picked[-1], DEFAULT_CHOICE)
            self.assertIn(("Claude Sonnet 5", "claude-sonnet-5"), picked)
            self.assertNotIn("claude-opus-5-5", [model for _, model in picked])
            # The official API lists its custom model first, once.
            picked = picker_models("claude", str(cli), "cli", "claude-sonnet-5")
            self.assertEqual(picked[0], ("claude-sonnet-5", "claude-sonnet-5"))
            self.assertEqual([model for _, model in picked].count("claude-sonnet-5"), 1)
            self.assertEqual(picker_models("claude", str(cli), None, "custom-id"),
                             [("custom-id", "custom-id"), DEFAULT_CHOICE])
            self.assertEqual(picker_models("codex", str(cli), None, ""), [DEFAULT_CHOICE])

    def test_api_picker_offers_its_table_narrowed_to_what_the_api_lists(self):
        # The API needs no CLI, and the version gate does not apply.
        picked = [model for _, model in picker_models("claude", "/missing/claude", "api", "")]
        self.assertEqual(picked[0], "claude-opus-5-6")
        self.assertEqual(picked[-1], "")
        listed = {"claude-sonnet-5", "claude-haiku-4-5-20251001", "claude-opus-5-5-preview"}
        picked = [model for _, model in picker_models("claude", "/missing/claude", "api", "", listed=listed)]
        self.assertEqual(picked, ["claude-sonnet-5", "claude-haiku-4-5-20251001", ""])
        picked = [model for _, model in picker_models("codex", "/missing/codex", "api", "", listed={"gpt-6-sol"})]
        self.assertEqual(picked, ["gpt-6-sol", ""])
        self.assertIn("gpt-6-sol", known_models("codex", "/missing/codex", api=True))

    def test_several_custom_models_come_first(self):
        self.assertEqual(custom_models(" a, b  c,a ,"), ["a", "b", "c"])
        self.assertEqual(custom_models(""), [])
        self.assertEqual(picker_models("codex", "/missing/codex", None, "m1, us.anthropic.m2:0"),
                         [("m1", "m1"), ("us.anthropic.m2:0", "us.anthropic.m2:0"), DEFAULT_CHOICE])
        picked = [model for _, model in picker_models("codex", "/missing/codex", "api", "gpt-6-sol, mine",
                                                      listed={"gpt-6-sol", "gpt-6-luna"})]
        self.assertEqual(picked, ["gpt-6-sol", "mine", "gpt-6-luna", ""])

    def test_listed_matches_dated_snapshots_only(self):
        self.assertTrue(is_listed("claude-sonnet-4-5", {"claude-sonnet-4-5-20250929"}))
        self.assertTrue(is_listed("gpt-6-sol", {"gpt-6-sol-2026-11-02"}))
        self.assertFalse(is_listed("claude-sonnet-5", {"claude-sonnet-5-5"}))
        self.assertFalse(is_listed("gpt-6-sol", {"gpt-6-sol-mini"}))

    def test_uninspectable_cli_does_not_guess(self):
        self.assertIsNone(unavailable_reason("claude", "/missing/claude", "claude-opus-5-5"))


if __name__ == "__main__":
    unittest.main()
