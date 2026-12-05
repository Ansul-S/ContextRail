"""Current context usage, read from the end of a Claude Code transcript.

Claude Code counts context as input + cache_creation + cache_read tokens of
the latest main-thread assistant message, and since 2.1.336 it measures them
against the auto-compact window: the space it compacts in, which /context and
the status line show as 100%. On most current 1M-window models that is about
400k, and Claude Code compacts once a buffer below it is reached. Hook payloads
carry neither size, so the window comes from config, from what the optional
status-line wrapper recorded, from Claude Code's own settings, or is inferred
from the model name.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from . import config
from .store import claude_slug, read_json

DEFAULT_WINDOW = 200_000
LARGE_WINDOW = 1_000_000
# Claude Code's auto-compact window on most current 1M-window models ("near 400K", 2.1.334). Claude
# Code sets it per account and model, so without a status-line report it is an estimate.
LARGE_COMPACT_WINDOW = 400_000
# Claude Code reads a smaller CLAUDE_CODE_AUTO_COMPACT_WINDOW as this.
MIN_COMPACT_WINDOW = 100_000
# Model names as Claude Code's own models are named, with or without a provider prefix or date.
FAMILY_RE = re.compile(r"claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d{1,2})(?!\d))?")
LEGACY_RE = re.compile(r"claude-(?:instant|2|3)\b")
SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)([km]?)")
# Sources that give the window Claude Code uses; the others are inferred.
EXACT_SOURCES = ("config", "statusline", "claude")
CHUNK = 256 * 1024
MAX_SCAN = 16 * 1024 * 1024
REPORT_FRESH = 24 * 3600
SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
# Transcript attachments in which Claude Code lists skills, agents, MCP instructions and deferred tools.
LISTINGS = ("skill_listing", "agent_listing_delta", "mcp_instructions_delta", "deferred_tools_delta")
_LISTING_BYTES = tuple(f'"{name}"'.encode() for name in LISTINGS)
# Claude Code writes the reply that ends a turn to the transcript around the time the Stop hook
# runs: before it, about 0.06 s after it starts, or only once it returns (all measured, 2.1.309).
# Read before it, the context is the one of the reply before.
REPLY_WAIT = 0.5
REPLY_POLL = 0.02
REPLY_TAIL = 500
# Each transcript entry names the Claude Code version that wrote it, as "version".
VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
VERSION_LINES = 20


@dataclass(frozen=True)
class Usage:
    tokens: int
    model: str
    window: int  # the window Claude Code measures context against (see resolve_window)
    window_source: str  # config | statusline | claude | model | estimated | observed | assumed
    full: Optional[int] = None  # the model's whole window, when known

    @property
    def pct(self) -> float:
        return 100.0 * self.tokens / self.window

    def describe(self) -> str:
        """As in "307,561 tokens of context (77% of the 400k auto-compact window)": the share
        Claude Code's /context and status line show, rounded as they round it."""
        exact = self.window_source in EXACT_SOURCES
        share = f"{'' if exact else '≈'}{percent(self.tokens, self.window)}%"
        if self.full and self.window < self.full:
            what = f"the {short(self.window)} auto-compact window"
        else:
            what = f"a {short(self.window)} window"
        note = f", {self.window_source}" if self.window_source in ("estimated", "assumed") else ""
        return f"{self.tokens:,} tokens of context ({share} of {what}{note})"


def percent(tokens: int, window: int) -> int:
    """tokens as a whole percentage of window, rounded half up as Claude Code rounds it."""
    return int(100 * tokens / window + 0.5) if window > 0 else 0


def short(tokens: int) -> str:
    """200k, 400k, 1M, 1.5M."""
    return f"{tokens / LARGE_WINDOW:g}M" if tokens >= LARGE_WINDOW else f"{round(tokens / 1000)}k"


