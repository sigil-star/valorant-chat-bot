"""Chat commands and their playback.

Every animation is one chat message edited in place (same message id), so
frames replace each other instead of filling the chat.
"""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable

import random
import time
from dataclasses import dataclass, field

from . import art, mini
from .animator import ScrollConfig, iter_scroll_frames
from .font import render_banner

SendFn = Callable[[str, str | None], Awaitable[str | None]]
# Returns True when another command is waiting: the animation then jumps to
# its last frame so the queue keeps moving.
SkipFn = Callable[[], bool]


def _never() -> bool:
    return False


async def _send(send_fn: SendFn, text: str, mid: str | None) -> str | None:
    """One retry after a short pause; a second failure ends the animation."""
    try:
        return await send_fn(text, mid)
    except Exception:
        await asyncio.sleep(1.0)
        return await send_fn(text, mid)

_HANGUL_FILLER = "\u3164"
_NBSP = "\u00a0"


def _char_units(ch: str) -> float:
    """Approximate width of `ch` in Hangul-Filler (U+3164) units in Valorant's font."""
    if ch in "█░▒▓":
        return 1.05
    if ch in ".,'`!|iIl1:; ":
        return 0.22
    if ch in "()[]{}/\\-_~^*+<>":
        return 0.34
    if ch in "mwMW@":
        return 0.62
    if ch == _NBSP:
        return 0.24
    return 0.44


def pack_single_bubble(
    rows: list[str],
    *,
    line_units: float = 29.8,
    lead_units: int = 25,
) -> str:
    """Pack multiple rows into ONE Valorant chat message using Hangul Filler wrapping.

    A full Valorant chat line is ~31.5 Hangul-Filler units wide. Padding each row
    to ~29.8 units (safely under 31.5) ensures NO trailing filler ever spills onto
    the start of the next line, while still forcing the next atomic row to wrap
    cleanly to column 0.
    """
    parts: list[str] = [_HANGUL_FILLER * lead_units]
    for i, raw in enumerate(rows):
        row = raw.replace(" ", _NBSP)
        units = sum(_char_units(ch) for ch in row)
        if i + 1 < len(rows):
            pad = max(1, int(line_units - units))
            parts.append(row + (_HANGUL_FILLER * pad))
        else:
            parts.append(row)
    return " ".join(parts)


async def _play_single(
    frames: list[str],
    send_fn: SendFn,
    *,
    delay: float = 0.55,
    initial_mid: str | None = None,
    skip: SkipFn = _never,
) -> str | None:
    mid: str | None = initial_mid
    i = 0
    while i < len(frames):
        got = await _send(send_fn, frames[i], mid)
        if mid is None and got:
            mid = got
        if i + 1 < len(frames):
            await asyncio.sleep(delay)
            if skip():
                i = len(frames) - 1
                continue
        i += 1
    if mid and len(frames) > 1:
        # same as _play_multiline: the last edit only draws once another follows
        await asyncio.sleep(min(delay, 0.4))
        await _send(send_fn, _nudge(frames[-1]), mid)
    return mid


_BLOCKS = set("█▓▒░")
BUBBLE_WIDTH = 26  # blocks per chat line that never spill (27–28 measured, 26 safe)


def pack_block_rows(rows: list[str], width: int = BUBBLE_WIDTH) -> str:
    """Pack block-character rows into ONE chat message.

    Every row is centred and padded with ░ to exactly `width` blocks and rows are
    joined with plain spaces. Two rows can't share a chat line, so each wraps onto
    its own line; the first row can't fit beside the `(Team) Name:` header either.
    Unlike Hangul-filler padding this never splits a row: Valorant may break a line
    inside a run of fillers, which staggered wide rows.
    """
    out = []
    for r in rows:
        r = r[:width]
        left = (width - len(r)) // 2
        out.append("░" * left + r + "░" * (width - len(r) - left))
    return " ".join(out)


def pack_rows(rows: list[str]) -> str:
    if rows and all(set(r) <= _BLOCKS for r in rows):
        return pack_block_rows(rows)
    return pack_single_bubble(rows)


def _nudge(payload: str) -> str:
    """Flip one corner cell (░↔▒) so an otherwise identical frame counts as a change."""
    if payload[:1] == "░":
        return "▒" + payload[1:]
    if payload[:1] == "▒":
        return "░" + payload[1:]
    return payload + " "


