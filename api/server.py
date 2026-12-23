"""HTTP + WebSocket surface for the control desk and XSplit overlay.

create_app() builds the FastAPI app that main.py serves on 127.0.0.1:3854.
- /api/*          JSON routes used by overlay/control.html (the desk).
- /api/credits/*  aliases with the same contract as Stream Core's built-in credits,
                  so overlay/credits.js works against either app.
- /ws             pushes {"type": "theme" | "play" | "roster", "data": ...} to the
                  overlay and desk; clients may send "ping" and get {"type": "pong"}.
- /overlay/*      static files from overlay/; "/" is the desk, "/credits" the overlay.

The desk has no login, so every request first passes core/local_guard.py
(LocalGuardMiddleware, settings under ``app:``): the Host must be this machine and
a browser may only change things or open /ws from a loopback page. CORS answers
only loopback origins (any port, so Stream Core's pages on 3850 still work), so a
web page elsewhere cannot read /api/config (it holds the YouTube API key).
"""

from __future__ import annotations

import csv
import io
import json
import logging
from pathlib import Path
from typing import Any, Optional, Set

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from core.models import ChatEvent, ChatUser, Platform
from core.config import DEFAULTS, save_config as write_yaml_config, validate_config
from core.local_guard import LOOPBACK_ORIGIN_REGEX, LocalGuard, LocalGuardMiddleware
from core.credits_theme import LOOK_DEFAULTS

log = logging.getLogger("api.server")


class ConnectionManager:
    """Tracks open /ws clients and sends JSON to all of them."""

    def __init__(self):
        self.active: Set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.active.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.active.discard(ws)

    async def broadcast(self, data: dict) -> None:
        """Send ``data`` to every client; clients that fail are dropped."""
        dead = []
        for ws in list(self.active):
            try:
                await ws.send_json(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


class AppState:
    """Shared state between main.py and the routes (filled in by main.py).

    ``theme`` is the live look dict (credits_theme.LOOK_DEFAULTS + config ``credits:``
    + data/theme.json). ``play`` holds playback: playing, mode (loop/once/hold),
    freeze (roster frozen for "Roll credits"), frozen_roster (the frozen snapshot,
    never sent to clients), generation (bumped to make overlays restart the roll).
    """

    def __init__(self):
        self.config: dict = {}
        self.roster = None
        self.ws: Optional[ConnectionManager] = None
        self.root: Optional[Path] = None
        self.theme: dict = {}
        self.play: dict = {
            "playing": True,
            "mode": "loop",
            "freeze": False,
            "frozen_roster": None,
            "generation": 0,
        }
        self.adapters: dict = {}
        self.bus = None
        self.cast = None
        # Set by create_app: the LocalGuard in front of every route, and the host
        # uvicorn binds (PUT /api/config re-applies allow-lists with it).
        self.guard: Optional[LocalGuard] = None
        self.bind_host: Optional[str] = None


def _theme_path(state: AppState) -> Path:
    return state.root / "data" / "theme.json"


def load_theme(state: AppState) -> dict:
    """Build state.theme: look defaults, then config.yaml ``credits:``, then data/theme.json."""
    theme = dict(LOOK_DEFAULTS)
    theme.update(state.config.get("credits") or {})
    path = _theme_path(state)
    if path.exists():
        try:
            override = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(override, dict):
                theme.update(override)
        except Exception:
            log.exception("theme override unreadable")
    state.theme = theme
    return theme


def save_theme(state: AppState) -> None:
    """Write the whole live look to data/theme.json (keeps config.yaml and its comments untouched)."""
    path = _theme_path(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state.theme, indent=2), encoding="utf-8")


def roster_payload(state: AppState) -> dict:
    """The roster dict the overlay draws: the frozen copy while frozen, else a fresh
    snapshot sorted by the look's ``sort`` and decorated by the cast board."""
    sort = (state.theme or {}).get("sort") or "first_seen"
    if state.play.get("freeze") and state.play.get("frozen_roster"):
        snap = state.play["frozen_roster"]
    else:
        snap = state.roster.snapshot(sort=sort)
        if getattr(state, "cast", None):
            style = state.cast.get_style()
            snap["style"] = style.get("style") or "names"
            snap["style_id"] = state.cast.style_id
            snap = state.cast.decorate(snap, state.roster.started_at)
    return snap


