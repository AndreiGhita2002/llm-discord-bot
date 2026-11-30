#!/usr/bin/env python3
"""
Tests for Spotify links, the !search picker and the over-length fallback. No network, no
Discord, no yt-dlp calls:

    uv run python evals/test_music.py

Spotify's embed page and YouTube's search results are replaced with canned data shaped like
the real responses (captured 2026-11-17). The matcher cases use the actual top-5 results
YouTube returned for those tracks on that date, so they check the scoring against what the
bot really sees, not an idealised list.
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import spotify  # noqa: E402
import voice  # noqa: E402

CHECKS = []


def check(fn):
    CHECKS.append(fn)
    return fn


def embed_page(page_props: dict) -> str:
    data = {"props": {"pageProps": page_props}}
    return (f'<html><head></head><body><script id="__NEXT_DATA__" type="application/json">'
            f'{json.dumps(data)}</script></body></html>')


def entity_page(entity: dict) -> str:
    return embed_page({"state": {"data": {"entity": entity}}})


def yt(title, duration, channel, vid="x"):
    return {"id": vid, "url": f"https://www.youtube.com/watch?v={vid}", "ie_key": "Youtube",
            "title": title, "duration": duration, "channel": channel}


# === Link parsing ===

@check
async def spotify_links_are_recognised_in_every_shape():
    tid = "003vvx7Niy0yvhvHt4a68B"
    for link, kind in [
        (f"https://open.spotify.com/track/{tid}", "track"),
        (f"https://open.spotify.com/track/{tid}?si=abc123", "track"),
        (f"https://open.spotify.com/intl-de/track/{tid}", "track"),
        (f"https://open.spotify.com/embed/playlist/{tid}", "playlist"),
        (f"https://open.spotify.com/album/{tid}", "album"),
        (f"spotify:track:{tid}", "track"),
    ]:
        assert spotify.is_spotify_link(link), link
        assert spotify.parse_link(link) == (kind, tid), (link, spotify.parse_link(link))
    assert spotify.is_spotify_link("https://spotify.link/AbCdEf123")
    assert spotify.parse_link("https://spotify.link/AbCdEf123") is None   # needs a fetch


@check
async def other_links_and_phrases_are_not_spotify():
    for text in ["https://www.youtube.com/watch?v=abc", "mr brightside",
                 "https://open.spotify.com/artist/003vvx7Niy0yvhvHt4a68B",   # not playable
                 "https://open.spotify.com/track/short"]:
        assert not spotify.is_spotify_link(text), text


# === Embed parsing ===

@check
async def a_track_embed_gives_title_artists_and_duration():
    item = spotify.parse_embed(entity_page({
        "name": "Mr. Brightside", "title": "Mr. Brightside", "duration": 222973,
        "artists": [{"name": "The Killers"}], "uri": "spotify:track:003vvx7Niy0yvhvHt4a68B",
    }), "track")
    assert item.kind == "track" and len(item.tracks) == 1
    t = item.tracks[0]
    assert (t.title, t.artists, t.duration) == ("Mr. Brightside", ["The Killers"], 223)
    assert t.query == "The Killers - Mr. Brightside"
    assert t.display == "The Killers - Mr. Brightside"


@check
async def a_playlist_embed_splits_artists_and_drops_unplayable_entries():
    item = spotify.parse_embed(entity_page({
        "name": "Today's Top Hits", "trackList": [
            {"title": "BbY WOW", "subtitle": "KAROL G,\xa0Judeline,\xa0rusowsky",
             "duration": 225834, "isPlayable": True},
            {"title": "Gone", "subtitle": "Nobody", "duration": 1000, "isPlayable": False},
            {"title": "", "subtitle": "Nobody", "duration": 1000},
            {"title": "Housewife", "subtitle": "Tate McRae", "duration": 208810},
        ],
    }), "playlist")
    assert item.name == "Today's Top Hits"
    assert [t.title for t in item.tracks] == ["BbY WOW", "Housewife"]
    assert item.tracks[0].artists == ["KAROL G", "Judeline", "rusowsky"]
    assert item.tracks[0].query == "KAROL G - BbY WOW"   # lead artist only
    assert item.unplayable == 2


@check
async def a_missing_or_changed_page_is_a_readable_error_not_a_crash():
    cases = [
        (embed_page({"status": 404, "title": "Page not found"}), "doesn't exist"),
        ("<html>no data here</html>", "format may have changed"),
        (embed_page({"state": {}}), "format may have changed"),
    ]
    for html, expected in cases:
        try:
            spotify.parse_embed(html, "track")
        except spotify.SpotifyError as e:
            assert expected in str(e), str(e)
        else:
            raise AssertionError(f"no SpotifyError for {html[:60]!r}")


# === Matching (real YouTube results, 2026-11-17) ===

def sp(title, artist, seconds):
    return spotify.SpotifyTrack(title=title, artists=[artist], duration=seconds)


@check
async def matcher_prefers_the_studio_length_over_the_music_video():
    pick = spotify.pick_match(sp("Mr. Brightside", "The Killers", 223), [
        yt("Mr. Brightside", 223, "TheKillersMusic", "a"),
        yt("Mr. Brightside HQ (The Killers)", 224, "Dank Music Channel", "b"),
        yt("The Killers - Mr. Brightside (Official Music Video)", 228, "TheKillersMusic", "c"),
        yt("The Killers - Mr Brightside (Lyrics)", 224, "Lost Panda", "d"),
        yt("Mr. Brightside (Original Demo)", 263, "TheKillersMusic", "e"),
    ])
    assert pick["id"] == "a", pick


@check
async def matcher_skips_a_long_official_video_for_an_exact_length_upload():
    pick = spotify.pick_match(sp("Stop The Wedding!", "Ashe", 199), [
        yt("Ashe - Stop The Wedding! (Official Video)", 209, "Ashe", "video"),
        yt("Ashe - Stop The Wedding!", 200, "LatinHype", "audio"),
        yt("Ashe - Stop The Wedding! (Lyrics)", 199, "MAYELEVRSE", "lyrics"),
        yt("Ashe - Stop The Wedding! (Live In-Studio)", 202, "Ashe", "live"),
    ])
    assert pick["id"] in ("audio", "lyrics"), pick


@check
async def matcher_avoids_variants_the_spotify_title_does_not_have():
    pick = spotify.pick_match(sp("Housewife", "Tate McRae", 209), [
        yt("Housewife (Slowed + Reverb)", 209, "SlowedVibes", "slowed"),
        yt("Tate McRae - Housewife (Live)", 209, "Tate McRae", "live"),
        yt("Tate McRae - Housewife (Lyrics)", 209, "7clouds", "real"),
    ])
    assert pick["id"] == "real", pick
    # ...but a Spotify track that IS live matches a live upload.
    pick = spotify.pick_match(sp("Housewife - Live", "Tate McRae", 209), [
        yt("Tate McRae - Housewife (Lyrics)", 190, "7clouds", "studio"),
        yt("Tate McRae - Housewife (Live)", 209, "Tate McRae", "live"),
    ])
    assert pick["id"] == "live", pick


@check
async def matcher_returns_none_only_without_results():
    assert spotify.pick_match(sp("x", "y", 100), []) is None
    assert spotify.pick_match(sp("x", "y", 100), [yt("totally different", 999, "z")]) is not None


# === Over-length fallback for !play ===

class FakeYDL:
    """Stands in for yt_dlp.YoutubeDL: records the full resolve, serves canned search hits."""
    search_hits: list = []
    resolved: list = []
    failures: dict = {}   # watch URL -> exception its full resolve raises
    music_hits: list = []  # YouTube Music song search results
    music_searches: list = []
    yt_searches: list = []
    durations: dict = {}   # watch URL -> duration its full resolve reports (default 200)
    infos: dict = {}       # watch URL -> extra fields its full resolve reports (title, uploader)

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, target, download=False):
        if target.startswith("ytsearch"):
            FakeYDL.yt_searches.append(target)
            return {"entries": list(FakeYDL.search_hits)}
        if target.startswith("https://music.youtube.com/search"):
            FakeYDL.music_searches.append(target)
            return {"entries": list(FakeYDL.music_hits)}
        FakeYDL.resolved.append(target)
        if target in FakeYDL.failures:
            raise FakeYDL.failures[target]
        return {"title": target, "url": "media://" + target,
                "duration": FakeYDL.durations.get(target, 200), **FakeYDL.infos.get(target, {}),
                "webpage_url": target}


def with_fake_ytdlp(hits, failures=None, music_hits=None, durations=None):
    FakeYDL.search_hits, FakeYDL.resolved, FakeYDL.failures = hits, [], dict(failures or {})
    FakeYDL.music_hits, FakeYDL.music_searches, FakeYDL.yt_searches = list(music_hits or []), [], []
    FakeYDL.durations = dict(durations or {})
    # A resolved Music hit reports its real title and artist, as yt-dlp's would.
    FakeYDL.infos = {f"https://www.youtube.com/watch?v={h['id']}":
                     {"title": h["title"], "uploader": h.get("artist", "")}
                     for h in FakeYDL.music_hits}
    voice.yt_dlp = SimpleNamespace(YoutubeDL=FakeYDL)


@check
async def play_skips_a_top_hit_over_the_length_limit():
    voice.MAX_DURATION_MINUTES = 60
    with_fake_ytdlp([yt("Song 10 hour loop", 36000, "Loops", "loop"),
                     yt("Song", 200, "Artist", "song")])
    voice._blocking_resolve("song")
    assert FakeYDL.resolved == ["https://www.youtube.com/watch?v=song"], FakeYDL.resolved


@check
async def play_takes_the_top_hit_when_it_fits():
    voice.MAX_DURATION_MINUTES = 60
    with_fake_ytdlp([yt("Song", 200, "Artist", "first"), yt("Song again", 210, "B", "second")])
    voice._blocking_resolve("song")
    assert FakeYDL.resolved == ["https://www.youtube.com/watch?v=first"]


@check
async def play_falls_back_to_the_top_hit_when_nothing_fits_so_it_is_refused_normally():
    voice.MAX_DURATION_MINUTES = 60
    with_fake_ytdlp([yt("Loop A", 36000, "L", "a"), yt("Loop B", 40000, "L", "b")])
    voice._blocking_resolve("song")
    assert FakeYDL.resolved == ["https://www.youtube.com/watch?v=a"]


AGE_GATE = Exception("ERROR: [youtube] mv: Sign in to confirm your age. Use --cookies ...")
BOT_CHECK = Exception("ERROR: [youtube] mv: Sign in to confirm you're not a bot.")


def watch(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


@check
async def play_skips_an_age_restricted_top_hit():
    # Explicit songs: the official video is age-gated, the audio upload usually isn't.
    voice.MAX_DURATION_MINUTES = 60
    with_fake_ytdlp([yt("Song (Official Video)", 200, "Artist", "mv"),
                     yt("Song (Audio)", 200, "Artist", "audio")],
                    failures={watch("mv"): AGE_GATE})
    info = voice._blocking_resolve("song")
    assert info["webpage_url"] == watch("audio"), info
    assert FakeYDL.resolved == [watch("mv"), watch("audio")], FakeYDL.resolved


@check
async def a_bot_check_fails_at_once_instead_of_trying_every_result():
    voice.MAX_DURATION_MINUTES = 60
    with_fake_ytdlp([yt("Song", 200, "A", "mv"), yt("Song (Audio)", 200, "A", "audio")],
                    failures={watch("mv"): BOT_CHECK})
    try:
        voice._blocking_resolve("song")
    except Exception as exc:
        assert exc is BOT_CHECK, exc
    else:
        raise AssertionError("expected the bot check to be raised")
    assert FakeYDL.resolved == [watch("mv")], FakeYDL.resolved


@check
async def when_every_result_is_age_restricted_the_age_gate_is_reported():
    voice.MAX_DURATION_MINUTES = 60
    with_fake_ytdlp([yt("Song", 200, "A", "a"), yt("Song (Audio)", 200, "A", "b")],
                    failures={watch("a"): AGE_GATE, watch("b"): AGE_GATE})
    try:
        voice._blocking_resolve("song")
    except Exception as exc:
        assert voice.classify_youtube_error(exc)[0] == "age-gated", exc
    else:
        raise AssertionError("expected the age gate to be raised")


def music_hit(title, video_id, artist=""):
    """Shaped like a flat YouTube Music song result: title and id, no duration or channel.
    (`artist` isn't in the flat entry - the fake reports it when the hit is resolved.)"""
    return {"id": video_id, "title": title, "ie_key": "Youtube", "artist": artist,
            "url": f"https://music.youtube.com/watch?v={video_id}"}


@check
async def youtube_music_is_searched_first():
    with_fake_ytdlp([yt("Song (Official Video)", 200, "Artist", "mv")],
                    music_hits=[music_hit("Song", "track")])
    info = voice._blocking_resolve("song")
    assert FakeYDL.resolved == [watch("track")], FakeYDL.resolved   # www link, not music.
    assert info["webpage_url"] == watch("track"), info
    assert FakeYDL.yt_searches == [], FakeYDL.yt_searches   # YouTube never asked


@check
async def youtube_is_searched_when_youtube_music_has_nothing():
    with_fake_ytdlp([yt("Some video", 200, "Channel", "vid")], music_hits=[])
    voice._blocking_resolve("a podcast episode")
    assert FakeYDL.resolved == [watch("vid")], FakeYDL.resolved


@check
async def youtube_is_searched_when_every_youtube_music_hit_is_age_restricted():
    with_fake_ytdlp([yt("Song (Audio)", 200, "Artist", "audio")],
                    music_hits=[music_hit("Song", "gated")], failures={watch("gated"): AGE_GATE})
    voice._blocking_resolve("song")
    assert FakeYDL.resolved == [watch("gated"), watch("audio")], FakeYDL.resolved


@check
async def an_over_long_youtube_music_hit_gives_way_to_the_next():
    # Music results have no length until resolved, so the limit is checked after resolving.
    voice.MAX_DURATION_MINUTES = 60
    with_fake_ytdlp([], music_hits=[music_hit("Song (10 hours)", "loop"), music_hit("Song", "s")],
                    durations={watch("loop"): 36000})
    info = voice._blocking_resolve("song")
    assert info["webpage_url"] == watch("s"), info


@check
async def a_youtube_music_hit_that_doesnt_match_gives_way_to_the_youtube_video():
    # Music nearly always returns SOME song; a video search must still get the video.
    with_fake_ytdlp([yt("Fallen Kingdom - A Minecraft Parody", 300, "CaptainSparklez", "fk")],
                    music_hits=[music_hit("Biome - Minecraft Parody", "biome", "ItsAllMinecraft")])
    info = voice._blocking_resolve("minecraft parody fallen kingdom")
    assert info["webpage_url"] == watch("fk"), info
    assert FakeYDL.resolved == [watch("biome"), watch("fk")], FakeYDL.resolved


@check
async def the_artist_counts_toward_a_youtube_music_match():
    with_fake_ytdlp([yt("other", 200, "x", "yt")],
                    music_hits=[music_hit("Striptease", "st", "FKA twigs")])
    assert voice._blocking_resolve("striptease twigs")["webpage_url"] == watch("st")
    assert FakeYDL.yt_searches == [], FakeYDL.yt_searches


@check
async def filler_words_and_punctuation_dont_block_a_match():
    with_fake_ytdlp([yt("other", 200, "x", "yt")],
                    music_hits=[music_hit("Mr. Brightside", "mb", "The Killers")])
    assert voice._blocking_resolve("play mr brightside by the killers (official audio)"
                                   )["webpage_url"] == watch("mb")


@check
async def a_non_matching_music_hit_is_the_last_resort_when_youtube_has_nothing():
    # Explicit songs YouTube search hides: a loosely phrased query still finds the track.
    with_fake_ytdlp([], music_hits=[music_hit("Treat Me Like A Slut", "tm", "Kim Petras")])
    assert voice._blocking_resolve("that kim petras slut song")["webpage_url"] == watch("tm")


@check
async def nothing_on_either_search_is_still_no_results():
    with_fake_ytdlp([], music_hits=[])
    try:
        voice._blocking_resolve("asdfghjkl")
    except LookupError:
        pass
    else:
        raise AssertionError("expected LookupError")


@check
async def an_age_restricted_link_is_not_swapped_for_something_else():
    with_fake_ytdlp([], failures={watch("gated"): AGE_GATE})
    try:
        voice._blocking_resolve(watch("gated"))
    except Exception as exc:
        assert exc is AGE_GATE, exc
    else:
        raise AssertionError("expected the age gate to be raised")
    assert FakeYDL.resolved == [watch("gated")], FakeYDL.resolved


@check
async def links_are_resolved_directly_without_a_search():
    with_fake_ytdlp([])
    voice._blocking_resolve("https://www.youtube.com/watch?v=direct")
    assert FakeYDL.resolved == ["https://www.youtube.com/watch?v=direct"]


# === Spotify -> queued tracks ===

def fake_spotify(item):
    spotify_fetch = spotify.fetch
    spotify.fetch = lambda target: item
    return spotify_fetch


@check
async def a_spotify_track_is_matched_and_resolved_immediately():
    voice.MAX_DURATION_MINUTES = 60
    with_fake_ytdlp([yt("The Killers - Mr. Brightside (Official Music Video)", 228, "K", "mv"),
                     yt("Mr. Brightside", 223, "TheKillersMusic", "audio")])
    real = fake_spotify(spotify.SpotifyItem("track", "Mr. Brightside",
                                            [sp("Mr. Brightside", "The Killers", 223)]))
    try:
        resolved = await voice.resolve_request("https://open.spotify.com/track/"
                                               "003vvx7Niy0yvhvHt4a68B", "andrei")
    finally:
        spotify.fetch = real
    assert resolved.playlist is None
    track = resolved.tracks[0]
    assert track.webpage_url == "https://www.youtube.com/watch?v=audio", track.webpage_url
    assert track.stream_url and track.title == "The Killers - Mr. Brightside"


@check
async def a_spotify_playlist_queues_lazily_and_matches_on_play():
    with_fake_ytdlp([yt("Housewife", 209, "Tate McRae - Topic", "hw")])
    real = fake_spotify(spotify.SpotifyItem(
        "playlist", "Hits", [sp("Housewife", "Tate McRae", 209), sp("Other", "Someone", 180)],
        unplayable=1))
    try:
        resolved = await voice.resolve_request("https://open.spotify.com/playlist/"
                                               "37i9dQZF1DXcBWIGoYBM5M", "andrei")
    finally:
        spotify.fetch = real
    assert resolved.playlist == "Hits" and resolved.dead == 1
    assert [t.webpage_url for t in resolved.tracks] == ["", ""]   # no searches up front
    assert FakeYDL.resolved == []
    await voice._refresh_stream_url(resolved.tracks[0])   # what the player does at its turn
    assert resolved.tracks[0].webpage_url == "https://www.youtube.com/watch?v=hw"
    assert resolved.tracks[0].stream_url


# === !search picker ===

class FakeResponse:
    def __init__(self):
        self.edits, self.deferred, self.sent = [], 0, []

    async def edit_message(self, **kw):
        self.edits.append(kw)

    async def defer(self):
        self.deferred += 1

    async def send_message(self, text, **kw):
        self.sent.append((text, kw))


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, text, **kw):
        self.sent.append(text)


