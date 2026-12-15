"""Inspect the configured CLI before offering pinned model IDs."""
from ..i18n import tr

import json
import re
import shutil
import subprocess  # nosec B404
import threading
from functools import lru_cache
from pathlib import Path

from .models import CLAUDE, CLAUDE_CHOICES, DEFAULT_CHOICE, MODELS, OPENAI, codex_models, min_claude_version


def _binary_key(executable):
    path = shutil.which(executable) or executable
    try:
        stat = Path(path).stat()
    except OSError:
        return path, None, None
    return path, stat.st_mtime_ns, stat.st_size


@lru_cache(maxsize=16)
def _capabilities(provider, path, modified, size):
    try:
        # Without --bundled, Codex lists the account's catalog, which gains new
        # models without a CLI update. It caches the catalog and falls back to
        # the bundled one when signed out, but a stale cache costs a network fetch.
        args = [path, "--version"] if provider == "claude" else [path, "debug", "models"]
        # The configured CLI is invoked with fixed arguments and no shell.
        result = subprocess.run(args, capture_output=True, text=True,  # nosec B603
                                timeout=2 if provider == "claude" else 10, check=True)
        if provider == "claude":
            match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", result.stdout)
            return tuple(map(int, match.groups())) if match else None
        return codex_models(json.loads(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        # A custom or older CLI may not expose a local inventory. Let its own
        # model validation report an error rather than guessing compatibility.
        return None


def unavailable_reason(provider, executable, model):
    """Return a proven CLI-version incompatibility, never a catalog guess."""
    if provider != "claude" or not model:
        return None
    capability = _capabilities(provider, *_binary_key(executable))
    if capability is None:
        return None
    required = min_claude_version(model)
    if required and capability < required:
        return (model + tr(" requires Claude Code ") + '.'.join(map(str, required)) +
                tr(" or later (current version: ") + '.'.join(map(str, capability)) + ")")
    return None


_inspected = set()
_pending = set()


def listed_codex_models(executable, on_ready=None):
    """Return the CLI's picker models as Model rows, or None when it cannot list them.

    With on_ready, never block: until the CLI has been inspected, return None,
    inspect it on a worker thread, and call on_ready() from that thread.
    """
    key = ("codex",) + _binary_key(executable)
    if on_ready is None or key in _inspected:
        listed = _capabilities(*key)
        _inspected.add(key)
        return listed
    if key not in _pending:
        _pending.add(key)
        threading.Thread(target=lambda: (listed_codex_models(executable), on_ready()), daemon=True).start()
    return None


def api_table(provider):
    """The Model rows of the provider's own API, newest first."""
    return CLAUDE if provider == "claude" else OPENAI


def known_models(provider, executable, api=False):
    """Map IDs to Model rows without running the CLI; Codex's CLI has none until it is listed."""
    if provider != "codex":
        return MODELS
    if api:
        return {model.id: model for model in OPENAI}
    key = ("codex",) + _binary_key(executable)
    return {model.id: model for model in (_capabilities(*key) if key in _inspected else None) or ()}


def offered_models(provider, executable, on_ready=None):
    """Return (label, ID, issue) for each model the default service offers with this CLI.

    Claude's come from the table, each with any CLI-version issue; Codex's are the
    CLI's catalog, empty until listed (on_ready works as in listed_codex_models).
    """
    if provider == "codex":
        return [(model.label, model.id, None) for model in listed_codex_models(executable, on_ready) or ()]
    return [(label, model, unavailable_reason(provider, executable, model)) for label, model in CLAUDE_CHOICES]


def is_listed(model, listed):
    """Whether an API's model list has the ID, also as a dated snapshot such as claude-haiku-4-5-20251001."""
    snapshot = re.compile(re.escape(model) + r"-\d{4}-?\d{2}-?\d{2}")
    return model in listed or any(snapshot.fullmatch(entry) for entry in listed)


def custom_models(text):
    """The model IDs in a custom model setting, separated by commas or spaces, without repeats."""
    return list(dict.fromkeys(model for model in re.split(r"[\s,]+", text) if model))


def picker_models(provider, executable, connection, custom_model, on_ready=None, listed=None):
    """Return (label, ID) for the chat picker: the custom model, the models offered, then Default.

    connection: "cli" offers what the CLI can run; "api" (the provider's own API) offers its
    table, only the models in listed once the API has listed them; None offers none.
    """
    ids = custom_models(custom_model)
    custom = [(model, model) for model in ids]
    if connection == "cli":
        offered = [(label, model) for label, model, issue in offered_models(provider, executable, on_ready)
                   if not issue]
    elif connection == "api":
        offered = [(row.label, row.id) for row in api_table(provider) if listed is None or is_listed(row.id, listed)]
    else:
        offered = []
    return custom + [entry for entry in offered if entry[1] not in ids] + [DEFAULT_CHOICE]