def _guard_config(config: dict, bind_host: Optional[str]) -> dict:
    """The config LocalGuard reads, with ``app.host`` set to the address uvicorn really
    binds (main.py may take it from CREDITS_HOST instead of config.yaml)."""
    app_cfg = dict((config or {}).get("app") or {})
    if bind_host:
        app_cfg["host"] = bind_host
    return {"app": app_cfg}


def create_app(state: AppState, bind_host: Optional[str] = None) -> FastAPI:
    """Build the app. main.py passes ``bind_host`` = the host it hands uvicorn."""
    app = FastAPI(title="Fridge Chat Credits", version="1.0.0")
    # CORS: only our own loopback pages may read answers from another port/page.
    # Same regex as LocalGuard's Origin check, so the two always agree.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=LOOPBACK_ORIGIN_REGEX,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Added last = runs first: refuses foreign Host / Origin before CORS or any route.
    # Extra LAN names/origins: app.allowed_hosts / app.allowed_origins in config.yaml.
    guard = LocalGuard(_guard_config(state.config, bind_host), section="app")
    app.add_middleware(LocalGuardMiddleware, guard=guard)
    state.guard = guard
    state.bind_host = bind_host
    manager = ConnectionManager()
    state.ws = manager

    overlay_dir = Path(__file__).resolve().parent.parent / "overlay"

    # Overlay pages must never be cached, or XSplit/OBS keeps showing an old version.
    @app.middleware("http")
    async def no_cache_overlay(request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.endswith((".html", ".js", ".css")) or path in ("/", "/credits"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response

    @app.get("/api/health")
    async def health():
        return {
            "ok": True,
            "adapters": list(state.adapters.keys()),
            "count": len(state.roster.chatters) if state.roster else 0,
        }

    # ``play`` without the frozen roster copy (that is big and only used server-side).
    def _public_play():
        return {k: v for k, v in state.play.items() if k != "frozen_roster"}

    @app.get("/api/config")
    async def get_config():
        return {
            "config": state.config,
            "defaults": DEFAULTS,
            "note": "Saving platforms / ingest requires a restart of Chat Credits.",
        }

    # Desk "Config.yaml" save: writes this app's config/config.yaml and hot-applies
    # what it can via ChatCredits.apply_runtime_config (platform toggles need a restart).
    @app.put("/api/config")
    async def put_config(body: dict[str, Any]):
        incoming = body.get("config") if isinstance(body.get("config"), dict) else body
        if not isinstance(incoming, dict) or not incoming:
            return JSONResponse({"ok": False, "error": "config object required"}, status_code=400)
        # Check every known key's type/range BEFORE writing, so a bad save can't leave
        # a config.yaml that stops the app from starting (core/config.validate_config).
        problems = validate_config(incoming)
        if problems:
            return JSONResponse(
                {"ok": False, "error": "Not saved: " + "; ".join(problems), "problems": problems},
                status_code=400,
            )
        # The YAML is written whole, so a save without ``credits`` would drop the look.
        # Keep current look if the editor didn't send credits
        if "credits" not in incoming and state.theme:
            incoming = dict(incoming)
            incoming["credits"] = dict(state.theme)
        path = write_yaml_config(state.root, incoming)
        state.config = incoming
        apply = getattr(state, "apply_config", None)
        if callable(apply):
            apply(incoming)
        # New app.allowed_hosts / allowed_origins apply at once; the bind host itself
        # only changes on restart, so the guard keeps the one uvicorn really uses.
        if state.guard is not None:
            state.guard.configure(_guard_config(incoming, state.bind_host or "127.0.0.1"))
        return {
            "ok": True,
            "path": str(path),
            "message": "Saved. Restart Chat Credits if you changed Twitch / Kick / YouTube / ingest.",
        }

    @app.get("/api/roster")
    async def get_roster():
        return roster_payload(state)

    @app.get("/api/roster.csv")
    async def roster_csv():
        snap = roster_payload(state)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["platform", "username", "display_name", "messages", "first_seen", "mod"])
        for c in snap.get("chatters") or []:
            writer.writerow([
                c.get("platform"),
                c.get("username"),
                c.get("display_name"),
                c.get("messages"),
                c.get("first_seen"),
                int(bool(c.get("is_mod"))),
            ])
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=chatters.csv"},
        )

    # Desk "Reset session": empties the roster, unfreezes, and tells every overlay.
    @app.post("/api/session/reset")
    async def reset_session():
        state.roster.reset()
        state.play["frozen_roster"] = None
        state.play["freeze"] = False
        snap = roster_payload(state)
        await manager.broadcast({"type": "roster", "data": snap})
        await manager.broadcast({"type": "play", "data": state.play})
        return {"ok": True, "count": 0}

    @app.get("/api/theme")
    async def get_theme():
        return state.theme

    # Live look edits from the desk style editor; merged into state.theme and broadcast.
    # Values are stored as sent (core/look.py's sanitizer is not applied here).
    @app.put("/api/theme")
    async def put_theme(body: dict[str, Any]):
        # persist=false lets the editor preview a look live without saving it.
        persist = bool(body.pop("persist", True))
        body.pop("persist", None)
        if "style_id" in body and state.cast:
            sid = state.cast.set_style(str(body.get("style_id") or "names"))
            body["style_id"] = sid
            body["style"] = state.cast.get_style().get("style") or "names"
        state.theme.update(body)
        if persist:
            save_theme(state)
        await manager.broadcast({"type": "theme", "data": state.theme})
        return state.theme

    @app.get("/api/play")
    async def get_play():
        out = dict(state.play)
        out.pop("frozen_roster", None)
        return out

    # Playback controls. Body keys (all optional): playing, mode, freeze, restart.
    # freeze=true snapshots the roster now ("Roll credits"); false goes back to live.
    @app.post("/api/play")
    async def set_play(body: dict[str, Any]):
        if "playing" in body:
            state.play["playing"] = bool(body["playing"])
        if "mode" in body and body["mode"] in ("loop", "once", "hold"):
            state.play["mode"] = body["mode"]
            state.theme["mode"] = body["mode"]
        if "freeze" in body:
            freeze = bool(body["freeze"])
            state.play["freeze"] = freeze
            if freeze:
                state.play["frozen_roster"] = roster_payload(state)
            else:
                state.play["frozen_roster"] = None
        # Overlays restart the roll from the bottom when ``generation`` changes.
        if body.get("restart"):
            state.play["generation"] = int(state.play.get("generation") or 0) + 1
        public = {k: v for k, v in state.play.items() if k != "frozen_roster"}
        await manager.broadcast({"type": "play", "data": public})
        await manager.broadcast({"type": "roster", "data": roster_payload(state)})
        return public

    @app.post("/api/seed")
    async def seed(body: dict[str, Any]):
        """Add a test chatter without a live platform.

        Body: {username or display_name, platform? (default manual), is_mod?, message?}.
        """
        if not state.bus:
            return JSONResponse({"ok": False, "error": "bus not ready"}, status_code=503)
        name = (body.get("username") or body.get("display_name") or "").strip()
        if not name:
            return JSONResponse({"ok": False, "error": "username required"}, status_code=400)
        plat_raw = (body.get("platform") or "manual").lower()
        try:
            plat = Platform(plat_raw)
        except ValueError:
            plat = Platform.MANUAL
        user = ChatUser(
            platform=plat,
            id=name,
            username=name,
            display_name=body.get("display_name") or name,
            is_mod=bool(body.get("is_mod")),
        )
        await state.bus.publish_chat(ChatEvent(
            platform=plat,
            user=user,
            message=body.get("message") or "(seed)",
        ))
        return {"ok": True, "count": len(state.roster.chatters)}

    # Cast styles (config/cast/*.json), the active one, and pinned jobs for the desk.
    @app.get("/api/cast")
    async def get_cast():
        board = state.cast
        if not board:
            return {"styles": [], "style_id": "names", "overrides": []}
        return {
            "styles": board.list_styles(),
            "style_id": board.style_id,
            "style": board.get_style(),
            "overrides": list(board.overrides.values()),
            "job_max": 50,
        }

    @app.put("/api/cast/style")
    async def put_cast_style(body: dict[str, Any]):
        board = state.cast
        if not board:
            return JSONResponse({"ok": False}, status_code=503)
        sid = board.set_style(str(body.get("style_id") or body.get("id") or "names"))
        state.theme["style_id"] = sid
        state.theme["style"] = board.get_style().get("style") or "names"
        save_theme(state)
        snap = roster_payload(state)
        await manager.broadcast({"type": "theme", "data": state.theme})
        await manager.broadcast({"type": "roster", "data": snap})
        return {"ok": True, "style_id": sid, "style": board.get_style()}

    # Save a movie style posted by the desk's cast editor (see CastBoard.save_style).
    @app.put("/api/cast/file")
    async def put_cast_file(body: dict[str, Any]):
        board = state.cast
        if not board:
            return JSONResponse({"ok": False}, status_code=503)
        try:
            saved = board.save_style(body)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        return {"ok": True, "style": saved, "styles": board.list_styles()}

    # Pin a job title to a chatter. Body: {username, platform (default twitch), job};
    # job "clear" or clear=true removes the pin.
    @app.post("/api/cast/pin")
    async def pin_cast(body: dict[str, Any]):
        board = state.cast
        if not board:
            return JSONResponse({"ok": False}, status_code=503)
        name = (body.get("username") or "").strip().lstrip("@")
        plat = (body.get("platform") or "twitch").lower()
        job = body.get("job") or ""
        if (body.get("clear") or str(job).lower() == "clear"):
            board.unpin(plat, name)
        else:
            try:
                board.pin(plat, name, job, set_by="desk")
            except ValueError as e:
                return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        snap = roster_payload(state)
        await manager.broadcast({"type": "roster", "data": snap})
        return {"ok": True, "overrides": list(board.overrides.values())}

    # New clients get theme, play and roster at once, then only pushes after that.
    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        await manager.connect(ws)
        try:
            await ws.send_json({"type": "theme", "data": state.theme})
            public = {k: v for k, v in state.play.items() if k != "frozen_roster"}
            await ws.send_json({"type": "play", "data": public})
            await ws.send_json({"type": "roster", "data": roster_payload(state)})
            while True:
                data = await ws.receive_text()
                if data == "ping":
                    await ws.send_json({"type": "pong"})
        except WebSocketDisconnect:
            manager.disconnect(ws)
        except Exception:
            manager.disconnect(ws)

    # Canonical overlay paths (same contract as Stream Core's built-in credits)
    @app.get("/api/credits/theme")
    async def credits_theme():
        return state.theme

    @app.put("/api/credits/theme")
    async def credits_put_theme(body: dict[str, Any]):
        return await put_theme(body)

    @app.get("/api/credits/roster")
    async def credits_roster():
        return roster_payload(state)

    @app.get("/api/credits/play")
    async def credits_play():
        return _public_play()

    @app.post("/api/credits/play")
    async def credits_set_play(body: dict[str, Any]):
        return await set_play(body)

    @app.post("/api/credits/session/reset")
    async def credits_reset():
        return await reset_session()

    @app.post("/api/credits/seed")
    async def credits_seed(body: dict[str, Any]):
        return await seed(body)

    if overlay_dir.is_dir():
        app.mount("/overlay", StaticFiles(directory=str(overlay_dir), html=True), name="overlay")

        @app.get("/", response_class=HTMLResponse)
        async def root():
            path = overlay_dir / "control.html"
            if path.exists():
                return path.read_text(encoding="utf-8")
            return "<h1>Fridge Chat Credits</h1>"

        @app.get("/credits", response_class=HTMLResponse)
        async def credits_alias():
            path = overlay_dir / "credits.html"
            return path.read_text(encoding="utf-8") if path.exists() else "missing"

    return app