def interaction(user_id=1):
    return SimpleNamespace(user=SimpleNamespace(id=user_id, display_name="andrei"),
                           guild=SimpleNamespace(id=9), channel=SimpleNamespace(id=5),
                           response=FakeResponse(), followup=FakeFollowup())


def picker(entries):
    return voice.SearchPicker("song", entries, requester_id=1, source="search")


async def with_fake_enqueue(fn):
    calls = []

    async def fake_enqueue(message, query, source="command"):
        calls.append((message, query, source))
        return voice.PlayResult(True, "➕ Queued it", position=2)

    real, voice.enqueue_request = voice.enqueue_request, fake_enqueue
    try:
        await fn()
    finally:
        voice.enqueue_request = real
    return calls


@check
async def picking_a_result_queues_it_through_enqueue_request_once():
    voice.MAX_DURATION_MINUTES = 60
    view = picker([yt("A", 100, "c", "a"), yt("B", 100, "c", "b")])
    first, second = interaction(), interaction()

    async def clicks():
        await view._pick(first, 1)
        await view._pick(second, 0)   # a double click must not queue a second track

    calls = await with_fake_enqueue(clicks)
    assert len(calls) == 1, calls
    requester, query, source = calls[0]
    assert query == "https://www.youtube.com/watch?v=b" and source == "search"
    assert requester.author is first.user and requester.guild is first.guild
    assert first.response.edits and first.response.edits[0]["view"] is None
    assert first.followup.sent == ["➕ Queued it"]
    assert second.response.deferred == 1


