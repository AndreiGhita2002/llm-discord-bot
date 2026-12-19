"""
YouTube audio playback in Discord voice channels.

Commands are plain text messages matched by regex, NOT Discord's slash-command API (the bot
runs on a bare `discord.Client`). They're prefixed with `!` rather than `/` so typing one
doesn't trigger Discord's native slash-command autocomplete popup:

    !play <search terms | url>   play (or queue) it - in the bot's channel, else the caller's
                                 (`!p` for short; a playlist link queues the whole playlist;
                                 a Spotify track/album/playlist link is matched on YouTube)
    !search <search terms>       show the top YouTube results with buttons to pick one
    !skip                        skip the current track (`!s` for short)
    !stop                        clear the queue and stop playing (stay connected)
    !leave                       stop and disconnect
    !queue [page]                show what's lined up, a page at a time (with ◀ ▶ buttons)
    !remove <n> [n...]           remove queued tracks (numbers/ranges as !queue shows them)
    !np                          show the current track (also !nowplaying, !wp, !whatsplaying)
    !pause  !resume
    !timestamp <time>            jump to a point in the current track (1:23, 90, 1m30s)
    !move <from> [to]            reorder the queue (positions as !queue shows them; to = 1 if omitted)

Audio is streamed, never downloaded: yt-dlp resolves a direct media URL and ffmpeg pipes it
into Discord. yt-dlp does blocking network I/O, so every resolve runs through
`asyncio.to_thread` with a timeout - a stalled YouTube request must never freeze the event
loop (the bot has been bitten by exactly that before, see the web tools in tools.py).

State is per-guild (`GuildPlayer`): a queue plus one background task that plays tracks in
order and disconnects after `idle_timeout` seconds with nothing to play.

Requirements: `yt-dlp` + `PyNaCl` + `davey` (pip, see pyproject) and `ffmpeg` + `libopus` (system).
Each is checked at startup and again per command, so a missing piece degrades to a clear
message in chat instead of a traceback.
"""

import asyncio
import logging
import random
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import quote_plus

import discord

import spotify

log = logging.getLogger("kronk")

try:  # optional dependency: without it the feature reports itself unavailable
    import yt_dlp
except ImportError:  # pragma: no cover - depends on the install
    yt_dlp = None

try:  # discord.py needs PyNaCl to encrypt the voice stream
    import nacl  # noqa: F401
    _HAS_NACL = True
except ImportError:  # pragma: no cover
    _HAS_NACL = False

try:  # DAVE = Discord's end-to-end voice encryption, mandatory since 2026-03-02
    import davey  # noqa: F401
    _HAS_DAVEY = True
except ImportError:  # pragma: no cover
    _HAS_DAVEY = False


# === Config (set by configure()) ===

ENABLED = False
FFMPEG_PATH = "ffmpeg"
OPUS_PATH: Optional[str] = None      # explicit libopus path; only needed if autodetect fails
COOKIES_FILE: Optional[str] = None   # yt-dlp cookies file (YouTube sometimes demands one)
VOLUME = 1.0                         # 0.0-2.0, applied via PCMVolumeTransformer
MAX_DURATION_MINUTES = 0             # refuse anything longer (0 = no limit, the default)
MAX_QUEUE = 0                        # per-guild queue cap, excluding the current track (0 = none)
IDLE_TIMEOUT = 300                   # secs with an empty queue before leaving the channel
RESOLVE_TIMEOUT = 60                 # hard ceiling on a single yt-dlp resolve
STREAM_URL_TTL = 1800                # re-resolve a queued track's media URL after this long
LEAVE_WHEN_ALONE = True              # leave once the last human leaves the voice channel
# Which YouTube client yt-dlp impersonates when resolving a media URL. This matters a LOT:
# YouTube ties the URL it hands out to the requesting client, and ffmpeg (which fetches it
# separately, with its own headers) gets a 403 Forbidden for most of them. yt-dlp's own default
# currently resolves via ANDROID_VR, whose URLs ffmpeg CANNOT fetch - the symptom is a track
# that joins, announces, then vanishes from the queue instantly with no audio and no error.
# Expect to revisit this list whenever YouTube changes things; it is config so it can be fixed
# without a code change.
PLAYER_CLIENTS: list[str] = ["visionos"]
# A track that "ends" faster than this never really played - see _play().
MIN_PLAYBACK_SECONDS = 1.5
# Ceiling on the voice handshake. Matters most on the LLM tool path: a hanging connect there
# stalls the whole agentic loop and burns the model's request timeout instead of failing fast.
CONNECT_TIMEOUT = 30.0
# How many times a track that fails to stream is retried (fresh media URL each time, resuming
# from where it dropped) before it is given up on. See _play().
STREAM_RETRIES = 2
RETRY_BACKOFF = 1.5                  # seconds; attempt n waits n * this before retrying
# A track whose audio stops more than this many seconds short of its known duration didn't
# finish - the stream dropped. YouTube durations are whole seconds, so some slack is needed.
EARLY_END_SLACK = 10.0
# yt-dlp failure kinds (classify_youtube_error) that a retry can't fix.
_PERMANENT_ERROR_KINDS = frozenset({"unavailable", "age-gated", "bot-check", "no-results"})
# How many YouTube results a search looks at: the ones !search offers, the fallbacks !play
# tries when the top hit is over the length limit, and the candidates a Spotify track is
# matched against.
SEARCH_RESULTS = 5
# How long a !search picker's buttons stay live.
SEARCH_PICKER_TIMEOUT = 120.0
QUEUE_PAGE_SIZE = 10            # tracks per !queue page
QUEUE_PAGER_TIMEOUT = 180.0     # how long !queue's page buttons stay live

# ffmpeg flags: -vn drops video; the reconnect flags let it recover from a dropped HTTP
# stream mid-song instead of ending the track early.
FFMPEG_BEFORE_OPTIONS = (
    "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
)
FFMPEG_OPTIONS = "-vn -loglevel warning"

_YDL_BASE_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,       # overridden for playlist links - see _blocking_resolve_request
    "quiet": True,
    "no_warnings": True,
    "ignoreerrors": False,
    "skip_download": True,
    "extract_flat": False,
    "source_address": "0.0.0.0",  # force IPv4; IPv6 egress is often blocked by YouTube
}


# === Chat messages (overridable per persona from config: voice.messages) ===
# Same convention as tools.py's announcements: each key holds a LIST of variants and one is
# picked at random. Placeholders are filled with str.format; missing ones render empty.

DEFAULT_MESSAGES: dict[str, list[str]] = {
    "searching": [
        "🔎 Looking up “{query}” on YouTube…",
        "🔎 One sec, digging up “{query}”…",
    ],
    # The bare {url} on its own line is deliberate: Discord auto-embeds a YouTube link into a
    # player card, which a markdown masked link ([text](url)) would NOT do in a normal message.
    "now_playing": [
        "🎶 Now playing: **{title}** [{duration}] — for {user}\n{url}",
        "🎶 Here we go — **{title}** [{duration}], requested by {user}\n{url}",
    ],
    "queued": [
        "➕ Queued **{title}** [{duration}] — #{position} in line.",
    ],
    "skipped": [
        "⏭️ Skipped **{title}**.",
    ],
    "stopped": [
        "⏹️ Stopped, and the queue is clear.",
    ],
    "left": [
        "👋 Hopped out of the voice channel.",
    ],
    "idle_left": [
        "👋 Nothing left to play — leaving the voice channel.",
    ],
    "paused": ["⏸️ Paused."],
    "seeked": ["⏩ Jumped to {time} in **{title}**."],
    "moved": ["↕️ Moved **{title}** to #{position} in the queue."],
    "removed": ["🗑️ Removed **{title}** from the queue."],
    "resumed": ["▶️ Resumed."],
    "not_in_voice": [
        "You need to be in a voice channel first.",
    ],
    "wrong_voice_channel": [
        "I'm already playing in {channel} — come join me there to queue music.",
    ],
    "nothing_playing": [
        "I'm not playing anything right now.",
    ],
    "no_results": [
        "I couldn't find anything on YouTube for “{query}”.",
    ],
    "too_long": [
        "That one's {duration} long — my limit is {limit}.",
    ],
    "queue_full": [
        "The queue is full ({limit} tracks). Let some play out first.",
    ],
    # {count} tracks queued from playlist {playlist}; {skipped} is a ready-made note (or empty)
    # about tracks left out because the queue filled up or they were too long.
    "playlist_queued": [
        "📜 Queued **{count}** tracks from **{playlist}**.{skipped}",
    ],
    "playlist_empty": [
        "I couldn't find anything playable in **{playlist}**.",
    ],
    "unavailable": [
        "I can't play audio right now: {reason}",
    ],
    "error": [
        "Something went wrong with that one: {error}",
    ],
    "playback_failed": [
        "⚠️ I couldn't actually play **{title}** — {error}",
    ],
    "youtube_error": [
        "⚠️ YouTube wouldn't give me “{query}” — {error}",
    ],
    "spotify_error": [
        "⚠️ I couldn't read that Spotify link — {error}",
    ],
    # Heading of the !search picker; the numbered results are listed below it.
    "search_results": [
        "🔎 Top results for “{query}” — pick one:",
    ],
    "search_link": [
        "That's a link, not a search — use `!play {query}` to play it.",
    ],
}

_messages: dict[str, list[str]] = {k: list(v) for k, v in DEFAULT_MESSAGES.items()}


class _SafeDict(dict):
    """dict that renders missing str.format keys as empty, so a template can't KeyError."""
    def __missing__(self, key):
        return ""


def _say(key: str, **fields) -> str:
    """Render one of the (randomly chosen) templates for `key`."""
    templates = _messages.get(key) or DEFAULT_MESSAGES.get(key) or [""]
    try:
        return random.choice(templates).format_map(_SafeDict(fields))
    except Exception:
        return random.choice(DEFAULT_MESSAGES.get(key, [""]))


