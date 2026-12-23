# Fridge Chat Credits

Standalone, low-overhead credits roll for stream chat.

It listens to the platforms you enable, keeps **one unique row per chatter per platform**, and drives a movie-style scrolling overlay you drop into XSplit (or OBS) as a Webpage source.

Nothing here talks to Minecraft, Factorio, or Stream Core unless you opt in. The process is one Python asyncio loop + a tiny JSON session file.

```
Twitch IRC ─┐
Kick Pusher─┤
YouTube API─┼─► EventBus ─► Roster (unique names) ─► /overlay/credits.html
Core ingest─┘                                      ─► / control desk
```

## Why it stays light

- No browser inside the app. XSplit already renders the Webpage source.
- No SQLite, no points, no command router, no viewer polling.
- Twitch is anonymous IRC (`justinfan`) — no OAuth token.
- Kick is the same public Pusher socket Stream Core uses, without the metrics loop.
- YouTube and Stream Core ingest are off unless you turn them on.
- Session is a JSON file rewritten every few seconds only when the list changed.

Typical idle cost is a few tens of MB of RAM for the Python process.

## Quick start (Windows)

From the **workshop root**:

1. Double-click **`install.bat`** once.
2. Edit `config/config.yaml` — enable Twitch / Kick / YouTube / ingest.
3. Double-click **`start.bat`**.

Inside this folder the same scripts are `install.bat` and `start.bat`.

```bash
cd fridge-chat-credits
python -m venv .venv
# Windows: .venv\Scripts\activate
.venv\Scripts\activate
pip install -r requirements.txt

# edit config/config.yaml — enable twitch / kick / youtube / ingest
python main.py
```

### URLs

| Page | URL | Use |
|------|-----|-----|
| Control desk | http://127.0.0.1:3854/ | Counts, look editor, freeze/roll/reset, **config editor** |
| Credits overlay | http://127.0.0.1:3854/overlay/credits.html | XSplit / OBS Webpage source |
| Same overlay | http://127.0.0.1:3854/credits | Alias |
| CSV export | http://127.0.0.1:3854/api/roster.csv | Backup of the list |

The control desk **Config.yaml** section writes this app’s own `config/config.yaml` (Twitch / Kick / YouTube / Stream Core ingest / ignore list). That file is **not** Stream Core’s config. Platform toggles need a restart; look and ignore-list changes apply immediately.

If you already run Stream Core, you can skip this standalone app and use **Admin → Credits** there instead (same overlay, Core’s chat adapters, no second process).

Use a **transparent** Webpage source, full canvas or a centered column.

The overlay crawls with a pixel `requestAnimationFrame` loop (not CSS
`@keyframes`). CEF in XSplit/OBS was dropping the CSS animation: an inline
`animation: none` reset was overriding `animation-name`, and `translateY(100%)`
is a percentage of the *reel*, not the viewport, so the roll never actually
moved. Speed is `credits.speed_px_per_sec` in real pixels.

**Roll credits** freezes the unique list and restarts the crawl from below the
frame. New chatters in live mode are appended without jumping the roll back to
the top.

## Config (`config/config.yaml`)

Copy from `config.example.yaml` if you want a clean slate.

### Platforms (all optional, all off until enabled)

**Twitch** — read-only IRC, no login:

```yaml
twitch:
  enabled: true
  channel: "your_channel"
```

**Kick** — public chat socket:

```yaml
kick:
  enabled: true
  channel_slug: "your_slug"
  # chatroom_id: 12345678    # only if the API lookup 403s
```

**YouTube** — Data API poller (heavier, needs a key + the live video id):

```yaml
youtube:
  enabled: true
  api_key: "AIza..."
  video_id: "xxxxxxxxxxx"
```

**Stream Core ingest** — reuse chat Core is already reading so you do not open a second Kick socket:

```yaml
ingest:
  stream_core:
    enabled: true
    ws_url: "ws://127.0.0.1:3850/ws"
```

Do not enable both `kick.enabled` and Stream Core ingest unless you want Kick names twice.

### Roster filters

```yaml
roster:
  ignore_own_channel: true
  min_message_length: 1
  ignore_usernames:
    - nightbot
    - streamelements
```