@check
async def only_the_searcher_can_pick():
    view = picker([yt("A", 100, "c", "a")])
    stranger = interaction(user_id=2)
    assert await view.interaction_check(stranger) is False
    assert stranger.response.sent and stranger.response.sent[0][1].get("ephemeral")
    assert await view.interaction_check(interaction(user_id=1)) is True


@check
async def over_long_results_get_a_disabled_button():
    voice.MAX_DURATION_MINUTES = 60
    view = picker([yt("Short", 100, "c", "a"), yt("Loop", 36000, "c", "b")])
    buttons = [c for c in view.children if c.label in ("1", "2")]
    assert [b.disabled for b in buttons] == [False, True]
    assert "too long" in view.render().splitlines()[2]


@check
async def search_rejects_links():
    voice.ENABLED = True
    real_reason, real_target = voice._unavailable_reason, voice._target_channel
    voice._unavailable_reason = lambda: None
    voice._target_channel = lambda m: (SimpleNamespace(name="vc"), None)
    try:
        msg = SimpleNamespace(guild=SimpleNamespace(id=777), author=SimpleNamespace(id=1))
        offer = await voice.offer_search(msg, "https://youtu.be/abc")
    finally:
        voice._unavailable_reason, voice._target_channel = real_reason, real_target
    assert not offer.ok and "!play" in offer.message