def reverse_lines(path: str, max_bytes: int = MAX_SCAN) -> Iterator[bytes]:
    """Yield the non-empty lines of a file, last line first."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        start = max(0, pos - max_bytes)
        tail = []  # pieces of the line being assembled, latest piece first
        while pos > start:
            step = min(CHUNK, pos - start)
            pos -= step
            f.seek(pos)
            parts = f.read(step).split(b"\n")
            tail.append(parts[-1])
            if len(parts) > 1:
                line = b"".join(reversed(tail))
                if line.strip():
                    yield line
                for middle in reversed(parts[1:-1]):
                    if middle.strip():
                        yield middle
                tail = [parts[0]]
        if pos == 0:
            line = b"".join(reversed(tail))
            if line.strip():
                yield line


def claude_projects() -> Path:
    """The folder where Claude Code keeps a transcript folder per working directory."""
    return config.claude_dir() / "projects"


def session_report(session_id: str) -> Optional[Path]:
    """Where the status-line wrapper records a session's window size, or None
    for an id that is not safe as a file name."""
    if not SESSION_ID_RE.fullmatch(session_id):
        return None
    return config.home() / "sessions" / f"{session_id}.json"


def reported_window(session_id: str) -> Optional[Tuple[int, int]]:
    """The window Claude Code measured this session's context against, as the status line reported it
    in the last 24 hours, and the model's whole window: (compact window, whole window)."""
    path = session_report(session_id)
    report = read_json(path) if path else {}
    window, stamp = report.get("window"), report.get("ts")
    if not isinstance(window, int) or window <= 0 or not isinstance(stamp, (int, float)):
        return None
    if not 0 <= time.time() - stamp < REPORT_FRESH:
        return None
    compact = report.get("compact_window")  # absent in reports written before ContextRail 0.7
    compact = compact if isinstance(compact, int) and 0 < compact <= window else window
    return compact, window


def transcripts(cwd: Path) -> List[Path]:
    """Claude Code transcripts of sessions started in cwd, newest first."""
    found = set()
    for folder in {cwd, cwd.resolve()}:
        found.update((claude_projects() / claude_slug(folder)).glob("*.jsonl"))
    return sorted(found, key=lambda path: path.stat().st_mtime, reverse=True)


def model_window(model: str) -> Optional[int]:
    """The model's whole context window, from its name: 1M with a [1m] tag and for the models that have
    it (Opus and Sonnet 4.6 and later, Haiku 5 and later, Fable), 200k for older ones, None for a name
    ContextRail doesn't recognise."""
    name = model.lower()
    if "[1m]" in name:
        return LARGE_WINDOW
    match = FAMILY_RE.search(name)
    if match is None:
        return DEFAULT_WINDOW if LEGACY_RE.search(name) else None
    family, version = match.group(1), (int(match.group(2)), int(match.group(3) or 0))
    if family == "fable" or version >= (5, 0) or (family in ("opus", "sonnet") and version >= (4, 6)):
        return LARGE_WINDOW
    return DEFAULT_WINDOW


def parse_size(value: Any) -> Optional[int]:
    """A window size as Claude Code's settings write it: 400000, "400000", "400k" or "0.4M"."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    if not isinstance(value, str):
        return None
    match = SIZE_RE.fullmatch(value.strip().lower().replace(",", "").replace("_", ""))
    if match is None:
        return None
    number, unit = match.groups()
    size = round(float(number) * {"": 1, "k": 1_000, "m": 1_000_000}[unit])
    return size if size > 0 else None


def _truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _same_model(key: str, model: str) -> bool:
    """Whether a model name in Claude Code's per-model settings names this model: the same name
    without a [1m] tag, date or provider prefix, or its family's alias, such as "opus"."""
    def plain(name: str) -> str:
        name = name.lower().replace("[1m]", "").strip()
        name = name[name.find("claude-"):] if "claude-" in name else name
        return re.sub(r"-\d{8}$", "", name)

    key, name = plain(key), plain(model)
    if key in ("opus", "sonnet", "haiku", "fable"):
        match = FAMILY_RE.search(name)
        return match is not None and match.group(1) == key
    return bool(key) and key == name