def configure(cfg: Optional[dict]) -> tuple[bool, str]:
    """Apply the `voice:` config section. Returns (ready, human-readable status).

    `ready` is False when the feature is off or a dependency is missing; the status string is
    printed at startup so the operator knows exactly what's absent.
    """
    global ENABLED, FFMPEG_PATH, OPUS_PATH, COOKIES_FILE, VOLUME, MAX_DURATION_MINUTES
    global MAX_QUEUE, IDLE_TIMEOUT, RESOLVE_TIMEOUT, LEAVE_WHEN_ALONE, _messages
    global PLAYER_CLIENTS, STREAM_RETRIES

    cfg = cfg or {}
    ENABLED = bool(cfg.get("enabled", True))
    FFMPEG_PATH = cfg.get("ffmpeg_path", "ffmpeg")
    OPUS_PATH = cfg.get("opus_path") or None
    COOKIES_FILE = cfg.get("cookies_file") or None
    VOLUME = float(cfg.get("volume", 1.0))
    MAX_DURATION_MINUTES = int(cfg.get("max_duration_minutes") or 0)
    MAX_QUEUE = int(cfg.get("max_queue") or 0)
    IDLE_TIMEOUT = int(cfg.get("idle_timeout_seconds", 300))
    RESOLVE_TIMEOUT = int(cfg.get("resolve_timeout", 60))
    PLAYER_CLIENTS = list(cfg.get("player_clients") or ["visionos"])
    LEAVE_WHEN_ALONE = bool(cfg.get("leave_when_alone", True))
    STREAM_RETRIES = max(0, int(cfg.get("stream_retries", 2)))

    merged = {k: list(v) for k, v in DEFAULT_MESSAGES.items()}
    for key, templates in (cfg.get("messages") or {}).items():
        if templates is None:
            merged[key] = []
        elif isinstance(templates, str):
            merged[key] = [templates]
        else:
            merged[key] = list(templates)
    _messages = merged

    if not ENABLED:
        return False, "Voice playback disabled in config"
    reason = _unavailable_reason()
    if reason:
        return False, f"Voice playback unavailable: {reason}"
    return True, "Voice playback ready (!play)"


def _unavailable_reason() -> Optional[str]:
    """Why voice playback can't run right now, or None if everything's in place."""
    if not ENABLED:
        return "the voice feature is switched off in my config"
    if yt_dlp is None:
        return "the yt-dlp package isn't installed (`uv sync`)"
    if not _HAS_NACL:
        return "PyNaCl isn't installed, so I can't send voice audio (`uv sync`)"
    if not _HAS_DAVEY:
        # Without davey, discord.py advertises max_dave_protocol_version 0 and Discord closes
        # the voice websocket with 4017 - which otherwise shows up only as a silent retry loop.
        return "the davey package isn't installed, so Discord refuses my voice connection (`uv sync`)"
    if shutil.which(FFMPEG_PATH) is None:
        return f"ffmpeg isn't installed (looked for '{FFMPEG_PATH}')"
    return None


def unavailable_reason() -> Optional[str]:
    """Public wrapper for the capability check, so !help can explain why voice is off."""
    return _unavailable_reason()


# Help text for !help, kept right here next to the regex that implements these commands so the
# two can't drift apart. main.py renders it; see the "standardise the command set" TODO for the
# eventual shared dispatcher.
COMMAND_HELP: list[tuple[str, str]] = [
    ("!play <song or url>", "Play the top YouTube result - in my voice channel if I'm in one, "
                            "otherwise I join yours. A playlist link queues the whole playlist; "
                            "a Spotify track, album or playlist link is found on YouTube. "
                            "`!p` works too"),
    ("!search <song>", f"Show the top {SEARCH_RESULTS} YouTube results and pick which to play"),
    ("!skip", "Skip the current track (`!s` for short)"),
    ("!stop", "Stop playing and clear the queue"),
    ("!leave", "Stop and leave the voice channel"),
    ("!queue [page]", "Show what's lined up, a page at a time (◀ ▶ buttons to flip pages)"),
    ("!remove <n> [n...]", "Remove queued tracks by their `!queue` number - e.g. `!remove 3`, "
                           "`!remove 2 5`, `!remove 4-7`"),
    ("!move <from> [to]", "Move a queued track to another position (numbers as in `!queue`); "
                          "leave out `to` to make it play next"),
    ("!np", "Show what's playing right now (also `!wp`)"),
    ("!pause / !resume", "Pause or resume playback"),
    ("!timestamp <time>", "Jump to a point in the current track: `1:23`, `1:02:03`, `90` or `1m30s`"),
]


# libopus ships with ffmpeg's brew formula but isn't always on the loader path that
# discord.py's autodetect searches, so try the usual homebrew/linux locations before giving up.
_OPUS_CANDIDATES = (
    "/opt/homebrew/lib/libopus.dylib",
    "/usr/local/lib/libopus.dylib",
    "libopus.so.0",
    "opus",
)


def _ensure_opus() -> None:
    """Load libopus if discord.py's autodetect didn't find it. Best effort."""
    if discord.opus.is_loaded():
        return
    for candidate in ([OPUS_PATH] if OPUS_PATH else []) + list(_OPUS_CANDIDATES):
        try:
            discord.opus.load_opus(candidate)
            if discord.opus.is_loaded():
                log.info(f"Loaded libopus from {candidate}")
                return
        except Exception:
            continue
    log.warning("Could not load libopus; voice playback may fail")


# === Track resolution (yt-dlp) ===

@dataclass
class Track:
    title: str
    webpage_url: str
    duration: Optional[int]      # seconds; None for livestreams
    stream_url: str
    uploader: str = ""
    requested_by: str = ""
    resolved_at: float = field(default_factory=time.time)
    # Set when someone else is already announcing this track with its link (the LLM tool path
    # puts "🎶 Now playing: <title> <url>" in the model's reply), so the player loop must not
    # post its own now-playing line as well - that's the same track announced twice.
    suppress_announce: bool = False
    # Set for a track that came from a Spotify link. Until it's matched to a YouTube upload
    # (see _match_spotify) its webpage_url is empty; title/duration are Spotify's.
    spotify_track: Optional[spotify.SpotifyTrack] = None


def _format_duration(seconds: Optional[int]) -> str:
    if not seconds:
        return "live"
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _too_long(duration: Optional[int]) -> bool:
    """Over the configured max_duration_minutes (unknown/live durations never are)."""
    limit_seconds = MAX_DURATION_MINUTES * 60
    return bool(limit_seconds and duration and duration > limit_seconds)


_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


def _ydl_opts(**overrides) -> dict:
    opts = dict(_YDL_BASE_OPTS)
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    if PLAYER_CLIENTS:
        opts["extractor_args"] = {"youtube": {"player_client": list(PLAYER_CLIENTS)}}
    opts.update(overrides)
    return opts


def _entry_url(entry: dict) -> Optional[str]:
    """The watch URL of a flat (search or playlist) entry."""
    url = entry.get("webpage_url") or entry.get("url")
    if not url and entry.get("id") and entry.get("ie_key") == "Youtube":
        url = f"https://www.youtube.com/watch?v={entry['id']}"
    return url


def _blocking_search(query: str, count: int = SEARCH_RESULTS) -> list[dict]:
    """The top `count` YouTube results for a phrase, as flat entries (title, url, duration,
    channel - no media URLs). BLOCKING - call via asyncio.to_thread.

    Flat search is one request, and resolving the chosen entry is one more - the same work
    `ytsearch1:` does internally, so looking at several results costs nothing extra.
    """
    with yt_dlp.YoutubeDL(_ydl_opts(extract_flat=True)) as ydl:
        info = ydl.extract_info(f"ytsearch{count}:{query}", download=False)
    return [e for e in ((info or {}).get("entries") or []) if e and _entry_url(e)]


def _blocking_music_search(query: str, count: int = SEARCH_RESULTS) -> list[dict]:
    """The top `count` YouTube Music song results, as flat entries. BLOCKING.

    Searched before regular YouTube by _blocking_resolve: it returns the track itself, and
    logged-out YouTube search silently returns nothing for many explicit-sounding queries
    ("striptease twigs", "treat me like a slut") that this finds. Its flat entries carry only a
    title and video id - no duration or channel - so they're fine to resolve but NOT fit for
    ranking (the !search picker and the Spotify matcher both lean on duration).
    """
    url = f"https://music.youtube.com/search?q={quote_plus(query)}#songs"
    with yt_dlp.YoutubeDL(_ydl_opts(extract_flat=True, playlistend=count)) as ydl:
        info = ydl.extract_info(url, download=False)
    entries = []
    for entry in ((info or {}).get("entries") or [])[:count]:
        if entry and entry.get("id"):
            # music.youtube.com/watch links resolve fine, but post the normal YouTube link.
            entries.append({**entry, "url": f"https://www.youtube.com/watch?v={entry['id']}",
                            "webpage_url": None})
    return entries


def _extract_one(target: str) -> dict:
    """Full yt-dlp extraction of one URL; a link that turns out to be a list gives its first entry."""
    with yt_dlp.YoutubeDL(_ydl_opts()) as ydl:
        info = ydl.extract_info(target, download=False)
    if not info:
        raise LookupError("no results")
    if "entries" in info:  # a link that turned out to be a list -> take the first entry
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise LookupError("no results")
        info = entries[0]
    return info


# Failures that belong to ONE video, so a different search result may well play. Explicit songs
# are the usual case: the official video is age-restricted (needs a signed-in account), but the
# lyric video or audio upload often isn't. Anything else - notably a bot check, which blocks
# every video alike - is raised at once rather than burning a lookup per result.
_SKIPPABLE_KINDS = frozenset({"age-gated", "unavailable"})


# Words that say nothing about WHICH song: ignored when checking a Music hit against the query.
_FILLER_WORDS = frozenset(
    "a an the by of and feat ft featuring song songs music official video audio lyrics lyric "
    "play please version hd".split())


def _words(text: str) -> list[str]:
    return re.findall(r"[0-9a-z]+", (text or "").lower())