# === YouTube error classification ===

@check
async def an_age_restricted_video_is_not_mistaken_for_a_bot_check():
    # Verbatim from production (2026-11-17), where it was filed under bot-check.
    age = ("ERROR: [youtube] oI3DF7IUO2w: Sign in to confirm your age. This video may be "
           "inappropriate for some users. Use --cookies-from-browser or --cookies for the "
           "authentication.")
    assert voice.classify_youtube_error(Exception(age))[0] == "age-gated"
    for apostrophe in ("'", "’"):
        bot = (f"ERROR: [youtube] abc: Sign in to confirm you{apostrophe}re not a bot. Use "
               f"--cookies-from-browser or --cookies for the authentication.")
        assert voice.classify_youtube_error(Exception(bot))[0] == "bot-check", apostrophe


# === Limits off by default ===

@check
async def no_queue_or_length_limit_by_default():
    voice.configure({})
    assert voice.MAX_QUEUE == 0 and voice.MAX_DURATION_MINUTES == 0
    assert not voice._too_long(10 * 3600)
    real_reason, real_target = voice._unavailable_reason, voice._target_channel
    voice._unavailable_reason = lambda: None
    voice._target_channel = lambda m: (SimpleNamespace(name="vc"), None)
    guild = SimpleNamespace(id=4242, voice_client=None)
    voice._player_for(guild).queue.extend([object()] * 500)
    try:
        assert voice.play_precheck(SimpleNamespace(guild=guild)) is None
    finally:
        voice._unavailable_reason, voice._target_channel = real_reason, real_target
        voice._players.pop(4242, None)