async def _play_multiline(
    frames: list[list[str]],
    send_fn: SendFn,
    *,
    frame_delay: float = 0.55,
    initial_mid: str | None = None,
    skip: SkipFn = _never,
) -> list[str]:
    """Animate a multi-line graphic inside ONE single chat message ID."""
    if not frames:
        return []
    mid: str | None = initial_mid
    i = 0
    while i < len(frames):
        got = await _send(send_fn, pack_rows(frames[i]), mid)
        if mid is None and got:
            mid = got
        if i + 1 < len(frames):
            await asyncio.sleep(frame_delay)
            if skip():
                i = len(frames) - 1
                continue
        i += 1
    if mid and len(frames) > 1:
        # An open chat box draws an edit only when a *different* one arrives
        # after it, so follow the last frame with a near-identical copy.
        await asyncio.sleep(min(frame_delay, 0.4))
        await _send(send_fn, _nudge(pack_rows(frames[-1])), mid)
    return [mid] if mid else []


# ── Multi-row LED marqueeing banner (single bubble!) ─────────────────────


# (columns per frame, seconds per frame)
BANNER_SPEEDS = {"slow": (2, 0.5), "normal": (3, 0.4), "fast": (4, 0.35)}

# Edits per animation. Riot quietly drops chat updates when they come too
# fast, so loops are trimmed to stay under this.
MAX_EDITS = 40
# Banners play once and stay short; long text scrolls faster instead.
BANNER_MAX_EDITS = 16


ONCE = 10_000  # loop_from for animations that tell a story: never replayed