def _covers_query(query: str, info: dict) -> bool:
    """True when every meaningful word of `query` appears in the track's title, artist or album.

    YouTube Music nearly always returns SOME song, so without this a search for a video ("minecraft
    parody fallen kingdom") plays whichever song shares a word with it ("Biome - Minecraft Parody").
    Strict on purpose: a query that isn't fully a song's name goes to regular YouTube, which
    handles videos, typos and loose phrasing well. Matching is by substring of the squashed
    text, so "mr brightside" matches "Mr. Brightside" and "twigs" matches "FKA twigs".
    """
    fields = [info.get(k) for k in ("title", "track", "alt_title", "uploader", "channel",
                                    "artist", "creator", "album")]
    fields += list(info.get("artists") or []) + list(info.get("creators") or [])
    haystack = "".join(_words(" ".join(str(f) for f in fields if f)))
    wanted = [w for w in _words(query) if w not in _FILLER_WORDS]
    return all(w in haystack for w in wanted)


def _first_playable(target: str, entries: list[dict], source: str,
                    check_relevance: bool = False) -> dict:
    """Resolve `entries` in order and return the first that plays within the length limit.

    Returns a dict with "info" (the pick, or None) plus fallbacks for the caller: "error" (first
    per-video failure), "over_info"/"over_entry" (first hit over the limit, resolved or not)
    and "weak" (a playable hit that failed the relevance check). Entries over the limit by their
    flat duration are skipped unresolved; YouTube Music entries have no flat duration, so their
    length is checked after resolving. Per-video failures (_SKIPPABLE_KINDS) move on to the next
    entry; anything else is raised. With `check_relevance`, the first hit that plays but doesn't
    cover the query ends the search - lower-ranked hits are even less likely to be it, and each
    costs a resolve.
    """
    out = {"info": None, "error": None, "over_info": None, "over_entry": None, "weak": None}
    for rank, entry in enumerate(entries, 1):
        if _too_long(entry.get("duration")):
            out["over_entry"] = out["over_entry"] or entry
            continue
        try:
            info = _extract_one(_entry_url(entry))
        except LookupError as e:
            out["error"] = out["error"] or e
            continue
        except Exception as e:
            kind, _ = classify_youtube_error(e)
            if kind not in _SKIPPABLE_KINDS:
                raise
            log.info(f"Skipping {source} result {entry.get('title')!r} for {target!r} [{kind}]")
            out["error"] = out["error"] or e
            continue
        if _too_long(info.get("duration")):
            out["over_info"] = out["over_info"] or info
            continue
        if check_relevance and not _covers_query(target, info):
            log.info(f"{source} hit {info.get('title')!r} by {info.get('uploader')!r} doesn't "
                     f"match {target!r}; trying elsewhere")
            out["weak"] = info
            return out
        if rank > 1:
            log.info(f"{source}: top hits for {target!r} were over the length limit or "
                     f"unplayable; playing result #{rank} {entry.get('title')!r}")
        out["info"] = info
        return out
    return out


def _blocking_resolve(target: str) -> dict:
    """Run yt-dlp for a URL or a search phrase and return the chosen entry's info dict.

    BLOCKING - always call via asyncio.to_thread. Anything starting with http(s) is passed
    straight through (so direct links, and any other site yt-dlp supports, work too). A bare
    phrase searches YouTube Music's songs FIRST - it returns the actual track rather than a
    music video, and finds explicit songs that logged-out YouTube search hides - but only takes
    a hit whose title/artist/album covers every word of the query (_covers_query). Otherwise
    regular YouTube is searched; a Music hit that failed the check is the last resort when
    YouTube has nothing. Within each, the top SEARCH_RESULTS hits are tried in order, skipping
    ones over the length limit or age-restricted. If every hit is over the limit, the first
    one is returned for the caller to refuse as too long.
    """
    if _URL_RE.match(target):
        return _extract_one(target)

    fallback = {"error": None, "over_info": None, "over_entry": None, "weak": None}
    for source, search in (("YouTube Music", _blocking_music_search),
                           ("YouTube", _blocking_search)):
        try:
            entries = search(target)
        except Exception as e:
            if search is _blocking_search:
                raise
            log.info(f"YouTube Music search failed for {target!r}: {str(e)[:200]}")
            continue
        if not entries:
            log.info(f"{source} found nothing for {target!r}")
            continue
        out = _first_playable(target, entries, source,
                              check_relevance=search is _blocking_music_search)
        if out["info"] is not None:
            return out["info"]
        for key in fallback:
            fallback[key] = fallback[key] or out[key]

    if fallback["weak"] is not None:
        log.info(f"YouTube had nothing playable for {target!r}; using the YouTube Music hit "
                 f"{fallback['weak'].get('title')!r} after all")
        return fallback["weak"]
    if fallback["over_info"] is not None:   # refused by the caller with the usual too_long message
        return fallback["over_info"]
    if fallback["over_entry"] is not None:
        return _extract_one(_entry_url(fallback["over_entry"]))
    # Nothing played: surface the first error so classify_youtube_error() can explain it.
    raise fallback["error"] or LookupError("no results")


def _stream_url_from(info: dict) -> str:
    """Pull a direct media URL out of a yt-dlp info dict."""
    if info.get("url"):
        return info["url"]
    # Fallback for formats that were split into video+audio.
    for fmt in info.get("requested_formats") or []:
        if fmt.get("acodec") not in (None, "none") and fmt.get("url"):
            return fmt["url"]
    for fmt in reversed(info.get("formats") or []):
        if fmt.get("acodec") not in (None, "none") and fmt.get("url"):
            return fmt["url"]
    raise LookupError("no playable audio stream")


# Known YouTube failure signatures. Each maps a substring of yt-dlp's error text to a short
# kind (for the log line) and a human explanation (for chat). These are worth distinguishing
# because they need DIFFERENT fixes: a cookies file, waiting out a rate limit, a yt-dlp upgrade,
# or a different `player_clients` setting.
#
# ORDER MATTERS - the first match wins. Both of YouTube's sign-in walls start "Sign in to
# confirm": "...your age" (age-gated) and "...you're not a bot" (bot-check, whose apostrophe is
# sometimes curly). A bare "sign in to confirm" needle once filed every age-restricted video
# under bot-check and told the operator to go fix cookies.
_YT_ERROR_SIGNATURES: tuple[tuple[str, str, str], ...] = (
    ("confirm your age", "age-gated", "that video is age-restricted"),
    ("not a bot", "bot-check",
     "YouTube wants me to prove I'm not a bot (set `voice.cookies_file` to fix)"),
    ("429", "rate-limited", "YouTube is rate-limiting me - try again in a bit"),
    ("too many requests", "rate-limited", "YouTube is rate-limiting me - try again in a bit"),
    ("http error 403", "forbidden", "YouTube refused the request (403)"),
    ("private video", "unavailable", "that video is private"),
    ("video unavailable", "unavailable", "that video isn't available"),
    ("removed by the uploader", "unavailable", "that video was taken down"),
    ("requested format is not available", "no-format",
     "no playable audio came back (the `voice.player_clients` setting may need changing)"),
    ("no results", "no-results", "I couldn't find it on YouTube"),
    ("unable to extract", "extractor-broken",
     "YouTube changed something yt-dlp can't read yet (yt-dlp probably needs updating)"),
    ("page needs to be reloaded", "extractor-broken",
     "YouTube changed something yt-dlp can't read yet (yt-dlp probably needs updating)"),
)


def classify_youtube_error(exc: Exception) -> tuple[str, str]:
    """Map a yt-dlp exception to (kind, human explanation).

    Anything unrecognised comes back as "unexpected", which is the signal that YouTube changed
    in a way this code hasn't seen before - worth an ERROR in the log channel rather than a
    shrug, because it usually means playback is broken for everyone until someone looks.
    """
    text = str(exc).lower()
    for needle, kind, hint in _YT_ERROR_SIGNATURES:
        if needle in text:
            return kind, hint
    return "unexpected", "YouTube gave me an answer I didn't understand"


def _track_from(info: dict, target: str, requested_by: str) -> Track:
    return Track(
        title=info.get("title") or "Unknown title",
        webpage_url=info.get("webpage_url") or info.get("original_url") or target,
        duration=info.get("duration"),
        stream_url=_stream_url_from(info),
        uploader=info.get("uploader") or "",
        requested_by=requested_by,
    )


async def resolve_track(target: str, requested_by: str = "") -> Track:
    """Resolve a search phrase or URL into a playable Track (off the event loop, bounded)."""
    info = await asyncio.wait_for(
        asyncio.to_thread(_blocking_resolve, target), timeout=RESOLVE_TIMEOUT
    )
    return _track_from(info, target, requested_by)


# Any link carrying a `list=` parameter is treated as a playlist - including a `watch?v=X&list=Y`
# link, which is what YouTube hands out when you share from inside a playlist. Playback then
# starts at the linked video rather than at the top of the list.
_PLAYLIST_RE = re.compile(r"[?&]list=([\w-]+)")
_VIDEO_ID_RE = re.compile(r"[?&]v=([\w-]+)")
# Flat playlist extraction lists removed videos under placeholder titles instead of dropping them.
_DEAD_ENTRY_TITLES = {"[private video]", "[deleted video]", "[unavailable video]"}


def is_playlist_link(target: str) -> bool:
    return bool(_URL_RE.match(target) and _PLAYLIST_RE.search(target))


def _blocking_resolve_playlist(url: str) -> dict:
    """List a playlist's entries WITHOUT resolving each one (BLOCKING - use asyncio.to_thread).

    `extract_flat` returns ids, titles and durations in one request; resolving every entry's
    media URL up front would take seconds per track, blow RESOLVE_TIMEOUT on any real playlist,
    and the URLs would expire before most of them played anyway. Each track's media URL is
    resolved when it reaches the front of the queue instead (see _refresh_stream_url).
    """
    with yt_dlp.YoutubeDL(_ydl_opts(noplaylist=False, extract_flat="in_playlist")) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise LookupError("no results")
    return info