# === !timestamp ===

@check
async def timestamps_parse_in_every_common_shape():
    for text, seconds in [("1:23", 83), ("01:02:03", 3723), ("90", 90), ("0", 0),
                          ("1m30s", 90), ("1m30", 90), ("2m", 120), ("1h2m3s", 3723),
                          (" 45s ", 45)]:
        assert voice.parse_timestamp(text) == seconds, (text, voice.parse_timestamp(text))
    for text in ["", "abc", "1:75", "1:2:3:4", "-5", "1.5", "m"]:
        assert voice.parse_timestamp(text) is None, text


class FakeVC:
    def __init__(self):
        self.stops = 0

    def is_connected(self):
        return True

    def is_playing(self):
        return True

    def is_paused(self):
        return False

    def stop(self):
        self.stops += 1


async def play_scripted(script, seek_while_loading=None):
    """Run GuildPlayer._play with each stream attempt scripted. `script` items are called with
    the player and return (seconds played, failure). Returns [(offset, announce), ...]."""
    player = voice.GuildPlayer(SimpleNamespace(id=1, voice_client=FakeVC()))
    calls = []

    async def fake_stream_once(vc, track, offset, announce):
        calls.append((offset, announce))
        return script[len(calls) - 1](player)

    async def fake_refresh(track, force=False):
        if seek_while_loading is not None and not calls:
            player.seek(seek_while_loading)

    real_refresh, real_backoff = voice._refresh_stream_url, voice.RETRY_BACKOFF
    voice._refresh_stream_url, voice.RETRY_BACKOFF = fake_refresh, 0
    player._stream_once = fake_stream_once
    try:
        await player._play(voice.Track("t", "https://youtu.be/t", 300, "media://t"))
    finally:
        voice._refresh_stream_url, voice.RETRY_BACKOFF = real_refresh, real_backoff
    return calls, player


