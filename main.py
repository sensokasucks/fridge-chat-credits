#!/usr/bin/env python3
"""
Fridge Chat Credits — standalone unique-chatter credits roll.

Adapters (Twitch / Kick / YouTube / Stream Core ingest) feed an in-process
bus. The roster keeps one row per (platform, username). An HTML overlay
renders a configurable end-credits marquee for XSplit / OBS.

Start-up order: load config/config.yaml (core/config.py), build ChatCredits
(roster + cast + shared AppState), start the enabled adapters, then serve the
FastAPI app from api/server.py with uvicorn on 127.0.0.1:3854 by default.
Env overrides: CREDITS_HOST, CREDITS_PORT, and CREDITS_DEMO=1 (seed fake
names and use a solid black stage for previews).
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

import uvicorn

# Make "core", "adapters" and "api" importable however the script is launched.
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.kick import KickAdapter
from adapters.stream_core import StreamCoreIngest
from adapters.twitch import TwitchAdapter
from adapters.youtube import YouTubeAdapter
from api.server import AppState, create_app, load_theme, roster_payload
from core.cast import CastBoard
from core.config import load_config
from core.event_bus import EventBus
from core.models import ChatEvent, ChatUser, Platform
from core.roster import Roster

log = logging.getLogger("main")


class ChatCredits:
    """Owns the bus, roster, cast board and adapters; AppState shares them with the API."""

    def __init__(self, config: dict):
        self.config = config
        self.bus = EventBus()
        # Bot accounts, plus (optionally) the streamer's own channel names, never get a row.
        # Placeholder names from the example config ("YOUR_..." / "your_...") are skipped.
        ignore = list(config.get("roster", {}).get("ignore_usernames") or [])
        if config.get("roster", {}).get("ignore_own_channel", True):
            kick_slug = (config.get("kick") or {}).get("channel_slug") or ""
            tw = (config.get("twitch") or {}).get("channel") or ""
            if kick_slug and not kick_slug.startswith("YOUR_"):
                ignore.append(kick_slug)
            if tw and not tw.startswith("your_"):
                ignore.append(tw)
        session = Path(config.get("app", {}).get("session_file") or "data/session.json")
        if not session.is_absolute():
            session = ROOT / session
        self.roster = Roster(
            path=session,
            ignore=ignore,
            min_len=int(config.get("roster", {}).get("min_message_length") or 1),
        )
        self.roster.load()
        self.state = AppState()
        self.state.config = config
        self.state.roster = self.roster
        self.state.root = ROOT
        self.state.bus = self.bus
        self.cast = CastBoard(ROOT, allow_alert_groups=True)
        self.cast.set_style((config.get("credits") or {}).get("style_id") or "names")
        self.state.cast = self.cast
        load_theme(self.state)
        self.state.theme["style_id"] = self.cast.style_id
        self.state.theme["style"] = self.cast.get_style().get("style") or "names"
        if os.environ.get("CREDITS_DEMO") == "1":
            # Preview pane is not a transparent compositor — use a solid stage.
            if (self.state.theme.get("background") or "transparent") == "transparent":
                self.state.theme["background"] = "#000"
        self.state.play["mode"] = self.state.theme.get("mode") or "loop"
        # The API's PUT /api/config calls this so ignore-list / look edits apply live.
        self.state.apply_config = self.apply_runtime_config
        self.adapters: dict = {}
        self.state.adapters = self.adapters
        self._save_task: asyncio.Task | None = None
        self._pending_broadcast = False

    async def start(self) -> None:
        """Hook up listeners, start enabled adapters and the periodic save/broadcast task."""
        self.bus.on_chat(self._on_chat)
        # Only flag here; _persist_loop sends at most one roster broadcast per tick.
        self.roster.on_change(self._mark_broadcast)

        twitch_cfg = self.config.get("twitch") or {}
        if twitch_cfg.get("enabled"):
            tw = TwitchAdapter(self.config, self.bus)
            await tw.start()
            self.adapters["twitch"] = tw

        kick_cfg = self.config.get("kick") or {}
        if kick_cfg.get("enabled"):
            kick = KickAdapter(self.config, self.bus)
            await kick.start()
            self.adapters["kick"] = kick

        yt_cfg = self.config.get("youtube") or {}
        if yt_cfg.get("enabled"):
            yt = YouTubeAdapter(self.config, self.bus)
            await yt.start()
            self.adapters["youtube"] = yt

        ingest_cfg = (self.config.get("ingest") or {}).get("stream_core") or {}
        if ingest_cfg.get("enabled"):
            # Both would read the same Kick chat, so every Kick message would arrive twice.
            if kick_cfg.get("enabled"):
                log.warning(
                    "Both Kick adapter and Stream Core ingest are on — "
                    "you will see duplicate Kick names. Disable one."
                )
            ingest = StreamCoreIngest(self.config, self.bus)
            await ingest.start()
            self.adapters["stream_core"] = ingest

        save_every = float(self.config.get("app", {}).get("save_every_sec") or 10)
        self._save_task = asyncio.create_task(self._persist_loop(save_every), name="persist")
        if os.environ.get("CREDITS_DEMO") == "1" and not self.roster.chatters:
            await self._seed_demo()
        log.info(
            "Chat Credits ready — %s unique so far, adapters=%s",
            len(self.roster.chatters),
            list(self.adapters.keys()) or "(none configured)",
        )

    async def stop(self) -> None:
        """Cancel the save loop, stop adapters and write the session one last time."""
        if self._save_task:
            self._save_task.cancel()
            try:
                await self._save_task
            except asyncio.CancelledError:
                pass
        for adapter in self.adapters.values():
            await adapter.stop()
        self.roster.save()
        log.info("Chat Credits stopped")

    def apply_runtime_config(self, config: dict) -> None:
        """Hot-apply ignore list / theme. Adapter toggles still need a restart."""
        self.config = config
        self.state.config = config
        # Same own-channel rule as __init__; keep the two copies in sync.
        roster_cfg = config.get("roster") or {}
        ignore = list(roster_cfg.get("ignore_usernames") or [])
        if roster_cfg.get("ignore_own_channel", True):
            kick_slug = (config.get("kick") or {}).get("channel_slug") or ""
            tw = (config.get("twitch") or {}).get("channel") or ""
            if kick_slug and not str(kick_slug).startswith("YOUR_"):
                ignore.append(kick_slug)
            if tw and not str(tw).startswith("your_"):
                ignore.append(tw)
        self.roster.ignore = {n.lower().strip() for n in ignore if n}
        self.roster.min_len = max(0, int(roster_cfg.get("min_message_length") or 1))
        if isinstance(config.get("credits"), dict):
            self.state.theme.update(config["credits"])

    def _mark_broadcast(self) -> None:
        self._pending_broadcast = True

    async def _on_chat(self, event: ChatEvent) -> None:
        """Bus handler: add the chatter to the roster and tag paid messages for the cast."""
        self.roster.ingest(event)
        if getattr(event, "is_paid", False) or getattr(event.user, "is_paid", False):
            self.cast.tag_alert("paid", event.platform.value, event.user.username)

    async def _seed_demo(self) -> None:
        """Preview-only names so the roll has something to crawl."""
        samples = [
            (Platform.TWITCH, "AriaVox", True),
            (Platform.TWITCH, "pixelranch", False),
            (Platform.KICK, "NeonHarbor", False),
            (Platform.KICK, "mod_maple", True),
            (Platform.YOUTUBE, "Lo-Fi Lynx", False),
            (Platform.TWITCH, "copperkettle", False),
            (Platform.KICK, "questinggnat", False),
            (Platform.YOUTUBE, "StudioMoth", False),
            (Platform.TWITCH, "emberwalk", False),
            (Platform.KICK, "saltandbit", False),
            (Platform.TWITCH, "nightorchard", False),
            (Platform.YOUTUBE, "viscounttea", False),
            (Platform.KICK, "bramblecast", False),
            (Platform.TWITCH, "softcheckpoint", False),
            (Platform.MANUAL, "the_crew", False),
            (Platform.TWITCH, "riverglass", False),
            (Platform.KICK, "hexlane", False),
            (Platform.YOUTUBE, "paperlantern", False),
            (Platform.TWITCH, "duskparcel", False),
            (Platform.KICK, "wildstatic", False),
            (Platform.TWITCH, "lowpolyfarm", False),
            (Platform.KICK, "coastalping", False),
            (Platform.YOUTUBE, "amberthread", False),
            (Platform.TWITCH, "silentcart", False),
            (Platform.KICK, "fogandfiber", False),
            (Platform.TWITCH, "rookandrelay", False),
            (Platform.YOUTUBE, "tinwhistle", False),
            (Platform.KICK, "copperline", False),
            (Platform.TWITCH, "moonwell", False),
            (Platform.KICK, "atlascrumb", False),
            (Platform.YOUTUBE, "firstlight", False),
            (Platform.TWITCH, "peatandpine", False),
            (Platform.KICK, "silverlatch", False),
            (Platform.TWITCH, "harborfinch", False),
            (Platform.YOUTUBE, "quiltedbyte", False),
            (Platform.KICK, "northkiln", False),
        ]
        for plat, name, is_mod in samples:
            name = name.strip()
            await self.bus.publish_chat(ChatEvent(
                platform=plat,
                user=ChatUser(
                    platform=plat,
                    id=name,
                    username=name,
                    display_name=name,
                    is_mod=is_mod,
                ),
                message="(demo)",
            ))
        log.info("Seeded %s demo chatters for preview", len(samples))

    async def _persist_loop(self, every: float) -> None:
        """Every ``every`` seconds (app.save_every_sec): save session.json if changed,
        then push the new roster to overlays over the WebSocket.

        While the list is frozen (Roll credits) no roster push is sent, so the roll
        does not reshuffle mid-crawl.
        """
        while True:
            await asyncio.sleep(every)
            try:
                self.roster.save_if_dirty()
            except Exception:
                log.exception("session save failed")
            if self._pending_broadcast and self.state.ws:
                self._pending_broadcast = False
                if not self.state.play.get("freeze"):
                    try:
                        await self.state.ws.broadcast(
                            {"type": "roster", "data": roster_payload(self.state)}
                        )
                    except Exception:
                        log.exception("roster broadcast failed")


async def _run() -> None:
    """Load config, set up logging, start the app and serve HTTP until stopped."""
    config = load_config(ROOT)
    level = str(config.get("app", {}).get("log_level") or "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s  %(message)s",
        datefmt="%H:%M:%S",
    )
    # httpx logs every request URL at INFO (YouTube polls every few seconds); keep it
    # to warnings so the console stays readable and no URL with a key is ever printed.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    app_core = ChatCredits(config)
    await app_core.start()

    # Env vars win over config.yaml so a launcher can move the app without editing YAML.
    host = os.environ.get("CREDITS_HOST") or config.get("app", {}).get("host") or "127.0.0.1"
    port = int(os.environ.get("CREDITS_PORT") or config.get("app", {}).get("port") or 3854)
    # bind_host lets LocalGuard accept the address we really listen on (CREDITS_HOST too).
    fastapi_app = create_app(app_core.state, bind_host=host)

    uv_config = uvicorn.Config(
        fastapi_app,
        host=host,
        port=port,
        log_level=level.lower(),
        lifespan="on",
    )
    server = uvicorn.Server(uv_config)

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    # Ctrl+C / SIGTERM: let uvicorn exit cleanly so the finally block saves the session.
    def _ask_stop(*_):
        stop.set()
        server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _ask_stop)
        except NotImplementedError:
            # Windows event loops do not support add_signal_handler; skip it there.
            pass

    log.info("HTTP on http://%s:%s  overlay /overlay/credits.html", host, port)
    try:
        await server.serve()
    finally:
        await app_core.stop()


def main() -> None:
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