def _lazy_track(entry: dict, requested_by: str) -> Optional[Track]:
    """A queued-but-unresolved Track from a flat playlist entry, or None if it can't play."""
    title = entry.get("title") or ""
    if title.lower() in _DEAD_ENTRY_TITLES:
        return None
    url = _entry_url(entry)
    if not url:
        return None
    return Track(
        title=title or "Unknown title",
        webpage_url=url,
        duration=entry.get("duration"),
        stream_url="",
        uploader=entry.get("uploader") or entry.get("channel") or "",
        requested_by=requested_by,
        resolved_at=0.0,   # forces a resolve when it reaches the front of the queue
    )


@dataclass
class Resolved:
    """What a play request turned into: one track, or a playlist's worth."""
    tracks: list[Track]
    playlist: Optional[str] = None   # the playlist's title; None for a single track
    dead: int = 0                    # playlist entries dropped as private/deleted


def _spotify_lazy_track(sp: spotify.SpotifyTrack, requested_by: str) -> Track:
    """A queued Track for a Spotify entry: matched to a YouTube upload when it's about to play
    (see _match_spotify), so a 100-track playlist doesn't cost 100 searches up front."""
    return Track(
        title=sp.display,
        webpage_url="",
        duration=sp.duration,
        stream_url="",
        uploader=sp.artist_line,
        requested_by=requested_by,
        resolved_at=0.0,
        spotify_track=sp,
    )


async def _resolve_spotify(target: str, requested_by: str) -> Resolved:
    """A Spotify link -> Tracks to be played from YouTube. Raises spotify.SpotifyError."""
    item = await asyncio.wait_for(asyncio.to_thread(spotify.fetch, target),
                                  timeout=RESOLVE_TIMEOUT)
    log.info(f"Spotify {item.kind} {item.name!r}: {len(item.tracks)} track(s), "
             f"{item.unplayable} unplayable")
    tracks = [_spotify_lazy_track(sp, requested_by) for sp in item.tracks]
    if item.kind == "track":
        # Matched straight away, so the reply/announcement can link the YouTube upload.
        await _refresh_stream_url(tracks[0])
        return Resolved(tracks)
    return Resolved(tracks, playlist=item.name, dead=item.unplayable)


async def _match_spotify(track: Track) -> None:
    """Find the YouTube upload for a Spotify track and point the Track at it."""
    sp = track.spotify_track
    entries = await asyncio.wait_for(asyncio.to_thread(_blocking_search, sp.query),
                                     timeout=RESOLVE_TIMEOUT)
    pick = spotify.pick_match(sp, entries)
    if pick is None:
        raise LookupError("no results")
    track.webpage_url = _entry_url(pick)
    delta = (abs(pick["duration"] - sp.duration)
             if pick.get("duration") and sp.duration else None)
    # A big length difference usually means a wrong version (live, extended, music video).
    level = logging.WARNING if delta is None or delta > 15 else logging.INFO
    log.log(level, f"Spotify {sp.display!r} ({_format_duration(sp.duration)}) -> YouTube "
                   f"{pick.get('title')!r} by {pick.get('channel') or pick.get('uploader')} "
                   f"({_format_duration(pick.get('duration'))}) {track.webpage_url}")


async def resolve_request(target: str, requested_by: str = "") -> Resolved:
    """Resolve a play request: a search phrase, a video link, a playlist link, or a Spotify
    track/album/playlist link."""
    if spotify.is_spotify_link(target):
        return await _resolve_spotify(target, requested_by)
    if not is_playlist_link(target):
        return Resolved([await resolve_track(target, requested_by)])

    info = await asyncio.wait_for(
        asyncio.to_thread(_blocking_resolve_playlist, target), timeout=RESOLVE_TIMEOUT
    )
    if "entries" not in info:   # the extractor decided it's a single video after all
        return Resolved([_track_from(info, target, requested_by)])

    entries = [e for e in (info.get("entries") or []) if e]
    playable = [(e, t) for e, t in ((e, _lazy_track(e, requested_by)) for e in entries) if t]
    # A watch?v=X&list=Y link means "play this playlist from X", but yt-dlp returns it from
    # the top; skip ahead to the linked video when it's in there.
    video = _VIDEO_ID_RE.search(target)
    start = next((i for i, (e, _) in enumerate(playable)
                  if video and e.get("id") == video.group(1)), 0)
    return Resolved([t for _, t in playable[start:]],
                    playlist=info.get("title") or "that playlist",
                    dead=len(entries) - len(playable))


async def _refresh_stream_url(track: Track, force: bool = False) -> None:
    """Re-resolve a track's media URL if it's gone stale sitting in the queue.

    YouTube's direct URLs are time-limited, so a track queued behind a long set could have an
    expired link by the time it plays. Playlist tracks are queued with no URL at all and are
    resolved here for the first time - and Spotify tracks are first matched to a YouTube
    upload here. `force` re-resolves regardless (a retry after a failed
    stream, where the URL itself is the prime suspect).
    """
    if not force and track.stream_url and time.time() - track.resolved_at < STREAM_URL_TTL:
        return
    if not track.webpage_url and track.spotify_track is not None:
        await _match_spotify(track)
    info = await asyncio.wait_for(
        asyncio.to_thread(_blocking_resolve, track.webpage_url), timeout=RESOLVE_TIMEOUT
    )
    track.stream_url = _stream_url_from(info)
    track.resolved_at = time.time()
    # Flat playlist entries can be missing these; the full resolve has them.
    track.duration = info.get("duration") or track.duration
    track.uploader = track.uploader or info.get("uploader") or ""


# === Per-guild player ===