def seek_to(seconds, played=10.0):
    def step(player):
        player.seek(seconds)   # the user types !timestamp while this attempt plays
        return played, ""
    return step


def finish(player):
    return 200.0, ""


def drop(player):
    return 5.0, "the stream dropped"


@check
async def timestamp_restarts_the_stream_at_the_target_without_reannouncing():
    calls, player = await play_scripted([seek_to(90), finish])
    assert calls == [(0.0, True), (90.0, False)], calls
    assert player.voice.stops == 1


@check
async def timestamp_while_loading_starts_there():
    calls, _ = await play_scripted([finish], seek_while_loading=60)
    assert calls == [(60.0, True)], calls


@check
async def a_seek_does_not_use_up_a_retry():
    voice.STREAM_RETRIES = 2   # 3 attempts
    calls, _ = await play_scripted([drop, seek_to(100), drop, drop, finish])
    # drop (1 failure) -> retry: seek -> restart at 100 (not a failure) -> drop (2) -> drop (3)
    # -> give up. Without the seek exemption it would have given up one stream earlier.
    assert len(calls) == 4, calls
    assert calls[2][0] == 100.0, calls
    assert [a for _, a in calls] == [True, False, False, False]


# === !move ===

@check
async def move_reorders_the_queue_by_its_displayed_numbers():
    q = list("ABCDE")
    assert voice.move_in_queue(q, 5, 1) is None and q == list("EABCD")
    q = list("ABCDE")
    assert voice.move_in_queue(q, 1, 3) is None and q == list("BCADE")
    q = list("ABCDE")
    assert voice.move_in_queue(q, 2, 99) is None and q == list("ACDEB")   # past the end = last
    q = list("ABC")
    assert voice.move_in_queue(q, 2, 2) is None and q == list("ABC")