Identity is `(platform, username)`. The same person on Twitch and Kick appears twice, which is intentional — the overlay can show which platform they spoke on.

### Credits look

Everything under `credits:` is live-editable from the control desk (saved to `data/theme.json` so your YAML comments stay intact). The desk now has a **tabbed style editor** (Motion / Copy / Type / Color / Layout / List) with presets and live preview.

Full key list and motion ids: [overlay/CREDITS.md](overlay/CREDITS.md).

Useful keys:

| Key | Meaning |
|-----|---------|
| `title` / `subtitle` / `footer` | Header and closer lines |
| `motion` | `crawl` · `crawl-down` · `starwars` · `cards` · `fade` · `slides` · `ticker` · `typewriter` |
| `section_label` | Label above the mixed name grid |
| `group_by_platform` | Split Twitch / Kick / YouTube blocks |
| `sort` | `first_seen` · `name` · `messages` · `last_seen` |
| `columns` | 1–4 |
| `speed_px_per_sec` | Crawl / ticker speed |
| `mode` | `loop` · `once` · `hold` |
| `show_platform` | Colored dots next to names |
| `highlight_mods` | Gold names for mods / broadcaster |
| `custom_font_url` | Optional stylesheet URL for a webfont |
| `background` | `transparent` for overlay; `#000` to preview |

Query-string overrides work on the overlay without touching config, e.g.

`http://127.0.0.1:3854/overlay/credits.html?columns=1&speed_px_per_sec=28&title=THE%20CREW`

## Control desk

- **Roll credits (freeze list)** — snapshot the current names so a late chatter does not reshuffle mid-roll.
- **Live list** — overlay grows as new unique people speak.
- **Loop / Play once / Hold still** — playback mode.
- **Reset session** — empty the unique list (also wipes `data/session.json`).
- **Save look** — persist colors, type, motion, and layout from the style editor.
- **Add** — seed a test name so you can preview the roll offline.

## Adding another platform later

1. Subclass `adapters.base.BaseAdapter`.
2. Normalize each message into `ChatEvent` / `ChatUser` (`core/models.py`).
3. `await self._emit(event)`.
4. Register it in `main.py` behind a config flag.

The roster, overlay, and control desk do not change.

## Ports

| App | Port |
|-----|------|
| Stream Core | 3850 |
| Reactive Image | 3851 |
| This app | **3854** |

Bound to `127.0.0.1` by default.

The control desk has no login, so the app only takes changes from pages on this PC:
a web page from anywhere else (even one open in your own browser) gets "403" and
cannot read your config, which holds the YouTube API key. If you deliberately open
the desk from another device, add its address under `app.allowed_hosts` /
`app.allowed_origins` (see `config/config.example.yaml`).

The desk's **Config** save checks every value first and shows what is wrong instead
of writing a `config.yaml` that would stop the app from starting.

If you start Chat Credits before going live, Kick and YouTube keep looking for the
chat (every 30 s, slowing to every 5 min) and join once it is there; no restart needed.

## Layout

```
fridge-chat-credits/
├── main.py
├── requirements.txt
├── start.bat
├── config/config.yaml
├── core/          models, bus, roster, config
├── adapters/      twitch, kick, youtube, stream_core
├── api/server.py
├── overlay/       credits.html + control.html
├── tests/         python -m pytest (no network, never touches your config.yaml)
└── data/          session.json + theme.json (created at runtime)
```

## Where this came from

This repo is the home of standalone Chat Credits again (2026-10-09). Until then the maintained copy lived in [flavr-leftovers](https://github.com/sensokasucks/flavr-leftovers) as `fridge-chat-credits/`; this version brings that copy over. Stream Core has its own built-in credits, so you only need this app if you don't run Core.

## License

Copyright (C) 2026 Sensoka (sensokasucks).

This project is free software under the [GNU General Public License v3.0](LICENSE) (GPL-3.0). You can use it for free, including on monetized streams and other commercial use, change it, and share it. If you pass it on to anyone, changed or not, free or paid, you must give them the full source code under the same GPL-3.0 terms.

Python packages installed from `requirements.txt` are not included in this repository and keep their own licenses.