def _looped(frames: list, loops: int, start: int = 0) -> list:
    """Repeat frames[start:] so a loop never jumps back to an intro."""
    head, body = frames[:start], frames[start:]
    if not body:
        return frames
    n = max(1, min(int(loops), (MAX_EDITS - len(head)) // len(body)))
    return head + body * n


async def play_led_marquee_banner(
    text: str,
    send_fn: SendFn,
    *,
    speed: str = "normal",
    initial_mid: str | None = None,
    skip: SkipFn = _never,
    **_legacy,
) -> list[str]:
    """LED banner that scrolls right-to-left inside ONE chat bubble, once."""
    step, delay = BANNER_SPEEDS.get(speed, BANNER_SPEEDS["normal"])
    text = (text or "GLHF <3").strip()
    frames = art.frames_marquee(text, step=step, loops=1)
    while len(frames) > BANNER_MAX_EDITS:
        step += 1
        frames = art.frames_marquee(text, step=step, loops=1)
    return await _play_multiline(
        [art.to_blocks(f) for f in frames], send_fn, frame_delay=delay,
        initial_mid=initial_mid, skip=skip,
    )


# ── Single-line animations ──────────────────────────────────────────


def _build_sparkle_frames(text: str) -> list[str]:
    label = text.strip() or "cute"
    return [
        f". * + {label} + * .",
        f"* + ~ {label} ~ + *",
        f"+ ~ * {label} * ~ +",
        f"~ * + {label} + * ~",
        f"* + ~ {label} ~ + *",
    ]


def _build_dance_frames(caption: str = "") -> list[str]:
    tail = f" {caption}" if caption else ""
    return [
        f"~ <(^-^)> ~{tail}",
        f"* \\(^-^)/ *{tail}",
        f"~ /(^-^)\\ ~{tail}",
        f"* <(^o^)> *{tail}",
        f"~ \\(^w^)/ ~{tail}",
        f"* <(^-^)> <3{tail}",
    ]


def _build_loading_frames(text: str) -> list[str]:
    label = text.strip() or "carrying"
    steps = [(2, "20%"), (4, "40%"), (6, "60%"), (8, "80%"), (10, "100%")]
    frames = []
    for filled, pct in steps:
        bar = "█" * filled + "░" * (10 - filled)
        frames.append(f"[{bar}] {pct} {label}")
    frames.append(f"* [██████████] {label} ready! <3 *")
    return frames


def _build_typewriter_frames(text: str) -> list[str]:
    label = text.strip() or "hello <3"
    frames: list[str] = []
    step = max(1, len(label) // 8)
    for i in range(step, len(label) + 1, step):
        frames.append(f"> {label[:i]}_")
    if not frames or not frames[-1].startswith(f"> {label}"):
        frames.append(f"> {label}_")
    frames.append(f"* {label} *")
    return frames


# ── Command registry ─────────────────────────────────────────────────────

_8BALL = (
    "it is certain", "without a doubt", "yes, definitely", "ask again after the round",
    "signs point to yes", "outlook not so good", "my sources say no", "very doubtful",
    "concentrate and ask again", "yes — if you stop dry peeking",
)

Builder = Callable[[str, random.Random], list[art.Grid]]


@dataclass(frozen=True)
class Command:
    name: str
    help: str
    build: Builder | None = None          # pixel-art frames (one bubble, edited in place)
    line: Callable[[str], list[str]] | None = None  # single-line frames
    text: Callable[[str, random.Random], str] | None = None  # one plain reply
    aliases: tuple[str, ...] = ()
    delay: float = 0.6
    sample_arg: str = ""
    group: str = "art"
    loop_from: int = 0  # frame a loop restarts at; ONCE plays it a single time


def _first(frames_and_result):  # dice/coin builders also return the result
    return frames_and_result[0]


COMMANDS: list[Command] = [
    # big callouts
    Command("gg", "big GG", lambda a, r: art.frames_big("GG"), aliases=("ggs",), group="callouts", loop_from=-2),
    Command("ez", "big EZ", lambda a, r: art.frames_big("EZ"), group="callouts", loop_from=-2),
    Command("nt", "big NT", lambda a, r: art.frames_big("NT"), group="callouts", loop_from=-2),
    Command("wp", "big WP", lambda a, r: art.frames_big("WP"), group="callouts", loop_from=-2),
    Command("ty", "big TY", lambda a, r: art.frames_big("TY"), group="callouts", loop_from=-2),
    Command("ace", "flashing ACE (or ;ace TEXT)", lambda a, r: art.frames_ace(a.upper()[:4]), sample_arg="", group="callouts"),
    Command("count", "3-2-1-GO countdown (;count 5)", lambda a, r: art.frames_countdown(a), delay=1.0, aliases=("countdown",), group="callouts", loop_from=ONCE),
    Command("wave", "text riding a wave", lambda a, r: art.frames_wave(a or "GLHF"), sample_arg="GLHF", group="callouts"),
    Command("flip", "flashing inverted text", lambda a, r: art.frames_flip(a or "GG"), aliases=("invert",), sample_arg="EZ", group="callouts"),
    # sprites
    Command("skull", "skull with glowing eyes", lambda a, r: art.frames_skull(a), aliases=("dead",), group="art"),
    Command("heart", "beating heart", lambda a, r: art.frames_heart(a), aliases=("love",), sample_arg="TY", group="art"),
    Command("crown", "crown + MVP", lambda a, r: art.frames_crown(a.upper()), aliases=("mvp", "king"), group="art"),
    Command("fire", "flames", lambda a, r: art.frames_fire(a), aliases=("lit", "onfire"), group="art"),
    Command("cat", "blinking cat", lambda a, r: art.frames_cat(a), aliases=("kitty", "meow"), group="art"),
    Command("bunny", "bunny with flopping ears", lambda a, r: art.frames_bunny(a), aliases=("bun",), group="art"),
    Command("ghost", "floating ghost", lambda a, r: art.frames_ghost(a), aliases=("boo",), group="art"),
    Command("frog", "frog catching a fly", lambda a, r: art.frames_frog(a), aliases=("ribbit",), group="art"),
    Command("jett", "kunai volley", lambda a, r: art.frames_jett(a), aliases=("knives", "kunai"), group="art"),
    Command("star", "shooting star", lambda a, r: art.frames_star(a), aliases=("wish",), group="art", loop_from=4),
    Command("spike", "spike timer that blows up", lambda a, r: art.frames_spike(a.upper()), aliases=("bomb",), delay=0.8, group="art", loop_from=ONCE),
    Command("xhair", "crosshair bloom", lambda a, r: art.frames_xhair(a), aliases=("crosshair", "aim"), group="art"),
    Command("matrix", "falling code rain", lambda a, r: art.frames_matrix(a, r), aliases=("rain",), group="art"),
    Command("rocket", "rocket launch", lambda a, r: art.frames_rocket(a.upper()), aliases=("launch",), group="art", loop_from=ONCE),
    Command("trophy", "shining trophy", lambda a, r: art.frames_trophy(a.upper()), aliases=("win",), group="art", loop_from=ONCE),
    Command("thumbs", "bouncing thumbs up", lambda a, r: art.frames_thumbs(a), aliases=("like", "nice"), group="art"),
    Command("smile", "winking smiley", lambda a, r: art.frames_smile(a), aliases=("wink",), group="art"),
    Command("eyes", "eyes looking around", lambda a, r: art.frames_eyes(a), aliases=("look", "sus"), group="art"),
    Command("bolt", "lightning strike", lambda a, r: art.frames_bolt(a), aliases=("zap",), group="art"),
    Command("rip", "tombstone rises", lambda a, r: art.frames_rip(a.upper()), aliases=("grave",), group="art", loop_from=ONCE),
    Command("radar", "radar sweep", lambda a, r: art.frames_radar(a), aliases=("scan",), group="art"),
    Command("hp", "health bar draining", lambda a, r: art.frames_hp(a), aliases=("health",), delay=0.7, group="art", loop_from=ONCE),
    Command("clutch", "flashing 1vN (;clutch 3)", lambda a, r: art.frames_clutch(a), sample_arg="4", group="art"),
    # games
    Command("dice", "roll a die", lambda a, r: _first(art.frames_dice(a, r)), aliases=("roll",), group="games", loop_from=ONCE),
    Command("coin", "flip a coin", lambda a, r: _first(art.frames_coin(a, r)), aliases=("flipcoin",), group="games", loop_from=ONCE),
    Command("8ball", "answers a yes/no question", text=lambda a, r: f"🎱 {r.choice(_8BALL)}", group="games"),
    # one-line emotes
    Command("hi", "waves hello", line=mini.frames("hi"), aliases=("hello",), group="mini", loop_from=1),
    Command("hug", "two friends hugging", line=mini.frames("hug"), group="mini", loop_from=3),
    Command("kiss", "blows a kiss", line=mini.frames("kiss"), aliases=("mwah",), group="mini", loop_from=ONCE),
    Command("hearts", "row of hearts", line=mini.frames("hearts"), group="mini"),
    Command("nya", "tiny cat", line=mini.frames("nya"), aliases=("neko",), group="mini"),
    Command("dance", "dancing emoticon", line=_build_dance_frames, group="mini"),
    Command("party", "celebrating", line=mini.frames("party"), aliases=("yay",), group="mini"),
    Command("shrug", "shrugs", line=mini.frames("shrug"), aliases=("idk",), group="mini", loop_from=2),
    Command("cry", "crying", line=mini.frames("cry"), aliases=("sad",), group="mini", loop_from=2),
    Command("rage", "getting angrier", line=mini.frames("rage"), aliases=("mad",), group="mini", loop_from=2),
    Command("sleep", "falls asleep", line=mini.frames("sleep"), aliases=("zzz", "afk"), group="mini", loop_from=1),
    Command("pew", "shoots someone", line=mini.frames("pew"), aliases=("shoot",), group="mini", loop_from=ONCE),
    Command("table", "flips a table", line=mini.frames("table"), aliases=("tableflip",), group="mini", loop_from=ONCE),
    Command("fish", "swimming fish", line=mini.frames("fish"), group="mini"),
    Command("rose", "growing rose", line=mini.frames("rose"), aliases=("flower",), group="mini", loop_from=ONCE),
    Command("mouse", "mouse escaping a cat", line=mini.frames("mouse"), group="mini", loop_from=ONCE),
    Command("shark", "shark attack", line=mini.frames("shark"), group="mini", loop_from=ONCE),
    Command("crab", "snapping crab", line=mini.frames("crab"), group="mini"),
    Command("worm", "inching worm", line=mini.frames("worm"), group="mini"),
    Command("spider", "creepy spider", line=mini.frames("spider"), group="mini"),
    Command("monkey", "cheeky monkey", line=mini.frames("monkey"), aliases=("ape",), group="mini"),
    Command("pig", "oinking pig", line=mini.frames("pig"), aliases=("oink",), group="mini"),
    Command("robot", "beeping robot", line=mini.frames("robot"), aliases=("beep",), group="mini"),
    Command("vibe", "listening to music", line=mini.frames("vibe"), aliases=("music",), group="mini"),
    Command("rock", "rock on", line=mini.frames("rock"), aliases=("metal",), group="mini"),
    Command("punch", "knocks someone out", line=mini.frames("punch"), aliases=("ko",), group="mini", loop_from=ONCE),
    Command("sword", "draws a sword", line=mini.frames("sword"), aliases=("blade",), group="mini", loop_from=ONCE),
    Command("coffee", "coffee break", line=mini.frames("coffee"), aliases=("brb",), group="mini", loop_from=ONCE),
    # one-line text effects
    Command("sparkle", "sparkly text", line=_build_sparkle_frames, group="text"),
    Command("loading", "loading bar", line=_build_loading_frames, aliases=("load",), group="text", loop_from=ONCE),
    Command("type", "typewriter text", line=_build_typewriter_frames, delay=0.45, group="text", loop_from=ONCE),
]

_BY_NAME: dict[str, Command] = {}
for _c in COMMANDS:
    for _n in (_c.name, *_c.aliases):
        _BY_NAME[";" + _n] = _c

# unlisted: kept out of COMMANDS so it never shows in ;help or the app
_BY_NAME[";whoisdaddy"] = Command("whoisdaddy", "", text=lambda a, r: "mantras#lol is my daddy!", group="")


MAX_HELP = 480  # longest message known to send


def help_text(disabled: frozenset[str] = frozenset()) -> str:
    names = " ".join(";" + c.name for c in COMMANDS if c.name not in disabled)
    text = f";banner <text> {names}"
    if len(text) > MAX_HELP:  # drop whole names, never half of one
        text = text[: MAX_HELP - 4].rsplit(" ", 1)[0] + " ..."
    return text


def catalog() -> list[dict[str, str]]:
    """Every chat command with its group, for the desktop app and ;help."""
    from .chat_commands import STATS_COMMANDS

    items = [{"name": "banner", "group": "banner", "help": "LED text scrolling right to left"}]
    items += [{"name": c.name, "group": c.group, "help": c.help} for c in COMMANDS]
    items += [{"name": n, "group": "stats", "help": h} for n, h in STATS_COMMANDS]
    return items




def parse_effect_command(
    body: str, disabled: frozenset[str] = frozenset()
) -> tuple[str, str] | None:
    raw = (body or "").strip()
    if not raw.startswith(";"):
        return None
    parts = raw.split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd in (";help", ";commands"):
        return cmd, arg
    c = _BY_NAME.get(cmd)
    if c is None or c.name in disabled:
        return None
    return cmd, arg


@dataclass
class CommandGate:
    """Keeps teammates from flooding chat (Riot silently drops messages when you spam).

    One animation at a time, at least `per_user` seconds between one person's
    commands and `global_gap` seconds between any two.
    """

    per_user: float = 8.0
    global_gap: float = 2.5
    _last_user: dict[str, float] = field(default_factory=dict)
    _last_any: float = 0.0
    _busy: bool = False

    def allow(self, who: str, *, exempt: bool = False) -> bool:
        now = time.monotonic()
        if self._busy:
            return False
        if not exempt:
            if now - self._last_any < self.global_gap:
                return False
            if now - self._last_user.get(who, -1e9) < self.per_user:
                return False
        self._last_any = now
        self._last_user[who] = now
        return True

    def busy(self, value: bool) -> None:
        self._busy = value


async def play_effect(
    cmd: str,
    arg: str,
    send_fn: SendFn,
    *,
    delay: float | None = None,
    initial_mid: str | None = None,
    rng: random.Random | None = None,
    disabled: frozenset[str] = frozenset(),
    loops: int = 2,
    skip: SkipFn = _never,
) -> list[str]:
    cmd = cmd.lower().strip()
    rng = rng or random.Random()
    if cmd in (";help", ";commands"):
        mid = await _send(send_fn, help_text(disabled), initial_mid)
        return [mid] if mid else []
    c = _BY_NAME.get(cmd)
    if c is None:
        return []
    d = c.delay if delay is None else delay
    if c.text is not None:
        mid = await _send(send_fn, c.text(arg, rng), initial_mid)
        return [mid] if mid else []
    if c.line is not None:
        mid = await _play_single(
            _looped(c.line(arg), loops, c.loop_from), send_fn, delay=d, initial_mid=initial_mid, skip=skip
        )
        return [mid] if mid else []
    frames = c.build(arg, rng) if c.build else []
    if not frames:
        return []
    return await _play_multiline(
        _looped([art.to_blocks(f) for f in frames], loops, c.loop_from), send_fn, frame_delay=d,
        initial_mid=initial_mid, skip=skip,
    )
