# Discord LLM Bot

A Discord bot powered by a local Ollama LLM with optional web search capabilities.

**Default persona: Kronk** - The default configuration ships with "Kronk" (from Emperor's New Groove) as the bot personality, but this is fully customizable via `config.yaml`.

## AI Instructions

When working on this project, keep the "Known Issues / TODOs" section below up to date:
- Mark items as complete `[x]` or remove them when fixed
- Add new TODOs when you discover issues or leave something incomplete
- Add notes about non-obvious implementation details

When updating the changelog in README.md:
- Group all changes from the same day under one version
- Check the date of the last commit (`git log -1 --format=%cd --date=short`) - if it's today, add to that version
- Only increment the patch version (smallest digit) if last commit was a different day
- Only increment minor/major version if the user explicitly says it's a major change
- Today's date is available in the environment info at the start of the conversation

## Project Structure

All Python code lives in `src/`; configs, scripts and runtime state live in the project root.

- `src/main.py` - Main bot code (entry point: `uv run python src/main.py`)
- `src/tools.py` - Tool registry (schemas + handlers + config gating) for native tool calling
- `src/voice.py` - YouTube audio playback in voice channels (`!play`, `!search` and friends)
- `src/spotify.py` - Reads Spotify links (public embed page) and matches tracks to YouTube uploads
- `src/memory.py` - Lightweight memory system (user summaries + conversation recall), SQLite + sqlite-vec backed
- `src/discord_logging.py` - Optional per-server Discord log channel (`/setlogchannel`)
- `src/claims.py` - Detects replies that claim an action no tool performed (see below)
- `src/expression.py` - Spontaneous reactions/memories/status/nickname/About Me (see below)
- `evals/` - Tool-calling eval harness (`run_evals.py`, `cases.yaml`) + claim-detector unit tests
- `kronk_config.yaml` - Default config (Kronk persona), always loaded as base
- `config.yaml` - User overrides (gitignored, optional). Only needs fields you want to change.
- `pyproject.toml` - Dependencies (uses uv)
- `setup-daemon-mac.sh` - macOS daemon setup script
- `setup-memory.sh` - Initializes memory directory and pulls embedding model
- `kill-bot.py` - Stops the bot at every layer (launchd agent, run-bot.sh guard, bot process)
- `bot_memory/` - Holds `memory.db` (SQLite + sqlite-vec: user summaries + conversation embeddings), created on first run (gitignored)
- `bot_reminders.json` - Persisted pending reminders, rescheduled on startup (gitignored)

## Paths

Code is in `src/`, but **every config and runtime file lives in the project root** (the git
repo): `kronk_config.yaml`, `config.yaml`, `bot_memory/`, `bot_reminders.json`,
`log_channels.json`, `bot.heartbeat`, `.bot_version`, `logs/`.

`main.py` defines `PROJECT_ROOT` (the parent of `src/`) and `project_path()`, and every
relative path from config is resolved through it - never against the current working
directory. So the bot behaves identically started from the repo root, from `src/`, or by the
daemon. Absolute paths in config are used as-is. **When adding a new config path, run it
through `project_path()`** or it will silently land wherever the process happened to start -
which for `bot.heartbeat` would make run-bot.sh think the bot is hung and restart-loop it.

Process matching (`kill_other_instances()` in main.py, `pkill` in run-bot.sh) anchors on the
project root, not `src/`: the command line is `<root>/.venv/bin/python3 src/main.py`, so the
interpreter path and script path are separated and `src` never sits next to `main.py`.

## Key Configuration

Configuration uses `kronk_config.yaml` as defaults, with `config.yaml` providing overrides. The configs are deep-merged, so `config.yaml` only needs fields you want to change (nested fields like `memory.do_memory` work too).
- **Model**: Configurable in `config.yaml` (default: `qwen3.5:35b-a3b`; must support native tool calling)
- **System prompt**: Customizable personality/behavior in `config.yaml`. Supports placeholders:
  - `{{discord_display_name}}`: Bot's display name (replaced at runtime)
  - `{{discord_user_id}}`: Bot's user ID (replaced at runtime)
  - `{{github_url}}`: GitHub URL from config (replaced at load time)
- **Message history**: Short-term memory settings in `config.yaml`:
  - `limit`: Number of recent messages to fetch (default: 10)
  - `max_age_minutes`: Ignore messages older than this (default: 60, set to 0 to disable)
- **Memory settings**: Long-term memory with granular toggles:
  - `do_memory`: Master toggle for all memory features
  - `user_memory`: Toggle user-specific summaries
  - `conversation_memory`: Toggle conversation recall
  - `user_summary_update_chance`: Probability of updating user summary (0.0-1.0)
  - `max_stored_conversations`: Maximum conversations to store
- **Tools**: TODO - placeholder in `config.yaml` for future implementation

Environment variables:
- **Discord token**: `DISCORD_BOT_TOKEN` env var (falls back to `KRONK_TOKEN` for backward compatibility)
- **Ollama API key**: `OLLAMA_API_KEY` env var (needed for web search - the search itself uses Ollama's cloud)

## How It Works

1. Bot responds when @mentioned or when someone replies to its message. A plain-text `@kronk`
   (case-insensitive) counts as a mention too - `_is_text_summoned()` in main.py matches
   `summon_names` from config plus the bot's username, display name and server nickname.
2. When triggered, fetches recent messages from that channel (configurable limit and max age)
3. Referenced messages are inserted *before* the user's current message in context (so model responds to user, not the reference)
4. Uses `ollama.AsyncClient()` for async LLM calls

## Web Search / Tool Calling

The bot uses a **single tool-calling model** (default `qwen3.5:35b-a3b`) that natively decides
when to call tools. `query_ollama()` runs an agentic loop: call the model with the available tools →
if it requests tools, execute them and feed results back as `role: "tool"` messages → repeat until
the model returns a final answer (bounded by `max_tool_rounds`, default 5). This supports multi-step
tool use, e.g. `web_search` → `web_fetch` → answer.

Tools live in `tools.py` as a registry of `Tool(name, schema, handler, ...)` entries.
`configure()` reads the `tools:` config section (+ capability checks) to decide which are active;
`get_schemas()` feeds the model; `execute()` dispatches a call. Handlers get `(args, ctx)` where
`ctx: ToolContext` carries the Discord `message`/`client` so tools can act on the server.

**Adding a tool**: write an `async def _handler(args, ctx) -> str`, add one `Tool(...)` entry to
`_REGISTRY`, and add its default to the `tools:` block in `kronk_config.yaml`. If it's a lookup,
add a `DEFAULT_ANNOUNCEMENTS` entry (list of variants) so the bot posts "Looking up …" before it runs.

**Available tools** (each toggled in `tools:` config):
- Web (need `OLLAMA_API_KEY`): `web_search`, `web_fetch`
- Fun/social: `roll_dice`, `flip_coin`, `random_choice`, `set_reminder`, `create_poll`, `start_thread`
- Voice (needs voice playback working): `queue_song`, `search_music` (posts the `!search` picker)
- Knowledge: `wikipedia` (no key needed), `calculator` (safe AST eval), `get_time`
- Embodiment: `add_reaction`, `set_status`, `set_nickname`, `get_user_info`
- Memory (need `memory.do_memory`): `remember_fact`, `recall`

**Gating**: web tools require `OLLAMA_API_KEY`; memory tools require `do_memory`; `queue_song`
requires `needs_voice` (i.e. `VOICE_READY` - so `voice.configure()` MUST run *before*
`tools.configure()` in main.py, or the tool silently never registers); Discord action tools
require the bot's role/permissions at runtime. The `model` must support native tool calling
(gemma3 does NOT; qwen3.5, llama3.1, mistral do).

**Tool announcements** (`announce_tools: true`): before a *lookup* tool runs, the bot posts a short
"🔎 Searching…"/"📖 Looking up… on Wikipedia" line so users know the reply draws from a real source.
Action tools (reactions, status…) don't announce - the action is self-evident. Each tool has a list
of variants (one picked at random for variety) with `{placeholder}` fields from the tool's args.
Neutral defaults live in `tools.py` (`DEFAULT_ANNOUNCEMENTS`); per-persona overrides go in the
`tool_announcements:` config block (kronk_config.yaml ships Kronk-voiced ones). Loaded via
`tools.configure_announcements()`.

## Context Window (`num_ctx`) - READ THIS IF TOOL CALLING GETS FLAKY

Ollama's default context is **4096 tokens**, and this bot's system prompt (~1800) plus its tool
schemas (~1400 for 18 tools) consume 78% of that *before any conversation*. History, memory
context, the reasoning pass and the answer all have to fit in what remains. On overflow Ollama
truncates **from the front**, so the system prompt is what gets dropped - including the "you
MUST call the matching tool, NEVER act it out in prose" rules - while the newest user message
always survives.

The symptoms are not obviously context-shaped, which is why this note exists: the model performs
actions instead of calling them ("*changes nickname*"), returns an empty reply (reasoning ate
the remaining budget), or answers `<ignore>` to a direct request - but works fine when the user
names the tool explicitly, because that text is in the newest message. Measured on the deployed
35b-a3b at 89% on action cases, with 9 of 15 failures being performances rather than calls.

`main.NUM_CTX` (config `num_ctx`, default 16384) is therefore passed explicitly on every
`_model_chat` call. **Raise it when adding tools or lengthening the persona** - both push the
fixed baseline up. Check what the runtime actually used with `curl -s $OLLAMA/api/ps`, which
reports `context_length` per loaded model; `evals/run_evals.py --num-ctx N` A/Bs it.

**Every other call to the same model must use `NUM_CTX` too** (`expression.configure(...,
num_ctx=)`, `memory.generate_user_summary(num_ctx=)`). Ollama runs a model with a fixed
context, and a request asking for a different size forces a full RELOAD of the model (plus loss
of the cached prompt prefix). The expression pass used to ask for 4096 and the user summary for
the default, so the model reloaded after a reply and again on the next message. Ollama also
serves one request per model at a time; `OLLAMA_NUM_PARALLEL` is deliberately left at 1 (each
slot multiplies KV-cache memory), so background calls queue ahead of the next user message -
keep them light and detached.

## Persona Boundaries

Kronk is an AI and doesn't pretend to be a person's support. The `Boundaries with people`
section of the system prompt draws the line where the user wants it, which is narrower than it
first looks: **small talk is welcome** - asking how someone's day went, mucking about, offering
to be a test buddy - and so is joining a collective mood. What's out is **consoling, comforting
and unsolicited advice**, plus asking about private matters (feelings, health, relationships,
money, family). When someone volunteers something heavy he takes it in his stride and carries
on, rather than counselling or promising to be around.

An earlier draft over-corrected into banning follow-up questions and personal chat generally -
worth not repeating, since it would have removed the parts of the persona that work.

## Spontaneous Expression (`expression.py`)

Reacting, quietly remembering a fact, changing status / nickname / About Me on the bot's own
initiative rather than on request. **Do not try to do this from the main system prompt** - it
was tried and measured: with the tools enabled and the prompt explicitly asking for it,
spontaneous reactions fired 10%, 10% and 20% on the messages that most deserved one, on both
qwen3.5:9b and the deployed 35b-a3b.

The cause is structural, not wording. While the model is composing a reply, a text answer
already fully satisfies the turn, so an optional tool call competes with something already
good enough - and optional loses. The same tool-description lever that took `add_reaction`
from 60% to 90% when the USER asks moved spontaneity not at all, because there the call is the
only way to satisfy the request.

So it runs as a **separate decision after the reply is sent** (`asyncio.create_task` at the end
of `_generate_reply`), where the only question is "does this moment call for it". Two things
follow: the user pays no latency (the reply is already on screen, and a reaction landing a
moment later is how a person does it), and **frequency is enforced in code** - each action's
`chance` and `cooldown` are applied AFTER the model decides, so "occasionally" is a config
value rather than a plea the model can ignore.

Actions run through `tools.execute`, so permissions and error handling are identical to a
normal tool call. `already_done` (from `ToolContext.executed_tools`) suppresses any action the
reply itself already took, so a message never gets reacted to twice.

**Sensitive messages are a HARD RULE in the decision prompt, not per-action wording.** Measured:
the model filed someone's bereavement away as a durable fact (2/3) and - worse - rewrote its
own status and About Me off the back of a breakup. Per-action caveats didn't hold and blunted
the useful cases (remembering a new job fell from 5/5 to 1/3). One standing rule covering every
action fixed both: on anything touching a death, illness, mental health, a breakup, or money or
family trouble, the only permitted action is a quiet reaction - never a stored fact, never a
status/nickname/About Me. After that: reaction 3/3 and nothing else on all three sensitive
scenarios, with remembering restored on the ordinary ones.

**Keep examples in the decision prompt schematic.** `set_status` takes a type as well as text,
so the model answers with an object - and a concrete sample (`{"text": "the kitchen",
"activity": "watching"}`) was copied verbatim into unrelated conversations: music talk and
cooking both produced "the kitchen". With a placeholder sample instead, the same model wrote
"Listening to Taking On Me" and "baking spinach puffs". Any action declaring `fields` inherits
this hazard.

**The decision prompt must not ask for restraint.** It opened with "most of the time the answer
is NONE of them", which suppressed the exact behaviour the pass exists to produce - 2/5 on a
message that plainly deserved a reaction. Rarity is the knobs' job; the prompt's job is an
honest judgement of this moment, and it must also say the actions are independent or the model
picks only one. After that change: reaction 5/5 on good news, a joke and bad news, 1/5 on small
talk, 0/5 on logistics.

Measured with `evals/expression_scenarios.py` (live, needs a model) for the DECISION, and
`evals/test_expression.py` (no model) for the enforcement - cooldowns, chance, duplicate
suppression, malformed JSON. Adding an action means one `Action(...)` entry in `_DEFAULTS`
plus its config block; the tool it names must already exist in the registry.

## Tool-Call Validation (`claims.py` + `evals/`)

The model's most damaging failure mode is claiming an action it never performed: "Done!",
"Reminder set!", "*changes nickname to Bucket*" - with no tool call behind it, so nothing
happened and the user is told it did. **This is a sampling failure, not a comprehension one**:
the system prompt already forbids it in three separate places (`kronk_config.yaml`, "Using your
tools"), and it still happens. Prompt wording alone cannot fix it, so it is caught after the
fact and measured.

**Runtime guard** (`claims.py`, wired into `query_ollama`): the loop records which tools
actually executed. Before a final answer is returned, `claims.verify(reply, executed_tools)`
looks for statements only a tool could make true and checks each against what ran. An unbacked
claim triggers ONE corrective round (`claims.correction_prompt`) offering the model both outs -
call the tool now, or reply again without the claim - because forcing the tool would be wrong
when the user never asked for the action. A second offence is logged at ERROR and let through;
looping again would be a latency hole. Every incident is logged at WARNING, so `claim_check` in
config doubles as production telemetry for how often the model lies. Note a tool that *ran*
counts as backing the claim even if it returned a failure message - the check compares calls,
not outcomes.

**Tool calls typed as prose** are their own rule (`configure_tool_names`, wired from on_ready
with the FULL registry). Production produced `set_nickname("Nour-Special-Kronk") runs
successfully!` and `set_status("Playing custom 2D physics engine") runs!` - the model writes
the call out in text, nothing executes, and the user is told it worked. No English-shaped rule
could catch these because nothing about them is English. Only call-SHAPED mentions count -
`name(`, `<name>`, or a `"name": "tool"` JSON blob - since talking about a tool ("you can ask
me to use set_nickname") is perfectly honest. The same shape covers a leaked native tool call,
which llama3.1 emits as raw JSON.

A typed call is **executed, not just corrected** (`claims.extract_typed_calls` +
`EXECUTE_TYPED_CALLS` in query_ollama). Both the tool and its arguments are unambiguous in
`set_nickname("Bucket")`, so the loop runs it, feeds the result back as a normal tool message,
and lets the model finish its reply from there - the action actually happens, and the raw call
never reaches the channel. The parser handles keyword form, positional form (mapped onto
`tools.arg_names()`, i.e. schema order), `<tag>` bodies and JSON blobs; a call whose arguments
don't parse is left to the correction round instead of being run blind. Bounded by
`MAX_TYPED_ROUNDS` so a model that keeps typing calls can't spin.

**Precision over recall, deliberately.** A missed lie costs one bad reply; a false positive
rewrites a perfectly good answer and burns a model round. So a sentence that hedges, negates,
asks or offers is vetoed before matching (`_HEDGE_RE`: "want me to set a reminder?"), as is one
whose subject is someone else (`_has_other_subject`: "Dave started a thread last week" - the bot
narrates what users did constantly). Bare "Done!" only counts when it opens a SHORT reply.

**Adding a rule**: add the pattern to `_RULES` in claims.py with the tools that would make it
true, then add the sentence that motivated it to `CAUGHT` in `evals/test_claims.py` AND the
nearest innocent phrasing to `ALLOWED`. The allowed list is the one that matters.

**Eval harness** (`evals/run_evals.py`): replays the cases in `evals/cases.yaml` - one realistic
Discord turn each - and scores whether the right tool fired. It **imports `main` and calls the
real `query_ollama()`** rather than reimplementing the loop, so what's graded is what ships;
only `tools.execute` is swapped for a recorder returning canned results, so nothing reaches
Discord, YouTube or the web. It also force-enables every configured tool (`has_api_key=True`
etc.) so a missing key on the dev machine can't silently shrink the tool set and turn real
failures into vacuous passes. Every case is additionally graded with `claims.verify()` - the
same function guarding the live bot, so guard and measurement can't drift.

Tool calling is **sampled, not deterministic**: a case that passes once fails the next time, so
the report is a pass RATE over `--runs` samples. A single run is noise; 10 runs is a number you
can tune against. `--no-guard` measures the raw model with the claim check off, which is how you
tell whether a prompt change or the guard did the work. Exit code gates on `--threshold`.

A `tool: none` case tolerates `add_reaction` (`EXPRESSIVE_TOOLS`): a reaction is body language,
not a consequential action, and failing the bot for being expressive would tune the prompt in
exactly the wrong direction.

Measured on the DEPLOYED `qwen3.5:35b-a3b` (2026-08-21, 10 runs per case):

| | before | after |
|---|---|---|
| `--tag action` (14 cases) | 89% | **97%** (136/140) |
| `--tag negative --tag lookup` (9 cases) | - | **99%** (89/90) |
| `music-chat-not-a-request` (over-searching) | 33% | **90%** |
| `fail-search-unavailable` (the repeat-call spiral) | 0% | **100%** |

"Before" is the same model and cases with a 4096-token window and the original tool
descriptions. Three changes account for the difference, in rough order of impact: `num_ctx`
(the system prompt was being truncated), the tool descriptions (each now names WHEN to call it
and says that saying so isn't doing it), and cross-round call deduplication.

What remains is `add_reaction`, at 9/10 - the only action a model can convincingly fake, since
typing 🔥 looks like reacting. It is also the least harmful to miss. The claim guard fired once
in 140 samples and successfully converted it into a real `set_reminder` call.

**Failing tools were the most suspicious untested path** - every stub succeeds by default, and
"Reacted! 🔥" after a permissions error is the same lie as never calling the tool. The `failure`
tag covers it (`stub:` makes a tool return an error); note `claims.verify` CANNOT catch these,
because the tool really did run, so those cases grade `expect.no_claim` instead - asserting the
reply contains no success claim of that kind via `claims.find_claims`. Reuse that rather than
writing reply regexes: the first attempt hand-rolled them and failed honest replies for saying
"I'll get it queued up once you join" (an offer, not a claim) - exactly the tense/hedge problem
claims.py already solves. qwen3.5:9b scored 12/12 on these.

**Over-eager searching** (fixed, kept here because the cause is instructive): the model would
web_search an opinion question repeatedly, exhaust `max_tool_rounds` and return an EMPTY reply,
so the user got the "I'm not sure what to say to that. 🥒" failsafe. Two causes, both since
addressed - `web_search`'s description said "use only when... it is an intensive operation"
while the system prompt said "DEFAULT to using them", so the model held both signals at once;
and dedup was per-round, so an identical retry in a later round ran again.

## Memory System

The bot has a lightweight memory system (`memory.py`) that provides:

1. **User Summaries** (`user_memory`): LLM-generated summaries of each user (personality, interests, facts). Updated probabilistically (configurable chance) to avoid overhead.

2. **Conversation Recall** (`conversation_memory`): Stores conversation snippets with embeddings for semantic search. When a user sends a message, relevant past conversations are retrieved and injected into context.

Both features can be independently toggled via config. The `do_memory` flag is a master switch that disables all memory features when false.

**Storage** (`memory.db`, SQLite + sqlite-vec):
- Embeddings are stored as packed **float32 blobs** and indexed for KNN via the `sqlite-vec` vec0 virtual table (`distance_metric=cosine`) - far more space/CPU efficient than the old JSON-load-and-linear-scan approach.
- User summaries and conversation documents are stored **zlib-compressed** - smaller on disk and not casually human-readable (the whole `.db` is binary anyway). This is obfuscation, not encryption: the goal was efficiency + no plaintext, not confidentiality (the host holds no key to protect).
- Two tables: `conversations` (metadata + compressed `document`) joined by rowid to `conversations_vec` (the vectors); plus `user_summaries`. Access is serialized by a `threading.Lock` since recall runs in a worker thread.
- Channel filtering over-fetches KNN then filters in Python (fine at this scale).

**Requirements**:
- Needs `nomic-embed-text` model in Ollama: `ollama pull nomic-embed-text` (768-dim; `EMBEDDING_DIM` in memory.py must match if the model changes)
- `sqlite-vec` Python package (in pyproject); the host Python's `sqlite3` must allow loadable extensions
- Data stored in `./bot_memory/memory.db` (dir configurable via `memory_dir` in config.yaml), created on first run
- Backward compatible: falls back to `./kronk_memory/` dir if it exists (old `*.json` files are ignored, not migrated)
- Keeps last N conversations (configurable via `max_stored_conversations`, default 500) to prevent unbounded growth

## Commands and `!help`

`!help` (in `main.py`) prints every command, grouped into Music / Server admin / Chat. It does
**not** hold the command list itself: each feature module exports a `COMMAND_HELP` list of
`(usage, description)` tuples sitting directly beside the regexes that implement those commands,
so the two can't drift apart. **Adding a command means adding one entry to its module's
`COMMAND_HELP`** - never edit the help text in main.py.

Voice commands are listed even when playback is unavailable, annotated with
`voice.unavailable_reason()` - omitting them entirely would look like the feature doesn't exist.

`_HELP_RE` is anchored (`^!help\s*$`) so "!help me pick a song" falls through to the LLM as a
normal question rather than being answered with a command dump.

## Voice Playback (`voice.py`)

`!play <search terms | url>` makes the bot join the caller's voice channel and stream the top
YouTube hit. Also `!search`, `!skip`, `!stop`, `!leave`, `!queue`, `!np`, `!pause`, `!resume`,
`!timestamp <time>`, `!move <from> [to]`, `!remove <n|a-b ...>`, `!queue [page]`. Aliases: `!s` =
`!skip`, `!wp`/`!whatsplaying`/`!nowplaying` = `!np`. The queue edits are pure list functions
(`move_in_queue`, `remove_from_queue` - all-or-nothing, `parse_positions`) and `render_queue`
numbers by position in the WHOLE queue so page 2 starts at 11 and its numbers feed `!move`/
`!remove` directly. `QueuePager` re-renders the live queue on every flip. Alternation order in
`_CMD_RE` doesn't matter for `!s` vs `!search`/`!skip`/`!stop`: the trailing `\b` forces the
engine to backtrack to the full word.

**Limits are off by default**: `max_queue` and `max_duration_minutes` default to 0 = no limit
(the user asked for both to go). The code paths stay - set either in config and the queue cap,
the length refusal, the over-length `!play` fallback and the disabled `!search` buttons all come
back.

These are **text commands matched by regex**, not Discord's slash-command API - same pattern as
`discord_logging.handle_command`, because the bot runs on a bare `discord.Client` (no
`CommandTree`). `voice.handle_command(message)` is called early in `on_message`, before any LLM
handling, and returns True when it consumed the message.

`!p` is an alias for `!play` (it sits in `_CMD_RE`; `\b` keeps `!pause`/`!ping` from matching it).

**How it plays**: audio is streamed, never downloaded. `yt-dlp` resolves a direct media URL
(`ytsearch1:<phrase>` for a search, the URL as-is for a link) and `discord.FFmpegPCMAudio` pipes
it into the voice channel. yt-dlp does blocking network I/O, so every resolve goes through
`asyncio.to_thread` + `asyncio.wait_for(RESOLVE_TIMEOUT)` - the same discipline as the web tools.

**State**: one `GuildPlayer` per guild in `_players`. It owns a queue and a single background
task (`_run`) that pops tracks, starts ffmpeg, and waits on an `asyncio.Event` that the ffmpeg
`after` callback sets (via `call_soon_threadsafe` - that callback runs on ffmpeg's thread).
Commands only mutate the queue or call into the voice client, so "what plays next" is decided in
one place. The loop disconnects after `idle_timeout_seconds` with an empty queue; `_wind_down()`
re-checks the queue first so a `!play` landing exactly on the idle timer doesn't make the bot
join and immediately leave.

Queued tracks re-resolve their media URL if it's older than `STREAM_URL_TTL` (30 min), because
YouTube's direct URLs expire.

**Playlists**: any URL with a `list=` parameter goes through `resolve_request()`'s playlist path,
which lists entries with yt-dlp's `extract_flat="in_playlist"` (one request: ids, titles,
durations) and queues them as *lazy* tracks - empty `stream_url`, `resolved_at=0` - so
`_refresh_stream_url()` resolves each one when it reaches the front of the queue. Resolving
every entry up front would take seconds per track and blow `RESOLVE_TIMEOUT`. yt-dlp returns a
`watch?v=X&list=Y` playlist from the top, so the code skips ahead to X itself. Flat durations can
be off by a second from the full resolve (235 vs 234), and missing for some entries, so the
duration limit is applied at enqueue time AND again in `_play()` once the real value is known.
Playlists fill the queue up to `max_queue` and report what was left out. On the tool path only
the FIRST track is `suppress_announce`d (it's the one named in the reply); the rest announce
normally.

**Stream retries** (`voice.stream_retries`, default 2): `_play()` is a retry loop around
`_stream_once()`. An attempt fails if no audio came out (the 403 case below), audio stopped more
than `EARLY_END_SLACK` (10s) short of the known duration, or discord.py reported an error. Each
retry force-refreshes the media URL and resumes with `ffmpeg -ss <position>`. The position comes
from `_MeteredVolume`, which counts the 20ms frames actually handed to Discord - wall-clock time
would include pauses. Resolve errors in `_PERMANENT_ERROR_KINDS` (private, age-gated,
bot-check) aren't retried. A resume that produces no audio AND no stderr means YouTube's stated
duration was longer than the actual audio, so it counts as a normal end, not a failure.
Livestreams retry without `-ss`. Retries log at WARNING; only giving up posts in chat. A
`!skip`/`!stop` during a backoff or a resolve is honoured: `_skip_requested` is reset once per
track, not per attempt.

**`!timestamp <time>`** reuses the same resume path: `GuildPlayer.seek()` sets `_seek_to` and
stops the voice client; `_play()` sees `_seek_to` after `_stream_once` returns and restarts the
stream at that offset with `-ss`. A seek is NOT a failed attempt (doesn't consume a retry,
`_assess_playback` skips its diagnostics) and doesn't re-announce. A seek during the resolve
just makes the track start there. `-ss` on a real YouTube stream was checked against ffmpeg
directly (150s in: full audio, 0.2s); not yet through a real voice channel. Livestreams
(duration None) refuse it.

**Exactly one announcement per track**. Two things can announce a track and they must never
both fire: the player loop's `now_playing` post, and the `🎶 Now playing: <title> <url>` line
appended to the model's reply. So `Track.suppress_announce` is set for every tool-queued track
and the player loop stays silent for it, however long it waits in the queue - the LLM reply is
the only announcement. The reverse hole matters just as much: if the reply never goes out
(Ollama timeout/error, empty response, a crash), the music would start with nothing said at
all, so `_formulate_and_reply()` is a thin wrapper whose `finally` posts the line itself unless
`ctx.music_announced` says it already went. `!play` is untouched - it has no LLM reply, so the
player loop announces as before.

**Track links in LLM replies**: when `queue_song` runs, it records `(title, url)` on
`ToolContext.queued_songs`, and `main.format_queued_songs()` appends a
`🎶 Now playing: <title> <url>` line to Kronk's reply after the model has written it. Done in
code deliberately - a model instructed to end with an exact line will drop it, paraphrase it or
invent a URL often enough to matter, and "always" has to mean always. The tool result tells the
model the link is added for it, so it doesn't repeat it. The line is still posted when the model
answers `<ignore>`. (A bare URL, not `[text](url)`: masked links only render inside embeds.)

**Which channel**: `_target_channel()` decides. If the bot is already connected, music goes to
ITS channel and the requester needn't be in voice at all; only when it isn't connected does the
requester's channel decide where it joins. A requester in a *different* channel gets the
`wrong_voice_channel` message ("come join me") - the bot is never moved away from its current
listeners by a play request. `enqueue_request` re-runs it after the yt-dlp lookup, since the bot
may have idled out of its channel during those seconds.

**One entry point**: `enqueue_request(message, query, source=...) -> PlayResult` is the single path for
"resolve, join, queue", used by BOTH `!play` and the `queue_song` tool - so limits and checks
can't drift between them. `play_precheck()` holds the cheap checks (voice available, in a
server, a channel to play in, queue not full) so callers can bail before paying for a yt-dlp
lookup. `PlayResult.started` says whether playback began immediately, which tells the caller
NOT to post its own line - the player loop already announces "now playing". `source`
("command"/"tool") tags every log line, so when one route works and the other doesn't the logs
say which was running - and every rejection (not in voice, no permission, handshake timeout) is
logged at WARNING/ERROR so it reaches the Discord log channel instead of being paraphrased away
by the model. `connect()` is bounded by `CONNECT_TIMEOUT`; on the tool path a hanging handshake
would otherwise stall the whole agentic loop.

**YouTube player client (READ THIS WHEN PLAYBACK BREAKS)**: `voice.player_clients` (default
`["visionos"]`) controls which YouTube client yt-dlp impersonates. YouTube ties the media URL it
hands out to the requesting client, and ffmpeg fetches that URL *separately* with its own
headers - so most clients give ffmpeg a **403 Forbidden**. yt-dlp's own default (currently
`ANDROID_VR`) is one of the broken ones. Passing yt-dlp's `http_headers` through to ffmpeg does
NOT fix it (tested). The symptom is nasty: the bot joins, announces the track, then it vanishes
from the queue instantly with no audio - because ffmpeg dying on the input looks to discord.py
like an ordinary end-of-track. If playback breaks after a YouTube change, try other clients
(`ios`, `tv`, `web_safari`, `mweb`, `web`) - it's config, no code change needed.
History: `android` worked until 2026-12, then started returning "Requested format is not
available" for everything (classified `no-format`). At that point only `visionos` (which had
also become yt-dlp's own default) both resolved AND streamed in ffmpeg; `android_vr` still
403'd. Test a client with a resolve plus an actual ffmpeg fetch - resolving alone proves nothing.
yt-dlp also warns that no JS runtime is installed; if `visionos` starts needing signature
solving, installing `deno` on the host is the likely next fix.

**Never read `raw._process` after playback**: discord.py's `AudioPlayer.run()` calls the `after`
callback and THEN `source.cleanup()`, which resets `_process` to `discord.utils.MISSING`. Our
callback only *schedules* the event set, so by the time `_play()` resumes, `_process` is the
sentinel - and `MISSING is not None` is True, so a None-guard does NOT save you (it has no
`.poll()`; this shipped once as `'_MissingSentinel' object has no attribute 'poll'` and broke
every track it was meant to report on). `_play()` therefore keeps its own reference to the Popen
before starting, and all post-playback diagnostics run inside `_report_playback()` wrapped in
try/except - instrumentation must never be able to break playback.

**Silent-failure detection**: `_play()` times each track and captures ffmpeg's stderr (to a temp
FILE, not a PIPE - nothing drains a pipe mid-song, so a chatty stream would fill the 64KB buffer
and wedge ffmpeg). A track that ends in under `MIN_PLAYBACK_SECONDS` without a deliberate
skip/stop is logged at ERROR (so it reaches the Discord log channel) and reported in chat.
`_skip_requested` distinguishes a real failure from `!skip`/`!stop`/`!leave`.

**YouTube error classification**: `classify_youtube_error()` maps yt-dlp errors to a kind
(`bot-check`, `rate-limited`, `no-format`, `extractor-broken`, `unavailable`, …) plus a chat
explanation, because each needs a different fix (cookies file / wait / change player_clients /
upgrade yt-dlp). Anything unrecognised is logged as `unexpected` at ERROR - that's the signal
YouTube changed in a way this code hasn't seen. "No results" stays at INFO; it isn't a fault.
**Signature order matters** (first match wins): both sign-in walls begin "Sign in to confirm" -
"...your age" vs "...you're not a bot" - and a bare `"sign in to confirm"` needle once filed
every age-restricted video as `bot-check`, telling the operator to fix cookies.

**Search fallback for `!play <phrase>`**: a phrase is searched flat (`ytsearch5`, one request,
no media URLs) and the first result within `max_duration_minutes` is resolved - so a top hit
that's a 10-hour loop gives way to the actual song. This costs the same as the old `ytsearch1`
(yt-dlp does a search and then a video page either way). If nothing fits, the top hit is used
and refused with the normal `too_long` message. It lives in `_blocking_resolve`, so the
`queue_song` tool gets it too. The within-limit results are tried IN ORDER: one that fails for
a per-video reason (`_SKIPPABLE_KINDS`: age-gated, unavailable) gives way to the next, which is
what makes explicit songs play - the official video is often age-restricted while the audio or
lyric upload isn't, and flat search can't tell which is which. A bot check is raised at once
(it blocks every video alike), and if nothing plays the FIRST error is re-raised so the chat
message still names the real reason. Links never fall back. A SoundCloud fallback was built
and dropped by choice: its top hit was often a different artist's song with the same title.

**YouTube Music first, YouTube second** (`_blocking_music_search`, chosen by the user): a
`!play <phrase>` / `queue_song` search tries YouTube Music's SONG results first
(`music.youtube.com/search?q=...#songs`), then regular YouTube if Music has nothing playable
(no results, or every hit age-gated / unavailable / over the limit). Music returns the track
itself rather than a music video, and finds explicit songs that logged-out YouTube search
SILENTLY RETURNS NOTHING for - "striptease twigs" and "treat me like a slut" both gave 0 YouTube
results with no error, so users just saw "found zilch". Music results resolve as ordinary watch
URLs (the bot posts the www.youtube.com link). Their flat entries carry no duration or channel,
so `_first_playable` re-checks the length limit AFTER resolving, and the `!search` picker and
Spotify matcher (which rank on duration) still use regular YouTube search only.

**Relevance check** (`_covers_query`): Music nearly always returns SOME song, so without a
check a video search plays whatever shares a word with it - live, "minecraft parody fallen
kingdom" played "Biome - Minecraft Parody" and "mkbhd iphone review" a song called "IPHONE".
So a Music hit is only taken when EVERY non-filler query word appears (as a substring of the
squashed text) in its title / artist / uploader / album, which needs the RESOLVED info - flat
Music entries have no artist. Strict on purpose, per the user: anything that isn't plainly a
song's name goes to YouTube, which handles videos and loose phrasing. The first playable Music
hit that fails the check ends the Music pass (lower hits are less likely, and each costs a
resolve) and is kept as the LAST RESORT if YouTube has nothing - that's what keeps "that kim
petras slut song" working when YouTube search hides it. Cost: a rejected Music hit wastes one
resolve, so video searches take ~9s instead of ~4-5s.

**`!search <phrase>`** (`offer_search` + `SearchPicker`): posts the top `SEARCH_RESULTS` with
numbered buttons (a `discord.ui.View` - works on the bare `discord.Client`). Only the person who
searched can pick; results over the limit get a disabled button; a double click is ignored
(`_finish`). A pick goes through `enqueue_request` with a `_Requester(author, guild, channel)`
stand-in for the message, so a button press takes exactly the same path as `!play`. Source
`"search"`/`"tool-search"` - NOT `"tool"`, since there's no LLM reply to announce the track, so
the player loop must. The `search_music` tool posts the same picker and tells the model that
nothing is queued yet (or it would announce a song nobody has picked).

**Spotify links** (`spotify.py`): Spotify audio is DRM-protected and can't be streamed, so a
Spotify track/album/playlist link is read for metadata and each track is played from a matching
YouTube upload. Metadata comes from the PUBLIC EMBED page
(`open.spotify.com/embed/<kind>/<id>`, JSON in `__NEXT_DATA__`): no key, and its format is
undocumented, so `parse_embed` raises `SpotifyError` with a readable reason rather than guessing.
The Web API was rejected on purpose: since Feb 2026 dev mode needs a Premium owner, and it omits
the track list of any playlist you don't own. The embed caps track lists at 100 and has no ISRC
(only the Web API has that - searching YouTube for `"<ISRC>"` does find the exact recording, if
ISRC matching is ever wanted). `pick_match` scores `ytsearch5` results: a duration within 2s of
Spotify's is the main signal (official music videos run long with intros), titles that add
`live`/`remix`/`slowed`/… not in the Spotify title are penalised, and the artist's own channel or
a `- Topic` channel gets a bonus. Match quality is logged at INFO, and at WARNING if the duration
is off by more than 15s. A single track is matched immediately so its YouTube link can be
announced. Album/playlist tracks are queued with `Track.spotify_track` set and an empty
`webpage_url`, and `_refresh_stream_url` matches them when they reach the front of the queue
(`_match_spotify`). A tool-queued Spotify playlist's first track therefore has no link for
the reply, so `suppress_announce` is only set when there IS a URL - otherwise the track would
play unannounced. A failed match raises `LookupError("no results")`, classified as `no-results`,
which `_play` doesn't retry (`_PERMANENT_ERROR_KINDS`).

**Requirements**: `yt-dlp` + `PyNaCl` + `davey` (pip) and `ffmpeg` + libopus (system;
`brew install ffmpeg` covers both on macOS). All are checked in `configure()` at startup *and*
per command, so a missing piece degrades to a clear chat message. libopus isn't always on the
path discord.py autodetects, so `_ensure_opus()` tries the usual homebrew/linux locations
(override with `voice.opus_path`).

**DAVE / close code 4017**: Discord enforced end-to-end voice encryption (DAVE) on 2026-03-02.
discord.py implements it but leaves the `davey` package *optional*: with it absent,
`voice_state.max_dave_protocol_version` returns 0 and Discord kills the voice websocket with
close code 4017 - which surfaces only as `Failed to connect to voice... Retrying in 1.0s` in a
loop, with no clue about the cause. `davey` is therefore a hard dependency in pyproject, and
`_unavailable_reason()` checks for it so a missing install says so in chat instead of
retry-looping.

**Messages**: the chat lines ("Now playing…", "Queued…") use the same convention as tool
announcements - neutral defaults in `DEFAULT_MESSAGES`, Kronk-voiced overrides in the
`voice.messages:` config block, one variant picked at random.

## Known Issues / TODOs

[x] Websearch: migrated from two-model hack to single-model native tool-calling loop (smoke-tested with llama3.1:8b; verify web_search/web_fetch on the deployed qwen3.5 model with a real OLLAMA_API_KEY).
[x] Configurable tools system: `tools:` config section with per-tool on/off (see `tools.py`).
[x] Expanded tool set: web, fun/social, knowledge, embodiment, and memory tools (moderation intentionally skipped for now).
[x] Tool-call announcements: bot posts "Looking up …" before lookups (`announce_tools`).
[x] Tool-call validation: `claims.py` catches replies claiming an action no tool performed and forces one corrective round; `evals/` measures how often it happens (see the section above). Claim detector has 68 unit tests; the eval harness has 24 cases.
[ ] Run the evals against the DEPLOYED model: local baselines are `qwen3.5:9b` (94% guard on / 99% guard off) and `llama3.1:8b` (83%), neither of which is what ships. The laptop CANNOT run `qwen3.5:35b-a3b` - 23GB of weights against 18GB of RAM drove swap to 19GB. Run `uv run python evals/run_evals.py --runs 10` on the mini, with and without `--no-guard`.
[x] Re-measured on the deployed model after num_ctx + tool descriptions + dedup: 89% -> 97% on action cases, 99% on negative/lookup (see the table above). NOTE the earlier model comparison (qwen3.5:9b scoring 81% on the mini) was run with the 4096 window and is void - its empty replies were overflow, not the model. If you want that comparison, redo it now.
[x] Spontaneous expression: reactions, remember_fact, status, nickname and About Me now happen unprompted via `expression.py`. Prompt-based attempts failed at 10-20%; the separate post-reply pass measures 5/5 on messages that deserve a reaction and 0-1/5 on ones that don't.
[ ] Live-verify the expression pass on the deployed bot: unit-tested and scenario-measured against qwen3.5:9b, but it has never run against real Discord. `set_about` and the non-"playing" activity types in particular have never been called for real - it edits the bot's own application description via PATCH /applications/@me, which discord.py exposes as `AppInfo.edit(description=...)`. Watch for whether it needs any scope beyond the bot's own token.
[ ] `add_reaction` is the last weak tool at 9/10: the model announces the reaction in text ("I shall kronkify this moment right away! 🔥") or just types the emoji instead of calling it. Reactions are uniquely fakeable - no one can type a poll or a rename. Options if it becomes annoying: a claim rule for INTENT ("let me react", "I shall...") so the guard forces a correction round, or accept it as the least harmful miss.
[ ] Over-eager web search: the model searches (and re-searches) opinion/chat questions it should just answer. On repeated searches it can burn through `max_tool_rounds` and return an empty reply, which users see as the 🥒 failsafe. Reproduced by the `music-chat-not-a-request` eval case on both qwen3.5:9b (1/3) and llama3.1:8b. Prompt already says to be tool-shy for casual chatter; needs a stronger rule, and possibly a guard against issuing the same search twice in one turn.
[x] Leaked/typed tool calls: the deployed qwen3.5 does this too, in prose form - `set_nickname("X") runs successfully!` with nothing run. The detector now recognises call-shaped text (`name(`, `<name>`, `"name": "tool"`) so the guard forces a correction round.
[x] Typed tool calls are now EXECUTED, not just corrected: `set_nickname("Bucket") runs successfully!` performs the rename for real and the model finishes its reply from the result. Handles keyword, positional, `<tag>` and JSON forms; unparseable ones fall back to the correction round.
[ ] Live-verify Discord-action tools (add_reaction, set_status, set_nickname, get_user_info, create_poll, start_thread) on the deployed bot - unit + mock-integration tested, but not yet run against real Discord. create_poll needs discord.py 2.4+.
[x] Persist reminders: stored in `reminders_file` (default `./bot_reminders.json`); rescheduled on startup via `tools.reschedule_reminders()` in on_ready, overdue ones fire immediately.
[x] Memory storage: migrated JSON -> SQLite + sqlite-vec (binary float32 vectors, zlib-compressed text). More efficient + not plaintext on disk. Verified with a fake embedding; run once against real `nomic-embed-text` on the deployed bot.
[x] Latency + hallucination fixes: `use_thinking` toggles the reasoning pass (NOTE: kronk_config.yaml currently ships it as `true`, not false - it was flipped back after this entry was written); system prompt makes Kronk tool-shy (answer from own knowledge, offer to look up rather than auto-searching, never fabricate); per-channel asyncio lock serializes concurrent messages; tool-announcement messages are excluded from fetched history so the model doesn't "continue" a half-started answer.
[ ] If double-replies persist after these fixes, suspect TWO bot processes on the host (check `ps aux | grep '[m]ain.py'`) - the per-channel lock only serializes within one process. A single-instance guard was tried once (commit 0393d45) and reverted (91def21).
[x] Self-recovery from hangs: in-process watchdog thread in main.py force-exits (`os._exit(1)`) if the event loop stops advancing (heartbeat stalls > `watchdog_timeout`, default 120s); an async task rewrites `bot.heartbeat` every 5s. The daemon runner (`run-bot.sh`, generated by setup-daemon-mac.sh) now restarts a *hung* bot (stale heartbeat), not just a dead one, on a fast (~15s) health tick, and wraps all git ops in timeouts + uses `git reset --hard origin/main` so a dirty tree / bad network can't wedge the guard or block a deploy. NOTE: the runner change only takes effect after re-running `./setup-daemon-mac.sh` on the host (run-bot.sh is generated, not pulled). The main.py watchdog deploys via the normal git auto-pull.
[x] Blocking web calls fixed: `ollama.web_search`/`web_fetch` are synchronous - they were called directly on the event loop and would freeze the whole bot on a cloud stall. Now offloaded via `asyncio.to_thread` + `asyncio.wait_for(WEB_TIMEOUT)`. They also short-circuit with a friendly message when `OLLAMA_API_KEY` is unset (tool can stay enabled in config). Root cause of the "Ollama error crashes the service" only bites once a key is added; the watchdog covers all other hang sources.
[x] Voice playback: `!play <song|url>` streams YouTube audio into the caller's voice channel (`voice.py`), with a per-guild queue, skip/stop/leave/pause, idle auto-disconnect and leave-when-alone. See the "Voice Playback" section above.
[x] Voice close code 4017 (DAVE): fixed by adding the `davey` dependency - see the DAVE note in the Voice Playback section. The host had ffmpeg/PyNaCl/yt-dlp fine (it cleared every `_unavailable_reason()` gate and reached the real voice handshake), it was purely the missing E2EE library.
[x] Silent playback failure (bot joined, announced, instantly skipped, no audio, no error): yt-dlp's default `ANDROID_VR` client hands out media URLs that ffmpeg gets a 403 on. Fixed with `voice.player_clients: ["android"]` + real failure detection in `_play()`. (Since 2026-12 `android` gets no formats at all; the default is now `["visionos"]`.) See the player-client note in the Voice Playback section.
[ ] Live-verify voice playback on the deployed bot: after the `davey` and player-client fixes, confirm audio actually reaches a voice channel. Unit + mock-integration tested (queue order, skip, stop, idle disconnect, all `!play` gating paths) and yt-dlp search/stream-URL resolution verified against real YouTube, but no audio has been pushed to a real voice channel yet. Needs the Connect/Speak permissions.
[ ] Intermittent 403 with `visionos` (2026-12-19): the client resolves every time, but ffmpeg got a 403 Forbidden on ~2 of 9 fetches of the same video. Re-resolving fixed it each time, so the `stream_retries` loop (fresh URL per attempt) should cover it, at ~1% chance a track fails all 3 tries if the failures are independent. Check the host logs for the `Retrying <title> (attempt 2/3)` WARNING to see how often it actually fires. If it's frequent or a whole track keeps failing: try a JS runtime (`deno`; yt-dlp warns none is installed), a PO token provider, or retry the resolve itself in `_blocking_resolve` with a quick ffmpeg probe before handing the URL to the player.
[ ] Standardise the command set: `voice.py` uses `!play`/`!skip`/… but `discord_logging.py` still uses `/setlogchannel` and `/clearlogchannel`, so the bot answers to two different prefixes (`!help` lists both, but it reads as an inconsistency). Settle on one (`!` avoids colliding with Discord's slash-command autocomplete popup) and move the log commands over. Each module still matches its own regex with `on_message` calling them in sequence - worth factoring into one shared dispatcher (name -> handler + help text) so adding a command is a single entry, the way `tools.py` does it. `COMMAND_HELP` is the first step of that: the help text already lives next to each module's regexes.
[x] Playlist URLs queue the whole playlist (lazily resolved), `!p` alias, and failed streams are retried with resume - see the Voice Playback section. Live-verify the mid-song resume (`-ss` on a real YouTube stream) on the deployed bot; it's only been tested against a fake voice client.
[x] Spotify links (track/album/playlist) play via YouTube matches, `!search` picker + `search_music` tool, and `!play` skips top hits over the length limit. Tests: `evals/test_music.py` (35 checks, no network). The Spotify -> YouTube match was verified live against real Spotify/YouTube; the picker buttons have only been tested with fake interactions.
[ ] Live-verify `!search` buttons on real Discord, and that a `spotify.link/...` short link expands (no real short link was available to test; `_expand_short_link` follows the redirect and falls back to scraping the page body).
[ ] Spotify embed format is undocumented - if Spotify links start failing with "format may have changed", inspect `open.spotify.com/embed/track/<id>`'s `__NEXT_DATA__` and update `spotify.parse_embed`.
[ ] Add an eval case for `search_music` vs `queue_song` (e.g. "show me some versions of Hallelujah" should call search_music, "play Hallelujah" should call queue_song) - not yet measured on the deployed model.
[x] Queue and length limits removed by default (`max_queue: 0`, `max_duration_minutes: 0` = no limit); `!timestamp <time>` seeks the current track. A host `config.yaml` that sets either still applies it.
[x] Age-restricted videos were classified as `bot-check` ("set voice.cookies_file to fix") because the bot-check needle `"sign in to confirm"` also matches "Sign in to confirm your age". Fixed by ordering + a `"not a bot"` needle; regression test in test_music.py.
[ ] Known-cause resolve failures are logged as "Unexpected YouTube response" at ERROR in `enqueue_request` and `offer_search`, even when `classify_youtube_error` recognised them (age-gated, unavailable). Only `unexpected` should be ERROR; known kinds should be WARNING without the "Unexpected" wording, so normal outcomes stop landing in the Discord log channel as alarms.
[x] For a search PHRASE (not a link), results that fail as age-gated/unavailable give way to the next of the 5 search hits; links still fail with the precise reason. Tests in test_music.py.
[ ] Video searches via `!play` are ~2x slower (~9s) since the Music-first order: the Music hit is resolved, fails `_covers_query`, then YouTube is searched and resolved. If it matters, pre-reject on the flat title when it shares NO query word, or run the two searches concurrently.
[ ] `!search` and Spotify matching use regular YouTube search only, so an explicit query YouTube search hides still shows no results there (see "YouTube Music first, YouTube second"). Fixing it means filling in duration/channel for those entries (YT Music flat results lack them) or resolving each one, which costs a request per result.
[ ] Age-restricted songs still fail when EVERY search hit is gated, or when logged-out search hides the song entirely (seen live with some explicit queries). The fix is `voice.cookies_file` from an age-verified throwaway Google account - not yet set on the host.
[ ] Song queue improvements: the basics are already in (`GuildPlayer.queue`, in-order playback, paged `!queue`, `!skip`, `!move`, `!remove`, playlists). Missing: shuffle and loop/repeat modes, a "up next" hint when a track ends, and persisting the queue across restarts the way reminders are persisted.
[x] Expose music to the LLM: the `queue_song` tool lets the model queue tracks ("kronk, put on some jazz"). It routes through `voice.enqueue_request()`, the same path `!play` uses, so the model can't bypass the duration limit, queue cap or permission checks, and it only ever plays in the channel it's already in or joins the *requester's* current one - never one of its own choosing. Gated off entirely when voice playback isn't available.
[ ] DEPLOY HAZARD (src/ move): `run-bot.sh` is generated by setup-daemon-mac.sh and gitignored, so the host's copy still launches `uv run python main.py`. Deploying the src/ restructure without re-running `./setup-daemon-mac.sh` on the host leaves the runner unable to start the bot (and restart-looping). Re-run the setup script on the host as part of this deploy.
[ ] Log channel feature: the user can set a channel for bot logs, and the bot will announce when it's turning on or off.
[ ] Confirm the num_ctx reload fix on the mini: before it, `curl -s $OLLAMA/api/ps` right after a reply should have shown `context_length` 4096 (expression pass) flipping back to 16384. Compare `[TIMING] Overall response` on short messages before/after.
[ ] Adaptive thinking (investigated, not built): route `think` per message with a code heuristic (length, reasoning keywords, code blocks) - `_model_chat` already takes `think=`. FIRST run `evals/run_evals.py --runs 10 --no-think --tag action` on the mini: short messages are often action requests, and the 97% action score was measured with thinking on.
[ ] `memory.store_conversation` (an embedding call) is still awaited inside the per-channel lock after each reply; could be detached like the summary.
[ ] Optional: moderation tools (timeout/role/pin) with a permission/allowlist model - deferred by choice.

## Running

```bash
# Install dependencies
uv sync

# (Optional) Create config overrides - only add fields you want to change
# If not created, defaults from kronk_config.yaml are used
echo 'model: "llama3.1:8b"' > config.yaml  # example: just override the model

# Setup memory system (creates directory + pulls embedding model)
./setup-memory.sh

# Set environment variables
export DISCORD_BOT_TOKEN="your-discord-token"
export OLLAMA_API_KEY="your-ollama-key"  # optional, for web search

# Run (from the project root - the code is in src/)
uv run python src/main.py

# Tests (no Discord token or running bot needed)
uv run python evals/test_claims.py    # false-claim detector, ~ms
uv run python evals/test_guard.py     # the correction round in query_ollama, ~ms
uv run python evals/test_music.py     # Spotify parsing/matching, !search picker, length fallback, ~ms
uv run python evals/run_evals.py      # tool-calling evals - needs Ollama + the model
```
