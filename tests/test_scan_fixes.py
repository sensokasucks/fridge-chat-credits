"""Tests for the 2026-12-18 scan fixes (no network, no real config.yaml).

- The control API only answers this machine's own pages (LocalGuard + CORS in
  api/server.py create_app).
- PUT /api/config refuses bad values before writing (core/config.validate_config).
- The YouTube API key is sent in a header and never logged (adapters/youtube.py).
- Kick / YouTube keep retrying their first lookup instead of giving up.
- Twitch reconnects when the connection goes silent (adapters/twitch.py).
- The ignore list matches names in any letter case (core/roster.py).
"""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from api.server import AppState, create_app, load_theme
from core.config import DEFAULTS, _deep_merge, validate_config
from core.event_bus import EventBus
from core.models import ChatEvent, ChatUser, Platform
from core.roster import Roster

LOCAL = "http://127.0.0.1:3854"
EVIL = "https://evil.example"


@pytest.fixture
def app_state(tmp_path):
    """A ChatCredits-like AppState rooted in a temp folder (config.yaml lands there)."""
    state = AppState()
    state.config = _deep_merge(DEFAULTS, {"youtube": {"api_key": "SECRET-KEY"}})
    state.root = tmp_path
    state.roster = Roster(path=tmp_path / "data" / "session.json", ignore=[])
    state.bus = EventBus()
    load_theme(state)
    return state


@pytest.fixture
def client(app_state):
    app = create_app(app_state, bind_host="127.0.0.1")
    return TestClient(app, base_url=LOCAL)


# --- LocalGuard + CORS --------------------------------------------------------

def test_own_desk_can_read_and_save(client, app_state):
    r = client.get("/api/config")
    assert r.status_code == 200
    r = client.put("/api/config", json={"config": dict(app_state.config)},
                   headers={"Origin": LOCAL})
    assert r.status_code == 200 and r.json()["ok"]


def test_foreign_page_cannot_change_anything(client):
    for method, path, body in [
        ("PUT", "/api/config", {"config": {"app": {"port": 3854}}}),
        ("POST", "/api/seed", {"username": "fake"}),
        ("PUT", "/api/theme", {"title": "pwned"}),
        ("POST", "/api/session/reset", {}),
    ]:
        r = client.request(method, path, json=body, headers={"Origin": EVIL})
        assert r.status_code == 403, (method, path)


def test_foreign_page_cannot_read_config(client):
    """No Access-Control-Allow-Origin for a foreign page, so its browser hides the answer."""
    r = client.get("/api/config", headers={"Origin": EVIL})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}
    r = client.get("/api/config", headers={"Origin": "http://127.0.0.1:3850"})
    assert r.headers.get("access-control-allow-origin") == "http://127.0.0.1:3850"


def test_dns_rebinding_host_refused(client):
    r = client.get("/api/config", headers={"Host": "evil.example:3854"})
    assert r.status_code == 403


def test_foreign_websocket_refused(client):
    # The test client's websocket ignores base_url, so give the Host a real browser sends.
    host = {"Host": "127.0.0.1:3854"}
    with client.websocket_connect("/ws", headers={**host, "Origin": LOCAL}) as ws:
        assert ws.receive_json()["type"] == "theme"
    with pytest.raises(Exception):
        with client.websocket_connect("/ws", headers={**host, "Origin": EVIL}) as ws:
            ws.receive_json()


def test_bind_host_from_env_is_allowed(app_state):
    """CREDITS_HOST=192.168.1.5 (main.py bind_host) must still let that address in."""
    app = create_app(app_state, bind_host="192.168.1.5")
    c = TestClient(app, base_url="http://192.168.1.5:3854")
    assert c.get("/api/health").status_code == 200


# --- Config checked before writing ---------------------------------------------

def test_defaults_are_valid():
    assert validate_config(DEFAULTS) == []


@pytest.mark.parametrize("bad", [
    {"app": {"port": "abc"}},
    {"app": {"port": 70000}},
    {"app": {"port": True}},
    {"app": {"save_every_sec": 0}},
    {"app": {"log_level": "LOUD"}},
    {"twitch": "on"},
    {"twitch": {"enabled": "yes"}},
    {"kick": {"chatroom_id": "12.5"}},
    {"roster": {"ignore_usernames": [1, 2]}},
    {"ingest": {"stream_core": {"ws_url": "http://127.0.0.1:3850/ws"}}},
])
def test_bad_values_refused(bad):
    assert validate_config(_deep_merge(DEFAULTS, bad))


def test_quoted_numbers_from_hand_edited_yaml_pass():
    assert validate_config(_deep_merge(DEFAULTS, {"app": {"port": "3854"}, "kick": {"chatroom_id": "123"}})) == []


def test_bad_config_is_not_written(client, app_state):
    path = app_state.root / "config" / "config.yaml"
    r = client.put("/api/config", json={"config": {"app": {"port": "nope"}}},
                   headers={"Origin": LOCAL})
    assert r.status_code == 400
    assert not r.json()["ok"] and "app.port" in r.json()["error"]
    assert not path.exists()


