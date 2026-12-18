"""Load config/config.yaml and merge it over the built-in DEFAULTS.

main.py calls load_config() at start-up; the control desk's Config editor
(PUT /api/config in api/server.py) calls save_config(). This is Chat Credits'
own config file, not Stream Core's. The ``credits:`` look defaults come from
core/credits_theme.py; live look edits are saved to data/theme.json instead.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any

import yaml

from core.credits_theme import LOOK_DEFAULTS

log = logging.getLogger("core.config")

# Common chat bots that should never appear in the credits.
DEFAULT_IGNORE = [
    "nightbot",
    "streamelements",
    "streamlabs",
    "moobot",
    "fossabot",
    "wizebot",
    "sery_bot",
    "commanderroot",
    "soundalerts",
    "kofistreambot",
    "own3d",
]

# Every key the app reads, with its fallback value. Ports: Stream Core 3850, this app 3854.
DEFAULTS: dict[str, Any] = {
    "app": {
        "host": "127.0.0.1",
        "port": 3854,
        "log_level": "INFO",
        "session_file": "data/session.json",
        "save_every_sec": 10,
    },
    "roster": {
        "ignore_usernames": DEFAULT_IGNORE,
        "ignore_own_channel": True,
        "min_message_length": 1,
    },
    "twitch": {
        "enabled": False,
        "channel": "",
    },
    "kick": {
        "enabled": False,
        "channel_slug": "",
        "chatroom_id": None,
    },
    "youtube": {
        "enabled": False,
        "api_key": "",
        "video_id": "",
        "live_chat_id": "",
    },
    "ingest": {
        "stream_core": {
            "enabled": False,
            "ws_url": "ws://127.0.0.1:3850/ws",
        }
    },
    "credits": {
        **LOOK_DEFAULTS,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge ``override`` into a copy of ``base`` (nested dicts merge, other values replace)."""
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(root: Path) -> dict:
    """Return the merged config. Falls back to config.example.yaml, then to DEFAULTS.

    If the YAML has tab indentation (common after editing in Notepad) or a BOM,
    the leading tabs are turned into spaces and the file is rewritten, because
    YAML does not allow tabs for indentation.
    """
    path = root / "config" / "config.yaml"
    if not path.exists():
        example = root / "config" / "config.example.yaml"
        if example.exists():
            log.warning("config.yaml missing — loading config.example.yaml")
            path = example
        else:
            log.warning("No config file found — using built-in defaults")
            return copy.deepcopy(DEFAULTS)

    with path.open("r", encoding="utf-8-sig") as f:
        text = f.read()
    if "\t" in text or text.startswith("\ufeff"):
        lines = []
        for raw in text.lstrip("\ufeff").splitlines(True):
            if "\t" not in raw:
                lines.append(raw)
                continue
            newline = "\n" if raw.endswith("\n") else ""
            body = raw[:-1] if newline else raw
            stripped = body.lstrip(" \t")
            lead = body[: len(body) - len(stripped)]
            lines.append(lead.expandtabs(2) + stripped + newline)
        text = "".join(lines)
        try:
            path.write_text(text, encoding="utf-8")
            log.warning("Rewrote %s to replace tab indentation", path)
        except OSError:
            pass
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise RuntimeError(
            f"Could not parse {path}. YAML does not allow tab indent.\n{exc}"
        ) from exc
    if not isinstance(raw, dict):
        raw = {}
    return _deep_merge(DEFAULTS, raw)


def save_config(root: Path, data: dict) -> Path:
    """Write config.yaml (merged with defaults). Platform toggles need a restart."""
    merged = _deep_merge(DEFAULTS, data or {})
    path = root / "config" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Note: yaml.safe_dump drops any comments the user had in config.yaml.
    text = yaml.safe_dump(
        merged,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
        width=100,
        indent=2,
    )
    header = (
        "# Fridge Chat Credits configuration\n"
        "# Edited by the control-desk Config editor or by hand.\n"
        "# Restart Chat Credits after changing platforms / ingest.\n\n"
    )
    path.write_text(header + text, encoding="utf-8")
    log.info("Saved config to %s", path)
    return path


# ----------------------------------------------------------------------
# Checking a config before it is written
# ----------------------------------------------------------------------

# Log levels uvicorn and logging both understand (app.log_level).
LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "TRACE"}


def _as_number(value: Any, whole: bool) -> Any:
    """``value`` as int/float the way main.py / the adapters read it (int() / float()),
    or None when that would fail. bool is refused (YAML/JSON true is not a port);
    a quoted number from a hand-edited config.yaml ("3854") is accepted."""
    if isinstance(value, bool) or value is None:
        return None
    # int("12.0") fails in main.py / kick.py, so a quoted whole number must be digits.
    if whole and isinstance(value, str) and not value.strip().lstrip("-").isdigit():
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    if whole:
        return int(num) if num == int(num) else None
    return num