class GuildPlayer:
    """Queue + playback loop for one guild.

    One background task (`_run`) owns playback: it pops tracks, starts ffmpeg, and waits for
    the track to end. Commands only ever mutate the queue or call into the voice client, so
    there's a single place where "what plays next" is decided.
    """

    def __init__(self, guild: discord.Guild):
        self.guild = guild
        self.queue: list[Track] = []
        self.current: Optional[Track] = None
        self.text_channel: Optional[discord.abc.Messageable] = None
        self._task: Optional[asyncio.Task] = None
        self._wakeup = asyncio.Event()    # set when a track is added
        self._finished = asyncio.Event()  # set (from the ffmpeg thread) when a track ends
        self._skip_requested = False      # so a manual skip isn't misread as a failure
        self._play_error: Optional[Exception] = None
        self._seek_to: Optional[float] = None  # set by seek(); consumed by _play

    # --- helpers ---

    @property
    def voice(self) -> Optional[discord.VoiceClient]:
        return self.guild.voice_client

    def is_active(self) -> bool:
        vc = self.voice
        return bool(vc and vc.is_connected())

    async def _announce(self, text: str) -> None:
        if not text or self.text_channel is None:
            return
        try:
            await self.text_channel.send(text)
        except Exception as e:
            log.warning(f"Could not post voice status: {e}")

    # --- connection ---

    async def connect(self, channel: discord.VoiceChannel) -> None:
        """Join (or move to) a voice channel. Raises on permission/connection failure."""
        _ensure_opus()
        perms = channel.permissions_for(channel.guild.me)
        if not perms.connect:
            raise PermissionError(f"I'm not allowed to join {channel.name}")
        if not perms.speak:
            raise PermissionError(f"I'm not allowed to speak in {channel.name}")

        vc = self.voice
        if vc and vc.is_connected():
            if vc.channel.id != channel.id:
                await vc.move_to(channel)
            return
        await channel.connect(timeout=30.0, reconnect=True)

    async def disconnect(self) -> None:
        """Stop playback, drop the queue and leave the channel."""
        self.queue.clear()
        self._skip_requested = True   # a deliberate teardown, not a failed track
        task = self._task
        self._task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        vc = self.voice
        if vc:
            try:
                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                await vc.disconnect(force=True)
            except Exception as e:
                log.warning(f"Voice disconnect failed: {e}")
        self.current = None

    # --- queueing ---

    def enqueue(self, track: Track) -> int:
        """Add a track and return its 1-based position in line (1 = plays next)."""
        self.queue.append(track)
        self._wakeup.set()
        return len(self.queue)

    def seek(self, seconds: float) -> None:
        """Jump the current track to `seconds`: stop the running stream and let _play restart
        it from there. If the track is still loading, it simply starts at that point."""
        self._seek_to = float(seconds)
        vc = self.voice
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()

    def start(self) -> None:
        """Make sure the playback loop is running."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"voice-{self.guild.id}")

    # --- playback loop ---

    async def _run(self) -> None:
        idle_exit = False
        try:
            while True:
                if not self.is_active():
                    break  # kicked/disconnected externally
                if not self.queue:
                    self._wakeup.clear()
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=IDLE_TIMEOUT)
                    except asyncio.TimeoutError:
                        idle_exit = True
                        break
                    continue

                track = self.queue.pop(0)
                self.current = track
                try:
                    await self._play(track)
                except Exception as e:
                    log.warning(f"Playback failed for {track.title!r}: {e}")
                    await self._announce(_say("error", error=str(e)[:200]))
                finally:
                    self.current = None
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Voice player loop crashed")
        finally:
            await self._wind_down(idle_exit)

    async def _wind_down(self, idle_exit: bool) -> None:
        """Leave the channel - unless a !play landed while we were shutting down.

        The handle is cleared first so disconnect() doesn't cancel the task we're running in.
        The queue re-check closes the narrow race where someone queues a track in the same
        instant the idle timer fires: rather than joining and immediately leaving, we just
        hand the loop over to a fresh task.
        """
        self._task = None
        if idle_exit and not self.queue:
            await self._announce(_say("idle_left"))
        if self.queue and self.is_active():
            self.start()
            return
        await self.disconnect()

    async def _play(self, track: Track) -> None:
        """Stream one track to completion (or until skipped), retrying a stream that fails.

        A failed stream - no audio at all, or audio that stops short of the track's length - is
        retried up to STREAM_RETRIES times. Each retry fetches a FRESH media URL (an expired or
        client-mismatched URL is the usual culprit) and resumes where the audio stopped, so a
        drop mid-song costs a few seconds rather than the song. Retries are logged at WARNING,
        not posted in chat; only giving up is. A !skip/!stop/!leave during a retry ends it.

        `!timestamp` works through the same resume mechanism: seek() records the target and
        stops the running stream, and this loop restarts it from there with ffmpeg -ss. A seek
        is not a failure, so it doesn't use up a retry or post a second now-playing line.
        """
        self._skip_requested = False
        self._seek_to = None
        position = 0.0       # where in the track we are, in seconds
        announced = False
        failure = ""
        attempts = STREAM_RETRIES + 1
        attempt = 0          # failed attempts so far
        retrying = False
        while True:
            if retrying:
                log.warning(f"Retrying {track.title!r} (attempt {attempt + 1}/{attempts}) from "
                            f"{_format_duration(int(position)) if position else 'the start'} "
                            f"after: {failure}")
                await asyncio.sleep(RETRY_BACKOFF * attempt)
                if self._skip_requested:
                    return

            try:
                await _refresh_stream_url(track, force=retrying)
            except Exception as e:
                if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
                    kind, failure = "timeout", f"YouTube took too long to answer (>{RESOLVE_TIMEOUT}s)"
                else:
                    kind, failure = classify_youtube_error(e)
                log.warning(f"Could not resolve the stream URL for {track.title!r} [{kind}]: "
                            f"{type(e).__name__}: {str(e)[:300]}")
                attempt += 1
                if kind in _PERMANENT_ERROR_KINDS or attempt >= attempts:
                    break
                retrying = True
                continue
            if self._skip_requested:   # skipped while the URL was resolving
                return
            # Playlist tracks were queued before their length was known for sure.
            if _too_long(track.duration):
                log.info(f"Skipping {track.title!r}: {_format_duration(track.duration)} is over "
                         f"the {MAX_DURATION_MINUTES}-minute limit")
                await self._announce(_say("too_long", title=track.title,
                                          duration=_format_duration(track.duration),
                                          limit=_format_duration(MAX_DURATION_MINUTES * 60)))
                return

            vc = self.voice
            if vc is None or not vc.is_connected():
                log.warning(f"Voice client gone before {track.title!r} could play; dropping it")
                return
            if self._seek_to is not None:   # a !timestamp landed before or during this attempt
                position, self._seek_to = self._seek_to, None
            played, failure = await self._stream_once(vc, track, position, announce=not announced)
            announced = True
            position += played
            if self._skip_requested:
                return
            if self._seek_to is not None:   # stopped by !timestamp - restart from the target
                retrying = False
                continue
            if not failure:
                return
            attempt += 1
            if attempt >= attempts:
                break
            retrying = True

        log.error(f"Giving up on {track.title!r} after {attempt} attempt(s): {failure} "
                  f"| url={track.webpage_url}")
        await self._announce(_say("playback_failed", title=track.title, error=failure))

    async def _stream_once(self, vc: discord.VoiceClient, track: Track, offset: float,
                           announce: bool) -> tuple[float, str]:
        """Play the track's stream once, starting `offset` seconds in.

        Returns (seconds of audio played, failure). `failure` is "" when the track finished or
        was skipped, otherwise a short description of what went wrong - which _play retries.
        """
        # Seeking is meaningless on a livestream (duration None): rejoin it live instead.
        before_options = FFMPEG_BEFORE_OPTIONS
        if offset >= 1 and track.duration:
            before_options += f" -ss {offset:.2f}"
        # ffmpeg's stderr goes to a temp FILE, not a PIPE: nothing drains a pipe while the track
        # plays, so a chatty stream could fill the 64KB buffer and wedge ffmpeg mid-song.
        errfile = tempfile.TemporaryFile()
        raw = discord.FFmpegPCMAudio(
            track.stream_url,
            executable=FFMPEG_PATH,
            before_options=before_options,
            options=FFMPEG_OPTIONS,
            stderr=errfile,
        )
        source = _MeteredVolume(raw, volume=VOLUME)
        # Keep our OWN reference to the ffmpeg process. discord.py's AudioPlayer.run() calls the
        # `after` callback and THEN source.cleanup(), which resets `_process` to its MISSING
        # sentinel - and our callback only *schedules* the event set, so by the time this
        # coroutine resumes, reading raw._process would hand back the sentinel (which is not
        # None, so a `is not None` guard doesn't save you: it has no .poll()).
        ffmpeg_proc = getattr(raw, "_process", None)
        if not hasattr(ffmpeg_proc, "poll"):
            ffmpeg_proc = None

        self._finished.clear()
        self._play_error = None
        loop = asyncio.get_running_loop()

        def _after(error: Optional[Exception]) -> None:
            # Runs on ffmpeg's thread - hop back to the loop before touching any state.
            self._play_error = error
            loop.call_soon_threadsafe(self._finished.set)

        log.info(f"Playing {track.title!r} ({_format_duration(track.duration)}) in "
                 f"guild {self.guild.id}, requested by {track.requested_by}"
                 + (f", resuming at {offset:.0f}s" if offset >= 1 else ""))
        started = time.monotonic()
        vc.play(source, after=_after)
        if announce and track.suppress_announce:
            log.info(f"Not posting a now-playing line for {track.title!r} - the reply that "
                     f"queued it already carries the title and link")
        elif announce:   # a retry of a track already announced stays quiet
            await self._announce(_say(
                "now_playing",
                title=track.title,
                duration=_format_duration(track.duration),
                user=track.requested_by,
                url=track.webpage_url,
                uploader=track.uploader,
            ))
        await self._finished.wait()
        elapsed = time.monotonic() - started
        played = source.seconds

        # Diagnostics must never be able to break playback - that is exactly how the
        # '_MissingSentinel has no attribute poll' bug took down every track it reported on.
        # If they fail, the attempt counts as a success: better a missed retry than a loop.
        try:
            return played, self._assess_playback(track, offset, played, elapsed, errfile,
                                                 ffmpeg_proc)
        except Exception:
            log.exception(f"Playback diagnostics failed for {track.title!r} (playback itself "
                          f"was unaffected)")
            return played, ""

    def _assess_playback(self, track: Track, offset: float, played: float, elapsed: float,
                         errfile, ffmpeg_proc) -> str:
        """Work out whether the track really played. Returns "" if so, else what went wrong."""
        stderr_text = _read_stderr(errfile)
        returncode = None
        if ffmpeg_proc is not None:
            try:
                returncode = ffmpeg_proc.poll()   # poll() so the process is actually reaped
            except Exception:
                returncode = None

        if self._skip_requested:
            log.info(f"Stopped {track.title!r} on request after {offset + played:.0f}s")
            return ""
        if self._seek_to is not None:
            log.info(f"Jumping {track.title!r} from {offset + played:.0f}s to {self._seek_to:.0f}s")
            return ""
        detail = _first_error_line(stderr_text)
        if self._play_error:
            log.warning(f"Audio error on {track.title!r}: {self._play_error}")
            return f"audio error: {self._play_error}"

        # THE IMPORTANT CHECK. When ffmpeg cannot open the stream (an expired or client-mismatched
        # YouTube URL 403s), it exits immediately and discord.py reports that through `after` as
        # an ordinary end-of-track. Without this, a whole queue silently drains in seconds with no
        # audio, no error, and nothing in the logs - which is exactly how this bug hid.
        # `duration is None` means a livestream, which should never end this fast either.
        remaining = None if track.duration is None else track.duration - offset
        if (remaining is None or remaining > MIN_PLAYBACK_SECONDS) and played < MIN_PLAYBACK_SECONDS:
            if offset and not stderr_text:
                # A resume that found nothing left and no error: the audio was simply shorter
                # than YouTube's stated duration, so the earlier "drop" was really the end.
                log.info(f"Finished {track.title!r}: no audio past {offset:.0f}s")
                return ""
            log.warning(
                f"NO AUDIO for {track.title!r}: ffmpeg ended after {elapsed:.2f}s "
                f"(rc={returncode}). {detail} | url={track.webpage_url}"
            )
            return detail or f"ffmpeg exited with code {returncode}"

        # Audio started but stopped well short of the track's length: the stream dropped and
        # ffmpeg's own -reconnect couldn't recover it.
        reached = offset + played
        if track.duration and reached < track.duration - EARLY_END_SLACK:
            log.warning(f"Stream for {track.title!r} dropped at {reached:.0f}s of "
                        f"{track.duration}s (rc={returncode}). {detail}")
            return detail or f"the stream dropped at {_format_duration(int(reached))}"

        if stderr_text:
            log.warning(f"ffmpeg warnings on {track.title!r}: {detail}")
        else:
            log.info(f"Finished {track.title!r} after {elapsed:.0f}s")
        return ""


class _MeteredVolume(discord.PCMVolumeTransformer):
    """PCMVolumeTransformer that counts the audio it has actually handed to Discord.

    That count is the track's real playback position - wall-clock time includes pauses, and
    discord.py doesn't expose a position of its own. It's what lets a dropped stream resume
    where it stopped (ffmpeg -ss) instead of from the top. read() runs on the audio thread;
    the count is only read after playback ends.
    """

    def __init__(self, original: discord.AudioSource, volume: float = 1.0):
        super().__init__(original, volume=volume)
        self.frames = 0

    def read(self) -> bytes:
        data = super().read()
        if data:
            self.frames += 1
        return data

    @property
    def seconds(self) -> float:
        return self.frames * discord.opus.Encoder.FRAME_LENGTH / 1000


def _read_stderr(errfile) -> str:
    """Read back whatever ffmpeg wrote to its stderr file, then close it. Never raises."""
    try:
        errfile.seek(0)
        return errfile.read().decode("utf-8", "replace").strip()
    except Exception:
        return ""
    finally:
        try:
            errfile.close()
        except Exception:
            pass


def _first_error_line(stderr_text: str) -> str:
    """Pick the most useful line out of an ffmpeg stderr dump for a chat/log message."""
    if not stderr_text:
        return ""
    # Strip ffmpeg's "[https @ 0x7f...]" component/address prefix - pure noise in a chat message.
    lines = [re.sub(r"^\[[^\]]*@\s*0x[0-9a-f]+\]\s*", "", ln.strip())
             for ln in stderr_text.splitlines() if ln.strip()]
    # Prefer a line that names the actual failure over ffmpeg's banner noise.
    for line in lines:
        if any(marker in line for marker in ("403", "404", "Error opening", "Forbidden",
                                             "Invalid data", "Server returned", "No such")):
            return line[:250]
    return lines[0][:250] if lines else ""


_players: dict[int, GuildPlayer] = {}


def _player_for(guild: discord.Guild) -> GuildPlayer:
    player = _players.get(guild.id)
    if player is None or player.guild.id != guild.id:
        player = GuildPlayer(guild)
        _players[guild.id] = player
    return player


# === Commands ===

_CMD_RE = re.compile(
    r"^!(play|p|search|skip|s|stop|leave|disconnect|queue|np|nowplaying|wp|whatsplaying|pause|"
    r"resume|timestamp|move|remove)"
    r"\b\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)


async def handle_command(message: discord.Message) -> bool:
    """If the message is a voice command, handle it and return True; otherwise False.

    Called early in on_message (like discord_logging.handle_command) so command messages
    never reach the LLM.
    """
    match = _CMD_RE.match((message.content or "").strip())
    if not match:
        return False

    command = match.group(1).lower()
    argument = match.group(2).strip()

    if message.guild is None:
        await message.reply("That command only works in a server.")
        return True

    reason = _unavailable_reason()
    if reason:
        await message.reply(_say("unavailable", reason=reason))
        return True

    player = _player_for(message.guild)
    player.text_channel = message.channel

    if command in ("play", "p"):
        await _cmd_play(message, argument)
    elif command == "search":
        await _cmd_search(message, argument)
    elif command in ("skip", "s"):
        await _cmd_skip(message, player)
    elif command == "stop":
        await _cmd_stop(message, player)
    elif command in ("leave", "disconnect"):
        await _cmd_leave(message, player)
    elif command == "queue":
        await _cmd_queue(message, player, argument)
    elif command == "remove":
        await _cmd_remove(message, player, argument)
    elif command in ("np", "nowplaying", "wp", "whatsplaying"):
        await _cmd_nowplaying(message, player)
    elif command == "pause":
        await _cmd_pause(message, player)
    elif command == "resume":
        await _cmd_resume(message, player)
    elif command == "timestamp":
        await _cmd_timestamp(message, player, argument)
    elif command == "move":
        await _cmd_move(message, player, argument)
    return True


def _author_voice_channel(message: discord.Message) -> Optional[discord.VoiceChannel]:
    state = getattr(message.author, "voice", None)
    return state.channel if state else None


@dataclass
class PlayResult:
    """Outcome of a play/queue request."""
    ok: bool
    message: str           # human-readable line: safe to post in chat OR hand back to the model
    started: bool = False  # went straight to playing (the player loop announces that itself)
    title: str = ""
    url: str = ""          # the YouTube page URL, so callers can link the track
    position: int = 0
    playlist: Optional[str] = None   # set when a playlist was queued; title/url are its first track
    count: int = 1                   # tracks queued


def _bot_voice_channel(guild: Optional[discord.Guild]) -> Optional[discord.VoiceChannel]:
    vc = guild.voice_client if guild else None
    return vc.channel if vc and vc.is_connected() else None


def _target_channel(message: discord.Message) -> tuple[Optional[discord.VoiceChannel], Optional[str]]:
    """The voice channel a play request should go to, or the error line explaining why not.

    Once the bot is in a voice channel, that's where music goes - the requester doesn't have
    to be in voice at all, so someone can queue a song from text chat for the people already
    listening. Only when the bot isn't connected yet does the requester's own channel decide
    where it joins. Someone sitting in a DIFFERENT channel is told to come over, rather than
    the bot being dragged away from the people already listening.
    """
    bot_channel = _bot_voice_channel(message.guild)
    author_channel = _author_voice_channel(message)
    if bot_channel is not None:
        if author_channel is not None and author_channel.id != bot_channel.id:
            return None, _say("wrong_voice_channel", channel=bot_channel.name)
        return bot_channel, None
    if author_channel is None:
        return None, _say("not_in_voice")
    return author_channel, None


def play_precheck(message: discord.Message) -> Optional[str]:
    """Cheap checks to run before spending a yt-dlp lookup. Returns an error line, or None."""
    reason = _unavailable_reason()
    if reason:
        return _say("unavailable", reason=reason)
    if message.guild is None:
        return "That only works in a server."
    _, error = _target_channel(message)
    if error:
        return error
    if MAX_QUEUE and len(_player_for(message.guild).queue) >= MAX_QUEUE:
        return _say("queue_full", limit=MAX_QUEUE)
    return None


async def enqueue_request(message: discord.Message, query: str,
                          source: str = "command") -> PlayResult:
    """Resolve `query`, join the target voice channel (see `_target_channel`) and queue it.

    This is the ONE path used by both `!play` and the LLM's queue_song tool, so the two can't
    drift apart on the things that matter: duration limits, the queue cap, channel permissions
    and stale-stream-URL handling. Callers differ only in how they report the result.

    `source` ("command" or "tool") only tags the log lines - when one route works and the other
    doesn't, the logs need to say which one was running.
    """
    author = getattr(message.author, "display_name", "?")
    guild_id = getattr(message.guild, "id", None)
    log.info(f"[{source}] play request {query!r} from {author} in guild {guild_id}")

    error = play_precheck(message)
    if error:
        # WARNING (not debug) on purpose: this reaches the Discord log channel, and "the bot
        # just didn't join" is otherwise invisible - the model paraphrases the refusal away.
        state = getattr(message.author, "voice", None)
        log.warning(
            f"[{source}] request rejected before lookup: {error!r} "
            f"(author={author}, voice_state={'present' if state else 'None'}, "
            f"channel={getattr(getattr(state, 'channel', None), 'id', None)}, "
            f"bot_channel={getattr(_bot_voice_channel(message.guild), 'id', None)}, "
            f"guild={guild_id})"
        )
        return PlayResult(False, error)

    player = _player_for(message.guild)
    player.text_channel = message.channel

    try:
        resolved = await resolve_request(query, requested_by=message.author.display_name)
    except (asyncio.TimeoutError, TimeoutError):
        log.error(f"YouTube did not answer within {RESOLVE_TIMEOUT}s for {query!r}")
        return PlayResult(False, f"YouTube took too long to answer (>{RESOLVE_TIMEOUT}s).")
    except spotify.SpotifyError as e:
        log.warning(f"Could not read Spotify link {query!r}: {e}")
        return PlayResult(False, _say("spotify_error", error=str(e)))
    except LookupError:
        log.info(f"No YouTube results for {query!r}")   # a normal outcome, not a fault
        return PlayResult(False, _say("no_results", query=query))
    except Exception as e:
        # Anything else means YouTube/yt-dlp behaved unexpectedly. ERROR so it reaches the
        # Discord log channel: these break playback for everyone until someone intervenes.
        kind, hint = classify_youtube_error(e)
        log.error(f"Unexpected YouTube response resolving {query!r} [{kind}]: "
                  f"{type(e).__name__}: {str(e)[:400]}")
        return PlayResult(False, _say("youtube_error", query=query, error=hint))

    limit = _format_duration(MAX_DURATION_MINUTES * 60)
    if resolved.playlist is None:
        track = resolved.tracks[0]
        log.info(f"Resolved {query!r} -> {track.title!r} ({_format_duration(track.duration)})")
        if _too_long(track.duration):
            return PlayResult(False, _say(
                "too_long",
                duration=_format_duration(track.duration),
                limit=limit,
                title=track.title,
            ))
        tracks = [track]
    else:
        tracks = [t for t in resolved.tracks if not _too_long(t.duration)]
        too_long = len(resolved.tracks) - len(tracks)
        log.info(f"Resolved playlist {query!r} -> {resolved.playlist!r}: {len(tracks)} playable, "
                 f"{too_long} over the length limit, {resolved.dead} unavailable")
        if not tracks:
            return PlayResult(False, _say("playlist_empty", playlist=resolved.playlist))

    # Decided only now, after the lookup: the bot may have idled out of (or been moved
    # between) channels while yt-dlp was busy, which changes where this request can go.
    channel, error = _target_channel(message)
    if error:
        log.warning(f"[{source}] request rejected after lookup: {error!r} "
                    f"(author={author}, guild={guild_id})")
        return PlayResult(False, error)

    already_in = player.is_active()
    log.info(f"[{source}] {'already connected' if already_in else 'joining'} voice channel "
             f"#{channel.name} ({channel.id})")
    try:
        await asyncio.wait_for(player.connect(channel), timeout=CONNECT_TIMEOUT)
    except PermissionError as e:
        log.warning(f"[{source}] missing voice permissions for #{channel.name}: {e}")
        return PlayResult(False, str(e))
    except (asyncio.TimeoutError, TimeoutError):
        log.error(f"[{source}] voice handshake to #{channel.name} ({channel.id}) timed out "
                  f"after {CONNECT_TIMEOUT:.0f}s - not joining")
        return PlayResult(False, f"I couldn't get into {channel.name} - the voice connection "
                                 f"timed out.")
    except Exception as e:
        log.exception(f"[{source}] failed to join voice channel #{channel.name} "
                      f"({channel.id}): {type(e).__name__}: {e}")
        return PlayResult(False, f"I couldn't join {channel.name}: {e}")
    if not already_in:
        log.info(f"[{source}] connected to #{channel.name}; voice_client="
                 f"{'up' if player.is_active() else 'DOWN (unexpected)'}")

    # Tracks queued by the LLM tool are announced in the model's reply (title + link), so the
    # player loop stays silent for them however long they sit in the queue - one announcement,
    # not two. `!play` is unaffected: its caller deletes its own placeholder and relies on the
    # player loop's now-playing line.
    # For a playlist, only its first track is named in the reply; the rest announce normally.
    # A Spotify playlist's first track has no YouTube link yet (it's matched when it plays), so
    # the reply can't carry one - the player loop announces it instead.
    tracks[0].suppress_announce = (source == "tool" and bool(tracks[0].webpage_url))

    if resolved.playlist is not None:
        # Re-measured now: the queue may have filled up while yt-dlp was busy.
        room = MAX_QUEUE - len(player.queue) if MAX_QUEUE else len(tracks)
        if room <= 0:
            return PlayResult(False, _say("queue_full", limit=MAX_QUEUE))
        overflow = max(0, len(tracks) - room)
        tracks = tracks[:room]

    position = player.enqueue(tracks[0])
    for extra in tracks[1:]:
        player.enqueue(extra)
    player.start()
    track = tracks[0]
    log.info(f"[{source}] queued {len(tracks)} track(s) starting with {track.title!r} at "
             f"position {position} (currently playing: "
             f"{player.current.title if player.current else 'nothing'})")
    started = position == 1 and player.current is None

    if resolved.playlist is not None:
        left_out = [f"{n} {why}" for n, why in (
            (overflow, f"didn't fit in the queue (max {MAX_QUEUE})"),
            (too_long, f"longer than {limit}"),
            (resolved.dead, "unavailable"),
        ) if n]
        return PlayResult(True, _say(
            "playlist_queued",
            count=len(tracks),
            playlist=resolved.playlist,
            skipped=f" Left out: {', '.join(left_out)}." if left_out else "",
            position=position,
            url=query,
        ), started=started, title=track.title, url=track.webpage_url, position=position,
            playlist=resolved.playlist, count=len(tracks))

    # Position 1 with nothing playing means the player loop is about to post its own
    # "now playing" line, so the caller must not repeat it.
    if started:
        return PlayResult(True, f"Now playing: {track.title}", started=True,
                          title=track.title, url=track.webpage_url, position=position)
    return PlayResult(True, _say(
        "queued",
        title=track.title,
        duration=_format_duration(track.duration),
        position=position,
        url=track.webpage_url,
        uploader=track.uploader,
    ), title=track.title, url=track.webpage_url, position=position)


async def _delete_quietly(msg) -> None:
    """Delete a message, ignoring any failure (already gone / no permission)."""
    if msg is None:
        return
    try:
        await msg.delete()
    except Exception:
        pass


async def _cmd_play(message: discord.Message, query: str) -> None:
    if not query:
        await message.reply("Give me something to play: `!play <song name or youtube link>`")
        return

    # Check the cheap things before posting "searching…", so an error doesn't flash a
    # placeholder first.
    error = play_precheck(message)
    if error:
        await message.reply(error)
        return

    status = None
    try:
        status = await message.channel.send(_say("searching", query=query))
    except Exception:
        pass

    result = await enqueue_request(message, query, source="command")
    if result.started and result.playlist is None:
        await _delete_quietly(status)   # the player loop posts "now playing" instead
    else:
        await _edit_or_send(status, message, result.message)


# === !search: offer the top results with buttons to pick one ===

@dataclass
class _Requester:
    """Who a picker button press acts for. enqueue_request only reads author/guild/channel
    from its message, so a press goes down exactly the same path as a typed !play - same
    precheck, limits, channel choice and logging."""
    author: discord.abc.User
    guild: discord.Guild
    channel: discord.abc.Messageable


def _search_line(number: int, entry: dict) -> str:
    title = discord.utils.escape_markdown((entry.get("title") or "Unknown title")[:90])
    channel = entry.get("channel") or entry.get("uploader") or ""
    line = f"**{number}.** {title} [{_format_duration(entry.get('duration'))}]"
    if channel:
        line += f" · {discord.utils.escape_markdown(channel)}"
    if _too_long(entry.get("duration")):
        line += " ⛔ too long"
    return line


class SearchPicker(discord.ui.View):
    """Numbered buttons under a list of search results. Only the person who searched can pick;
    results over the duration limit get a disabled button. Picking one queues it through
    enqueue_request, the same path as !play."""

    def __init__(self, query: str, entries: list[dict], requester_id: int, source: str):
        super().__init__(timeout=SEARCH_PICKER_TIMEOUT)
        self.query = query
        self.entries = entries
        self.requester_id = requester_id
        self.source = source
        self.message: Optional[discord.Message] = None
        self._done = False   # a fast double-click must not queue the track twice
        for index, entry in enumerate(entries):
            button = discord.ui.Button(label=str(index + 1), style=discord.ButtonStyle.primary,
                                       disabled=_too_long(entry.get("duration")))
            button.callback = self._picker_for(index)
            self.add_item(button)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel.callback = self._cancel
        self.add_item(cancel)

    def render(self) -> str:
        lines = [_say("search_results", query=self.query)]
        lines += [_search_line(i, e) for i, e in enumerate(self.entries, start=1)]
        return "\n".join(lines)[:1900]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.requester_id:
            return True
        await interaction.response.send_message(
            "Only whoever searched can pick from this one — try `!search` yourself.",
            ephemeral=True)
        return False

    def _finish(self) -> bool:
        """Close the picker. False if it was already closed (by another click or the timer)."""
        if self._done:
            return False
        self._done = True
        self.stop()
        return True

    def _picker_for(self, index: int):
        async def callback(interaction: discord.Interaction) -> None:
            await self._pick(interaction, index)
        return callback

    async def _pick(self, interaction: discord.Interaction, index: int) -> None:
        if not self._finish():
            await interaction.response.defer()
            return
        entry = self.entries[index]
        title = discord.utils.escape_markdown(entry.get("title") or "that one")
        # Answer the interaction first (Discord allows 3s); the lookup below takes longer.
        await interaction.response.edit_message(
            content=f"🔎 “{self.query}” → **{title}**", view=None)
        log.info(f"[{self.source}] {interaction.user} picked #{index + 1} "
                 f"{entry.get('title')!r} for {self.query!r}")
        try:
            result = await enqueue_request(
                _Requester(interaction.user, interaction.guild, interaction.channel),
                _entry_url(entry), source=self.source)
        except Exception as e:
            log.exception(f"[{self.source}] queueing a picked search result failed")
            await interaction.followup.send(_say("error", error=str(e)[:200]))
            return
        if not (result.started and result.playlist is None):   # else the player announces it
            await interaction.followup.send(result.message)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        if not self._finish():
            await interaction.response.defer()
            return
        await interaction.response.edit_message(
            content=f"🔎 Search for “{self.query}” cancelled.", view=None)

    async def on_timeout(self) -> None:
        if not self._finish() or self.message is None:
            return
        try:
            await self.message.edit(content=self.render() + "\n*(expired — run `!search` again)*",
                                    view=None)
        except Exception as e:
            log.debug(f"Could not expire search picker: {e}")


@dataclass
class SearchOffer:
    """Outcome of offering a search picker."""
    ok: bool
    message: str                 # error line on failure; a summary of what was offered on success
    entries: list[dict] = field(default_factory=list)


async def offer_search(message: discord.Message, query: str,
                       source: str = "search") -> SearchOffer:
    """Search YouTube and post the top results with buttons to pick one. Used by `!search`
    and the LLM's search_music tool. Nothing is queued until the requester picks."""
    error = play_precheck(message)
    if error:
        return SearchOffer(False, error)
    if _URL_RE.match(query):
        return SearchOffer(False, _say("search_link", query=query))

    log.info(f"[{source}] search {query!r} for {getattr(message.author, 'display_name', '?')}")
    try:
        entries = await asyncio.wait_for(asyncio.to_thread(_blocking_search, query),
                                         timeout=RESOLVE_TIMEOUT)
    except (asyncio.TimeoutError, TimeoutError):
        log.error(f"YouTube search did not answer within {RESOLVE_TIMEOUT}s for {query!r}")
        return SearchOffer(False, f"YouTube took too long to answer (>{RESOLVE_TIMEOUT}s).")
    except Exception as e:
        kind, hint = classify_youtube_error(e)
        log.error(f"Unexpected YouTube response searching {query!r} [{kind}]: "
                  f"{type(e).__name__}: {str(e)[:400]}")
        return SearchOffer(False, _say("youtube_error", query=query, error=hint))
    if not entries:
        return SearchOffer(False, _say("no_results", query=query))

    view = SearchPicker(query, entries, message.author.id, source)
    view.message = await message.reply(view.render(), view=view, mention_author=False)
    return SearchOffer(True, view.render(), entries)