# --- YouTube key never in a URL or a log line ----------------------------------

def test_youtube_key_in_header_not_url(caplog):
    from adapters import youtube

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(500, request=request)

    cfg = _deep_merge(DEFAULTS, {"youtube": {"api_key": "SECRET-KEY", "video_id": "vid"}})
    yt = youtube.YouTubeAdapter(cfg, EventBus())
    yt.live_chat_id = "chat"

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                     headers={"X-goog-api-key": yt.api_key}) as c:
            with pytest.raises(httpx.HTTPStatusError) as err:
                await yt._poll_official(c)
            return err.value

    with caplog.at_level(logging.DEBUG):
        err = asyncio.run(run())
        logging.getLogger("adapters.youtube").warning("poll error: %s", youtube._safe_error(err))
    assert seen and "SECRET-KEY" not in str(seen[0].url)
    assert seen[0].headers["x-goog-api-key"] == "SECRET-KEY"
    assert "SECRET-KEY" not in caplog.text
    assert youtube._safe_error(err) == "HTTP 500"


def test_youtube_waits_for_stream_instead_of_giving_up(monkeypatch):
    """Not live at start: the lookup is tried again, then polling begins."""
    from adapters import youtube

    monkeypatch.setattr(youtube, "RETRY_FIRST_SEC", 0.01)
    cfg = _deep_merge(DEFAULTS, {"youtube": {"api_key": "K", "video_id": "vid", "mode": "official"}})
    yt = youtube.YouTubeAdapter(cfg, EventBus())
    calls = {"lookup": 0, "poll": 0}

    async def fake_resolve(client):
        calls["lookup"] += 1
        return "" if calls["lookup"] < 3 else "chat-id"

    async def fake_poll(client):
        calls["poll"] += 1
        yt._running = False
        return 2.0

    monkeypatch.setattr(yt, "_resolve_chat_id", fake_resolve)
    monkeypatch.setattr(yt, "_poll_official", fake_poll)

    async def run():
        yt._running = True
        await asyncio.wait_for(yt._loop_official(), timeout=5)

    asyncio.run(run())
    assert calls == {"lookup": 3, "poll": 1}


# --- Kick keeps trying its chatroom lookup ---------------------------------------

def test_kick_retries_chatroom_lookup(monkeypatch):
    from adapters import kick

    monkeypatch.setattr(kick, "LOOKUP_RETRY_FIRST_SEC", 0.01)
    cfg = _deep_merge(DEFAULTS, {"kick": {"enabled": True, "channel_slug": "someone"}})
    k = kick.KickAdapter(cfg, EventBus())
    tries = []

    async def fake_resolve(slug):
        tries.append(slug)
        return None if len(tries) < 3 else 4242

    monkeypatch.setattr(k, "_resolve_chatroom_id", fake_resolve)

    async def run():
        k._running = True
        return await asyncio.wait_for(k._wait_for_chatroom(), timeout=5)

    assert asyncio.run(run()) is True
    assert k.chatroom_id == 4242 and len(tries) == 3


# --- Twitch reconnects on a silent connection ------------------------------------

def test_twitch_reconnects_when_silent(monkeypatch):
    from adapters import twitch

    monkeypatch.setattr(twitch, "IDLE_PING_SEC", 0.05)
    monkeypatch.setattr(twitch, "PONG_WAIT_SEC", 0.05)
    connects = []

    class SilentReader:
        async def read(self, n):
            await asyncio.sleep(3600)

    class Writer:
        def __init__(self):
            self.sent = b""
            self.closed = False

        def write(self, data):
            self.sent += data

        async def drain(self):
            pass

        def close(self):
            self.closed = True

    async def fake_open(host, port, ssl=None):
        w = Writer()
        connects.append((port, ssl, w))
        if len(connects) >= 2:
            ad._running = False
        return SilentReader(), w

    monkeypatch.setattr(twitch.asyncio, "open_connection", fake_open)
    cfg = _deep_merge(DEFAULTS, {"twitch": {"enabled": True, "channel": "someone"}})
    ad = twitch.TwitchAdapter(cfg, EventBus())

    async def run():
        ad._running = True
        task = asyncio.create_task(ad._loop())
        # backoff before the 2nd connect is 3 s; stop() ends the wait early.
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(connects) >= 1 and connects[0][2].closed:
                break
        await ad.stop()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(run())
    port, ssl, first = connects[0]
    assert port == 6697 and ssl is True
    assert b"PING :keepalive" in first.sent
    assert first.closed


# --- Ignore list is case-insensitive ---------------------------------------------

def test_ignore_list_any_case(tmp_path):
    r = Roster(path=tmp_path / "s.json", ignore=["nightbot"])
    ev = ChatEvent(platform=Platform.KICK,
                   user=ChatUser(platform=Platform.KICK, id="1", username="NightBot", display_name="NightBot"),
                   message="hello")
    assert r.ingest(ev) is None and not r.chatters