@check
async def move_rejects_positions_that_do_not_exist_and_leaves_the_queue_alone():
    q = list("ABC")
    for src, dst in [(0, 1), (4, 1), (2, 0)]:
        assert voice.move_in_queue(q, src, dst), (src, dst)
        assert q == list("ABC")
    assert "empty" in voice.move_in_queue([], 1, 1)


@check
async def move_command_parses_its_arguments():
    replies = []
    msg = SimpleNamespace(author="andrei", reply=lambda text: _record(replies, text))
    player = SimpleNamespace(queue=[voice.Track(t, "", 100, "") for t in "ABCD"],
                             guild=SimpleNamespace(id=1))
    await voice._cmd_move(msg, player, "#4 2")
    assert [t.title for t in player.queue] == list("ADBC"), [t.title for t in player.queue]
    await voice._cmd_move(msg, player, "3")   # no `to`: play next
    assert [t.title for t in player.queue] == list("BADC")
    await voice._cmd_move(msg, player, "two to one")
    assert "Usage" in replies[-1] and [t.title for t in player.queue] == list("BADC")


# === Command routing, !queue paging, !remove ===

@check
async def short_aliases_route_to_the_right_command():
    for text, command in [("!s", "s"), ("!skip", "skip"), ("!search abba", "search"),
                          ("!stop", "stop"), ("!wp", "wp"), ("!whatsplaying", "whatsplaying"),
                          ("!np", "np"), ("!remove 3", "remove"), ("!queue 2", "queue"),
                          ("!p song", "p"), ("!pause", "pause")]:
        m = voice._CMD_RE.match(text)
        assert m and m.group(1) == command, (text, m and m.group(1))
    for text in ["!sing", "!wpx", "!removeall", "!spotify"]:
        assert not voice._CMD_RE.match(text), text