async def _cmd_search(message: discord.Message, query: str) -> None:
    if not query:
        await message.reply("Give me something to look for: `!search <song name>`")
        return
    offer = await offer_search(message, query, source="search")
    if not offer.ok:
        await message.reply(offer.message)


async def _edit_or_send(status, message: discord.Message, text: str) -> None:
    """Update the '🔎 searching…' placeholder if we still have it, else just reply."""
    if status is not None:
        try:
            await status.edit(content=text)
            return
        except Exception:
            pass
    await message.reply(text)


async def _cmd_skip(message: discord.Message, player: GuildPlayer) -> None:
    vc = player.voice
    if not player.is_active() or player.current is None or vc is None:
        await message.reply(_say("nothing_playing"))
        return
    title = player.current.title
    player._skip_requested = True
    vc.stop()  # fires the `after` callback -> the loop moves to the next track
    await message.reply(_say("skipped", title=title))


async def _cmd_stop(message: discord.Message, player: GuildPlayer) -> None:
    vc = player.voice
    if not player.is_active():
        await message.reply(_say("nothing_playing"))
        return
    player.queue.clear()
    player._skip_requested = True
    if vc and (vc.is_playing() or vc.is_paused()):
        vc.stop()
    await message.reply(_say("stopped"))


async def _cmd_leave(message: discord.Message, player: GuildPlayer) -> None:
    if not player.is_active():
        await message.reply("I'm not in a voice channel.")
        return
    await player.disconnect()
    await message.reply(_say("left"))