def claude_setting(model: str, cwd: Optional[Path] = None) -> Any:
    """What Claude Code's own environment and settings say about the auto-compact window for this
    model: a size in tokens, "off" when auto-compaction is off, or None for its default ("auto").
    Reads the variables Claude Code reads, then the user's, the project's and the local settings
    files, where /autocompact saves its size; managed settings and ~/.claude.json are not read."""
    if _truthy(os.environ.get("DISABLE_COMPACT")) or _truthy(os.environ.get("DISABLE_AUTO_COMPACT")):
        return "off"
    size = parse_size(os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"))
    if size:
        return max(size, MIN_COMPACT_WINDOW)
    paths = [config.claude_dir() / "settings.json"]
    if cwd is not None:
        paths += [cwd / ".claude" / "settings.json", cwd / ".claude" / "settings.local.json"]
    enabled: Any = None
    default: Any = None
    by_model: Dict[str, Any] = {}
    for path in paths:  # later files win, as in Claude Code
        settings = read_json(path)
        if isinstance(settings.get("autoCompactEnabled"), bool):
            enabled = settings["autoCompactEnabled"]
        per_model = {
            key: value["autoCompactWindow"]
            for key, value in _object(settings.get("modelSettings")).items()
            if isinstance(value, dict) and "autoCompactWindow" in value
        }
        if "autoCompactWindow" in settings:
            default, by_model = settings["autoCompactWindow"], per_model
        else:
            by_model.update(per_model)
    if enabled is False:
        return "off"
    value = next((value for key, value in by_model.items() if _same_model(key, model)), default)
    size = parse_size(value)
    return max(size, MIN_COMPACT_WINDOW) if size else None


def resolve_window(
    model: str, tokens: int, configured: Optional[int], reported: Any = None, setting: Any = None,
) -> Tuple[int, str]:
    """The window ContextRail measures context against: the one Claude Code measures it against,
    which is its auto-compact window, or the model's whole window when auto-compaction is off.
    reported: the status line's (compact window, whole window), or a bare size. setting: what
    claude_setting() found. Returns (size, source)."""
    if configured:
        return configured, "config"
    if reported:
        return (reported[0] if isinstance(reported, tuple) else reported), "statusline"
    full = model_window(model)
    if isinstance(setting, int):
        return (min(setting, full) if full else setting), "claude"
    if setting == "off":
        if full:
            return full, "claude"
        return (LARGE_WINDOW, "observed") if tokens > DEFAULT_WINDOW else (DEFAULT_WINDOW, "assumed")
    if full == LARGE_WINDOW:
        # Context past the usual auto-compact window means this account compacts later: at the whole window.
        return (LARGE_WINDOW, "observed") if tokens > LARGE_COMPACT_WINDOW else (LARGE_COMPACT_WINDOW, "estimated")
    if full:
        return full, "model"
    if tokens > DEFAULT_WINDOW:
        return LARGE_WINDOW, "observed"  # Claude Code compacts a model it doesn't know at its whole window
    return DEFAULT_WINDOW, "assumed"


def _object(value: Any) -> Dict[str, Any]:
    """A transcript field that should be a JSON object, or {} when it is anything else."""
    return value if isinstance(value, dict) else {}


def _context_tokens(entry: Any) -> int:
    """The context of a main-thread assistant message in a transcript, or 0 for any other entry."""
    if not isinstance(entry, dict) or entry.get("type") != "assistant" or entry.get("isSidechain"):
        return 0
    usage = _object(_object(entry.get("message")).get("usage"))
    counts = [usage.get(key) for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
    return sum(count for count in counts if isinstance(count, int) and not isinstance(count, bool) and count > 0)


def claude_version(transcript_path: Optional[str]) -> Optional[Tuple[int, int, int]]:
    """The Claude Code version that wrote the latest entries of a transcript, or None."""
    if not transcript_path:
        return None
    try:
        for number, raw in enumerate(reverse_lines(transcript_path)):
            if number >= VERSION_LINES:
                break
            if b'"version"' not in raw:
                continue
            entry = _parse(raw)
            version = entry.get("version") if isinstance(entry, dict) else None
            match = VERSION_RE.match(version) if isinstance(version, str) else None
            if match:
                return tuple(int(part) for part in match.groups())  # type: ignore[return-value]
    except OSError:
        return None
    return None


def last_usage(
    transcript_path: Optional[str], configured_window: Optional[int] = None, cwd: Optional[Path] = None,
) -> Optional[Usage]:
    """The context at the latest main-thread reply, and the window it is measured against.
    cwd: the project folder, for its Claude Code settings."""
    if not transcript_path:
        return None
    try:
        for raw in reverse_lines(transcript_path):
            if b'"usage"' not in raw or b'"assistant"' not in raw:
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            tokens = _context_tokens(entry)
            if tokens <= 0:
                continue  # synthetic or error messages carry no usage
            model = str(_object(entry.get("message")).get("model") or "")
            # Transcripts are named <session id>.jsonl, the id the status line reports under.
            reported = None if configured_window else reported_window(Path(transcript_path).stem)
            setting = None if configured_window or reported else claude_setting(model, cwd)
            window, source = resolve_window(model, tokens, configured_window, reported, setting)
            full = reported[1] if reported else model_window(model)
            if source == "observed" or (full and window > full):
                full = max(full or 0, window)
            return Usage(tokens=tokens, model=model, window=window, window_source=source, full=full)
    except OSError:
        return None
    return None


def start_tokens(transcript_path: Optional[str]) -> Optional[int]:
    """What the session holds before any work, mostly Claude Code's own system prompt,
    tools and listings. None until there is a reply to read it from."""
    return session_start(transcript_path)[0]


def _parse(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _reply_id(entry: Any) -> Any:
    return _object(entry.get("message")).get("id") if isinstance(entry, dict) else None


def session_start(transcript_path: Optional[str]) -> Tuple[Optional[int], bool]:
    """The context at the session's first main-thread reply, or at the first one after the
    latest compaction, and whether that is final: it is once the next reply exists.

    Claude Code usually sends its listings of skills, agents, MCP instructions and deferred
    tools with the first request. In sessions started by a plugin's prompt it can send them
    with the second (measured: about 30k tokens), so then the start is the second reply's
    context, which also holds the first step's tool results."""
    if not transcript_path:
        return None, False
    first = first_id = start = None
    late = False
    try:
        with open(transcript_path, "rb") as f:
            for raw in f:
                if b'"compact_boundary"' in raw and _is_boundary(_parse(raw)):
                    first = first_id = start = None
                    late = False
                elif start is not None:
                    continue
                elif first is not None and any(name in raw for name in _LISTING_BYTES) and _is_listing(_parse(raw)):
                    late = True
                elif b'"usage"' in raw:
                    entry = _parse(raw)
                    tokens = _context_tokens(entry)
                    if tokens and first is None:
                        first, first_id = tokens, _reply_id(entry)
                    elif tokens and (first_id is None or _reply_id(entry) != first_id):
                        start = tokens if late else first
    except OSError:
        return None, False
    return (start, True) if start is not None else (first, False)


def _is_boundary(entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("type") == "system" and entry.get("subtype") == "compact_boundary"


def _is_listing(entry: Any) -> bool:
    if not isinstance(entry, dict) or entry.get("type") != "attachment" or entry.get("isSidechain"):
        return False
    return _object(entry.get("attachment")).get("type") in LISTINGS


def last_assistant_text(transcript_path: Optional[str]) -> str:
    """Text of the latest main-thread assistant message.

    Fallback for Claude Code versions whose Stop payload lacks
    last_assistant_message. Each content block is its own transcript line,
    so this joins the text blocks that share the latest message id.
    """
    if not transcript_path:
        return ""
    texts = []
    message_id = None
    try:
        for raw in reverse_lines(transcript_path):
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("isSidechain"):
                continue
            kind = entry.get("type")
            if kind == "user" and message_id is not None:
                break
            if kind != "assistant":
                continue
            message = _object(entry.get("message"))
            current = message.get("id")
            if message_id is not None and current != message_id:
                break
            content = message.get("content")
            blocks = [
                block["text"]
                for block in (content if isinstance(content, list) else [])
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
            ]
            if message_id is None and not blocks:
                continue
            message_id = current
            texts.extend(reversed(blocks))
    except OSError:
        return ""
    return "\n".join(reversed(texts))


def _squash(text: str) -> str:
    return "".join(text.split())


def await_reply(transcript_path: Optional[str], message: Optional[str], timeout: Optional[float] = None) -> bool:
    """Wait until the transcript's latest main-thread reply is `message`, the Stop payload's
    last_assistant_message, so the context read next is the one at the end of the turn.

    Whitespace is left out of the comparison, and only the end of the message is compared.
    True once the reply is there; False with nothing to compare, or after the wait."""
    tail = _squash(message or "")[-REPLY_TAIL:]
    if not transcript_path or not tail:
        return False
    deadline = time.monotonic() + (REPLY_WAIT if timeout is None else timeout)
    while True:
        if _squash(last_assistant_text(transcript_path)).endswith(tail):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(REPLY_POLL)