def queue_player(n, current=True):
    return SimpleNamespace(
        queue=[voice.Track(f"T{i}", "", 100, "", requested_by="a") for i in range(1, n + 1)],
        current=voice.Track("NOW", "", 200, "") if current else None,
        guild=SimpleNamespace(id=1))


@check
async def queue_pages_number_by_position_in_the_whole_queue():
    player = queue_player(25)
    text, page, pages = voice.render_queue(player, 2)
    assert (page, pages) == (2, 3)
    lines = text.splitlines()
    assert lines[0].startswith("▶️ **NOW**")
    assert lines[1].startswith("11. T11") and lines[10].startswith("20. T20"), lines
    assert lines[-1] == "Page 2/3 · 25 tracks queued"
    assert voice.render_queue(player, 99)[1] == 3      # clamped to the last page
    assert voice.render_queue(player, 0)[1] == 1


@check
async def a_short_queue_has_no_page_footer_and_an_empty_one_says_so():
    text, _, pages = voice.render_queue(queue_player(3))
    assert pages == 1 and "Page" not in text
    assert "Nothing queued" in voice.render_queue(queue_player(0))[0]
    assert voice.render_queue(queue_player(0, current=False))[0] is None


@check
async def queue_buttons_flip_pages_and_show_the_live_queue():
    player = queue_player(25)
    view = voice.QueuePager(player, 1)
    view.sync(3)
    assert view.prev.disabled and not view.next.disabled
    click = interaction()
    await view.next.callback(click)
    assert view.page == 2 and "11. T11" in click.response.edits[-1]["content"]
    assert not view.prev.disabled
    del player.queue[10:]            # the queue shrank to one page while the pager was up
    click = interaction()
    await view.next.callback(click)
    assert view.page == 1 and click.response.edits[-1]["view"] is None


@check
async def positions_parse_singles_lists_and_ranges():
    assert voice.parse_positions("3") == [3]
    assert voice.parse_positions("2 5, #7") == [2, 5, 7]
    assert voice.parse_positions("4-6 5") == [4, 5, 6]
    assert voice.parse_positions("6-4") == [4, 5, 6]
    for bad in ["", "x", "1 two", "3-", "-3"]:
        assert voice.parse_positions(bad) is None, bad


@check
async def remove_is_all_or_nothing():
    q = list("ABCDEF")
    removed, error = voice.remove_from_queue(q, [2, 4, 5])
    assert error is None and removed == list("BDE") and q == list("ACF")
    q = list("ABC")
    removed, error = voice.remove_from_queue(q, [1, 9])
    assert error and "#9" in error and removed == [] and q == list("ABC")
    assert "empty" in voice.remove_from_queue([], [1])[1]


@check
async def remove_command_reports_what_it_removed():
    replies = []
    msg = SimpleNamespace(author="andrei", reply=lambda text: _record(replies, text))
    player = queue_player(8)
    await voice._cmd_remove(msg, player, "2")
    assert "T2" in replies[-1] and len(player.queue) == 7
    await voice._cmd_remove(msg, player, "1-3")
    assert replies[-1].startswith("🗑️ Removed 3 tracks") and len(player.queue) == 4
    await voice._cmd_remove(msg, player, "nope")
    assert "Usage" in replies[-1] and len(player.queue) == 4


async def _record(replies, text):
    replies.append(text)


async def main_async() -> int:
    real_ytdlp = voice.yt_dlp
    failures = []
    for fn in CHECKS:
        try:
            await fn()
        except AssertionError as exc:
            failures.append(f"{fn.__name__}: {exc}")
        except Exception as exc:
            failures.append(f"{fn.__name__}: {type(exc).__name__}: {exc}")
        finally:
            voice.yt_dlp = real_ytdlp
    if failures:
        print(f"{len(failures)}/{len(CHECKS)} failed:\n")
        for line in failures:
            print(f"  {line}")
        return 1
    print(f"all {len(CHECKS)} music checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main_async()))