def render_queue(player: "GuildPlayer", page: int = 1) -> tuple[Optional[str], int, int]:
    """One page of the queue as chat text: (text, page actually shown, page count).

    Text is None when nothing is playing or queued. Numbers are positions in the WHOLE queue
    (page 2 starts at 11), so they're what !move and !remove take. Rendered from the live
    queue every time, so flipping pages always shows the current state.
    """
    queue = list(player.queue)
    if player.current is None and not queue:
        return None, 1, 1
    pages = max(1, -(-len(queue) // QUEUE_PAGE_SIZE))
    page = min(max(1, page), pages)
    lines = []
    if player.current:
        lines.append(f"▶️ **{player.current.title}** "
                     f"[{_format_duration(player.current.duration)}]")
    first = (page - 1) * QUEUE_PAGE_SIZE
    for i, track in enumerate(queue[first:first + QUEUE_PAGE_SIZE], start=first + 1):
        lines.append(f"{i}. {track.title} [{_format_duration(track.duration)}] "
                     f"— {track.requested_by}")
    if not queue:
        lines.append("Nothing queued after this one.")
    elif pages > 1:
        lines.append(f"Page {page}/{pages} · {len(queue)} tracks queued")
    return "\n".join(lines)[:1900], page, pages


class QueuePager(discord.ui.View):
    """◀ ▶ buttons under a !queue page. Anyone can flip pages; each flip re-renders the live
    queue, so it never shows a stale list."""

    def __init__(self, player: "GuildPlayer", page: int):
        super().__init__(timeout=QUEUE_PAGER_TIMEOUT)
        self.player = player
        self.page = page
        self.message: Optional[discord.Message] = None
        self.prev = discord.ui.Button(label="◀", style=discord.ButtonStyle.secondary)
        self.next = discord.ui.Button(label="▶", style=discord.ButtonStyle.secondary)
        self.prev.callback = self._flipper(-1)
        self.next.callback = self._flipper(+1)
        self.add_item(self.prev)
        self.add_item(self.next)

    def sync(self, pages: int) -> None:
        self.prev.disabled = self.page <= 1
        self.next.disabled = self.page >= pages

    def _flipper(self, step: int):
        async def callback(interaction: discord.Interaction) -> None:
            text, self.page, pages = render_queue(self.player, self.page + step)
            if text is None:
                self.stop()
                await interaction.response.edit_message(content=_say("nothing_playing"),
                                                        view=None)
                return
            self.sync(pages)
            await interaction.response.edit_message(content=text,
                                                    view=self if pages > 1 else None)
        return callback

    async def on_timeout(self) -> None:
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except Exception as e:
                log.debug(f"Could not expire queue pager: {e}")


async def _cmd_queue(message: discord.Message, player: GuildPlayer, argument: str = "") -> None:
    page = int(argument) if argument.strip().isdigit() else 1
    text, page, pages = render_queue(player, page)
    if text is None:
        await message.reply(_say("nothing_playing"))
        return
    if pages == 1:
        await message.reply(text)
        return
    view = QueuePager(player, page)
    view.sync(pages)
    view.message = await message.reply(text, view=view)


_RANGE_RE = re.compile(r"^(\d+)(?:-(\d+))?$")


def parse_positions(argument: str) -> Optional[list[int]]:
    """"3", "2 5", "2, 5", "#4", "4-7" -> sorted unique positions; None if any part isn't one."""
    positions: set[int] = set()
    parts = argument.replace(",", " ").replace("#", "").split()
    if not parts:
        return None
    for part in parts:
        m = _RANGE_RE.match(part)
        if not m:
            return None
        low = int(m.group(1))
        high = int(m.group(2)) if m.group(2) else low
        if high < low:
            low, high = high, low
        positions.update(range(low, high + 1))
    return sorted(positions)


def remove_from_queue(queue: list, positions: list[int]) -> tuple[list, Optional[str]]:
    """Remove the tracks at these 1-based positions. All or nothing: if any position doesn't
    exist the queue is left alone. Returns (removed tracks in queue order, error line)."""
    if not queue:
        return [], "The queue's empty — nothing to remove."
    missing = [p for p in positions if not 1 <= p <= len(queue)]
    if missing:
        return [], (f"There's no #{missing[0]} in the queue (it has {len(queue)}). "
                    f"Nothing was removed.")
    removed = [queue[p - 1] for p in positions]
    for p in sorted(positions, reverse=True):
        del queue[p - 1]
    return removed, None


async def _cmd_remove(message: discord.Message, player: GuildPlayer, argument: str) -> None:
    positions = parse_positions(argument)
    if positions is None:
        await message.reply("Usage: `!remove <n>` — numbers as `!queue` shows them, e.g. "
                            "`!remove 3`, `!remove 2 5` or `!remove 4-7`.")
        return
    removed, error = remove_from_queue(player.queue, positions)
    if error:
        await message.reply(error)
        return
    log.info(f"{message.author} removed {len(removed)} track(s) at {positions} "
             f"in guild {player.guild.id}")
    if len(removed) == 1:
        await message.reply(_say("removed", title=removed[0].title))
        return
    names = ", ".join(f"**{t.title}**" for t in removed[:5])
    more = f" and {len(removed) - 5} more" if len(removed) > 5 else ""
    await message.reply(f"🗑️ Removed {len(removed)} tracks: {names}{more}."[:1900])


def move_in_queue(queue: list, src: int, dst: int) -> Optional[str]:
    """Move queue[src-1] to position dst (both 1-based, as !queue numbers them). Returns an
    error line, or None on success. A `to` past the end means "last"."""
    if not queue:
        return "The queue's empty — nothing to move."
    if not 1 <= src <= len(queue):
        return f"There's no #{src} in the queue (it has {len(queue)})."
    if dst < 1:
        return "Positions start at 1."
    queue.insert(min(dst, len(queue)) - 1, queue.pop(src - 1))
    return None


async def _cmd_move(message: discord.Message, player: GuildPlayer, argument: str) -> None:
    numbers = argument.replace("#", " ").split()
    if not 1 <= len(numbers) <= 2 or not all(n.isdigit() for n in numbers):
        await message.reply("Usage: `!move <from> [to]` — positions as `!queue` shows them, "
                            "e.g. `!move 5 1`. Leave out `to` to make it play next.")
        return
    src = int(numbers[0])
    dst = int(numbers[1]) if len(numbers) == 2 else 1
    error = move_in_queue(player.queue, src, dst)
    if error:
        await message.reply(error)
        return
    position = min(dst, len(player.queue))
    track = player.queue[position - 1]
    log.info(f"{message.author} moved {track.title!r} from #{src} to #{position} "
             f"in guild {player.guild.id}")
    await message.reply(_say("moved", title=track.title, position=position))


async def _cmd_nowplaying(message: discord.Message, player: GuildPlayer) -> None:
    track = player.current
    if track is None:
        await message.reply(_say("nothing_playing"))
        return
    await message.reply(
        f"🎶 **{track.title}** [{_format_duration(track.duration)}] "
        f"— requested by {track.requested_by}\n{track.webpage_url}"
    )


_UNIT_TIME_RE = re.compile(r"(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s?)?")


def parse_timestamp(text: str) -> Optional[int]:
    """Seconds from "1:23", "1:02:03", "90", "1m30s", "2h5m"... or None if it isn't a time."""
    text = (text or "").strip().lower()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        if len(parts) > 3 or not all(p.isdigit() for p in parts):
            return None
        if any(int(p) >= 60 for p in parts[1:]):
            return None
        total = 0
        for part in parts:
            total = total * 60 + int(part)
        return total
    m = _UNIT_TIME_RE.fullmatch(text)
    if not m or not any(m.groups()):
        return None
    hours, minutes, seconds = (int(g or 0) for g in m.groups())
    return hours * 3600 + minutes * 60 + seconds


async def _cmd_timestamp(message: discord.Message, player: GuildPlayer, argument: str) -> None:
    track = player.current
    if not player.is_active() or track is None:
        await message.reply(_say("nothing_playing"))
        return
    seconds = parse_timestamp(argument)
    if seconds is None:
        await message.reply("Give me a time to jump to: `!timestamp 1:23` (or `90`, `1m30s`).")
        return
    if track.duration is None:
        await message.reply("That one's a livestream — there's nowhere to jump to.")
        return
    if seconds >= track.duration:
        await message.reply(f"**{track.title}** is only {_format_duration(track.duration)} long.")
        return
    player.seek(seconds)
    await message.reply(_say("seeked", title=track.title,
                             time=_format_duration(seconds) if seconds else "0:00"))


async def _cmd_pause(message: discord.Message, player: GuildPlayer) -> None:
    vc = player.voice
    if vc is None or not vc.is_playing():
        await message.reply(_say("nothing_playing"))
        return
    vc.pause()
    await message.reply(_say("paused"))


async def _cmd_resume(message: discord.Message, player: GuildPlayer) -> None:
    vc = player.voice
    if vc is None or not vc.is_paused():
        await message.reply("Nothing's paused.")
        return
    vc.resume()
    await message.reply(_say("resumed"))


# === Events ===

async def handle_voice_state_update(client: discord.Client, member: discord.Member,
                                    before: discord.VoiceState,
                                    after: discord.VoiceState) -> None:
    """Leave when the last human leaves our channel, and clean up if we get disconnected."""
    guild = member.guild
    player = _players.get(guild.id)
    if player is None:
        return

    # We were moved out / kicked from voice: tear the player down.
    if member.id == client.user.id and after.channel is None:
        await player.disconnect()
        return

    if not LEAVE_WHEN_ALONE or not player.is_active():
        return
    channel = player.voice.channel
    if before.channel != channel or after.channel == channel:
        return  # not someone leaving our channel
    if not any(not m.bot for m in channel.members):
        await player.disconnect()


async def shutdown() -> None:
    """Disconnect every guild player (used when the bot is closing)."""
    for player in list(_players.values()):
        await player.disconnect()
    _players.clear()