def _in_range(value: Any, lo: float, hi: float, whole: bool = True) -> bool:
    num = _as_number(value, whole)
    return num is not None and lo <= num <= hi


def validate_config(data: Any) -> list[str]:
    """Return a list of plain-English problems with ``data``; empty means it may be saved.

    Called by PUT /api/config (api/server.py) before save_config(), so the desk's
    Config editor can never write a config.yaml that stops Chat Credits from starting
    (main.py reads app.port with int(), adapters read the sections as dicts, etc.).
    Only keys this app reads are checked (the ones in DEFAULTS plus youtube.mode and
    app.allowed_hosts / allowed_origins for core/local_guard.py); other keys pass
    untouched. Keep this in step with DEFAULTS when a setting is added.
    """
    if not isinstance(data, dict):
        return ["the config must be an object"]
    problems: list[str] = []

    # Every known top-level section must be a mapping, or later .get() calls crash.
    for section in DEFAULTS:
        if section in data and data[section] is not None and not isinstance(data[section], dict):
            problems.append(f"{section} must be a section (key: value lines)")
    if problems:
        return problems

    def sec(name: str) -> dict:
        return data.get(name) or {}

    def want_str(where: str, value: Any, max_len: int = 200) -> None:
        if value is not None and not isinstance(value, str):
            problems.append(f"{where} must be text")
        elif isinstance(value, str) and len(value) > max_len:
            problems.append(f"{where} is too long (max {max_len} characters)")

    def want_bool(where: str, value: Any) -> None:
        if value is not None and not isinstance(value, bool):
            problems.append(f"{where} must be true or false")

    def want_str_list(where: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            problems.append(f"{where} must be a list of names")

    app = sec("app")
    if "host" in app:
        want_str("app.host", app["host"], 255)
    if "port" in app and not _in_range(app["port"], 1, 65535):
        problems.append("app.port must be a whole number from 1 to 65535")
    if "log_level" in app and str(app["log_level"]).upper() not in LOG_LEVELS:
        problems.append("app.log_level must be one of " + ", ".join(sorted(LOG_LEVELS)))
    if "session_file" in app:
        want_str("app.session_file", app["session_file"], 255)
    # Seconds between session.json saves; 0 or less would spin the save loop.
    if "save_every_sec" in app and not _in_range(app["save_every_sec"], 1, 3600, whole=False):
        problems.append("app.save_every_sec must be a number of seconds from 1 to 3600")
    for key in ("allowed_hosts", "allowed_origins"):
        if key in app:
            want_str_list(f"app.{key}", app[key])

    roster = sec("roster")
    if "ignore_usernames" in roster:
        want_str_list("roster.ignore_usernames", roster["ignore_usernames"])
    if "ignore_own_channel" in roster:
        want_bool("roster.ignore_own_channel", roster["ignore_own_channel"])
    if "min_message_length" in roster and not _in_range(roster["min_message_length"], 0, 500):
        problems.append("roster.min_message_length must be a whole number from 0 to 500")

    twitch = sec("twitch")
    want_bool("twitch.enabled", twitch.get("enabled"))
    want_str("twitch.channel", twitch.get("channel"), 100)

    kick = sec("kick")
    want_bool("kick.enabled", kick.get("enabled"))
    want_str("kick.channel_slug", kick.get("channel_slug"), 100)
    cid = kick.get("chatroom_id")
    if cid not in (None, ""):
        # adapters/kick.py does int(chatroom_id); a digit string is fine too.
        if not _in_range(cid, 1, 10**15):
            problems.append("kick.chatroom_id must be a number (or empty)")

    yt = sec("youtube")
    want_bool("youtube.enabled", yt.get("enabled"))
    for key in ("api_key", "video_id", "live_chat_id", "channel_id"):
        want_str(f"youtube.{key}", yt.get(key))
    if yt.get("mode") not in (None, "") and str(yt.get("mode")).strip().lower() not in (
        "official", "api", "data", "innertube", "unofficial", "web",
    ):
        problems.append("youtube.mode must be official or innertube (or empty for automatic)")

    ingest = sec("ingest")
    core_ingest = ingest.get("stream_core")
    if core_ingest is not None and not isinstance(core_ingest, dict):
        problems.append("ingest.stream_core must be a section")
    elif core_ingest:
        want_bool("ingest.stream_core.enabled", core_ingest.get("enabled"))
        url = core_ingest.get("ws_url")
        if url not in (None, "") and not (isinstance(url, str) and url.startswith(("ws://", "wss://"))):
            problems.append("ingest.stream_core.ws_url must start with ws:// or wss://")

    return problems
