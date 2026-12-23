"""Twitch chat over anonymous IRC. No OAuth needed for read-only listen.

Logs in as a random ``justinfanNNNNN`` nick (Twitch's anonymous read-only
login), joins ``twitch.channel`` from config.yaml and emits one ChatEvent per
PRIVMSG. Reconnects with a growing back-off (3 s up to 30 s).

Dead connections: a socket can die without closing (Wi-Fi drop, router reboot),
and then read() would wait forever with chat silently gone. So when nothing has
arrived for IDLE_PING_SEC we send our own PING; if still nothing comes back within
PONG_WAIT_SEC the connection is treated as dead and we reconnect. Twitch itself
PINGs about every 5 minutes, and a busy chat keeps the line alive anyway.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from typing import Optional

from adapters.base import BaseAdapter
from core.models import ChatEvent, ChatUser, Platform

log = logging.getLogger("adapters.twitch")

# Twitch IRC over TLS (6697), so the connection cannot be read or altered on the way.
HOST = "irc.chat.twitch.tv"
PORT = 6697

# Seconds of silence before we PING Twitch, then seconds to wait for any answer
# before reconnecting (see the module docstring).
IDLE_PING_SEC = 60.0
PONG_WAIT_SEC = 30.0

# One chat line: optional "@tags " prefix, sender nick, channel, message text.
PRIVMSG_RE = re.compile(
    r"^(?:@(?P<tags>[^ ]+) )?:(?P<nick>[^!]+)![^ ]+ PRIVMSG #(?P<chan>[^ ]+) :(?P<msg>.*)$"
)


def _parse_tags(raw: str) -> dict[str, str]:
    """Parse IRCv3 tags ("a=1;b=2") into a dict; ``\\s`` in values means a space."""
    out: dict[str, str] = {}
    if not raw:
        return out
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v.replace("\\s", " ")
        else:
            out[part] = ""
    return out


class TwitchAdapter(BaseAdapter):
    """Listens to one Twitch channel's chat. Enabled by ``twitch.enabled``."""

    platform = Platform.TWITCH

    def __init__(self, config: dict, bus):
        super().__init__(config, bus)
        cfg = config.get("twitch", {})
        self.channel = (cfg.get("channel") or "").strip().lstrip("#").lower()
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._writer: Optional[asyncio.StreamWriter] = None

    async def start(self) -> None:
        if not self.channel or self.channel.startswith("your_"):
            log.warning("Twitch channel not set — adapter off")
            return
        self._running = True
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="twitch-irc")
        log.info("Twitch IRC listening on #%s", self.channel)

    async def stop(self) -> None:
        self._running = False
        self._stop.set()
        if self._writer:
            try:
                self._writer.close()
            except Exception:
                pass
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        # Seconds to wait before reconnecting; reset after a good connect.
        backoff = 3.0
        nick = f"justinfan{random.randint(10000, 99999)}"
        while self._running:
            writer = None
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(HOST, PORT, ssl=True), timeout=20.0
                )
                self._writer = writer
                writer.write(
                    (
                        # Ask for tags so we get display-name, badges, color, bits.
                        "CAP REQ :twitch.tv/tags twitch.tv/commands\r\n"
                        f"NICK {nick}\r\n"
                        f"JOIN #{self.channel}\r\n"
                    ).encode("utf-8")
                )
                await writer.drain()
                log.info("Twitch IRC connected as %s", nick)
                backoff = 3.0
                # Raw bytes until a full line arrives, so a letter split across two
                # reads (emoji, accents) is not mangled by decoding half of it.
                buf = b""
                pinged = False  # True while our own keep-alive PING is unanswered
                while self._running:
                    try:
                        data = await asyncio.wait_for(
                            reader.read(4096),
                            timeout=PONG_WAIT_SEC if pinged else IDLE_PING_SEC,
                        )
                    except asyncio.TimeoutError:
                        if pinged:
                            log.warning("Twitch IRC went silent - reconnecting")
                            break
                        writer.write(b"PING :keepalive\r\n")
                        await writer.drain()
                        pinged = True
                        continue
                    if not data:
                        break
                    # Anything at all (chat, PONG, PING) proves the line is alive.
                    pinged = False
                    buf += data
                    while b"\r\n" in buf:
                        raw_line, buf = buf.split(b"\r\n", 1)
                        await self._on_line(writer, raw_line.decode("utf-8", "ignore"))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("Twitch IRC error: %s — retry in %.1fs", e, backoff)
            finally:
                # Close this connection before making a new one, so sockets don't pile up.
                if writer is not None:
                    try:
                        writer.close()
                    except Exception:
                        pass
                    self._writer = None
            if not self._running:
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                break
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 1.5, 30.0)

    async def _on_line(self, writer: asyncio.StreamWriter, line: str) -> None:
        """Answer server PINGs (or Twitch drops us) and turn PRIVMSG lines into ChatEvents."""
        if not line:
            return
        if line.startswith("PING"):
            # Echo the server's payload back ("PING :tmi.twitch.tv" -> "PONG :tmi.twitch.tv").
            payload = line[4:].strip() or ":tmi.twitch.tv"
            writer.write(f"PONG {payload}\r\n".encode("utf-8"))
            await writer.drain()
            return
        m = PRIVMSG_RE.match(line)
        if not m:
            return
        tags = _parse_tags(m.group("tags") or "")
        nick = m.group("nick")
        msg = m.group("msg") or ""
        display = tags.get("display-name") or nick
        badges = (tags.get("badges") or "").split(",")
        badge_names = [b.split("/")[0] for b in badges if b]
        user = ChatUser(
            platform=Platform.TWITCH,
            id=tags.get("user-id") or nick,
            username=nick,
            display_name=display,
            # The broadcaster counts as a mod so highlight_mods gilds them too.
            is_mod=tags.get("mod") == "1" or "moderator" in badge_names or "broadcaster" in badge_names,
            is_vip="vip" in badge_names,
            is_subscriber=tags.get("subscriber") == "1" or "subscriber" in badge_names,
            # A "bits" tag means the message was a cheer.
            is_paid=bool(tags.get("bits")),
            badges=badge_names,
            color=tags.get("color") or None,
        )
        await self._emit(ChatEvent(
            platform=Platform.TWITCH,
            user=user,
            message=msg,
            message_id=tags.get("id"),
            is_paid=bool(tags.get("bits")),
        ))
