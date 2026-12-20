"""Extract and describe lane results without depending on a particular adapter."""
import json
import re

from . import compat

_LOG_TIME = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:[.,]\d+)?(?:Z|[+-]\d\d:\d\d)?[ \t]+")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _matching_lines(patterns, text):
    compiled = []
    for pattern in patterns or ():
        if not isinstance(pattern, str):
            continue
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except (re.error, OverflowError, RecursionError):
            continue
    if compiled:
        for i, line in enumerate(text.splitlines()):
            if any(rx.search(line) for rx in compiled):
                yield i, line


def count_matches(patterns, text):
    """Count lines matched by any valid case-insensitive regex once each."""
    return sum(1 for _ in _matching_lines(patterns, text))


def sandbox_denials(adapter, stderr):
    """Group adjacent matching lines in the same log second, or with no timestamps.

    A repeated message within that group starts a new denial.
    """
    count, previous, second = 0, -2, None
    messages = set()
    for i, line in _matching_lines(adapter.get("denied_patterns", []), stderr):
        stamp = _LOG_TIME.match(line)
        log_second, message = (stamp[1], line[stamp.end():]) if stamp else (None, line)
        if i != previous + 1 or log_second != second or message in messages:
            count += 1
            messages.clear()
        messages.add(message)
        previous, second = i, log_second
    return count


def rejected_effort(adapter, text):
    """Detect an effort rejection from the adapter's configured patterns."""
    return any(_matching_lines(adapter.get("effort_rejected_patterns", []), text))


def model_missing(adapter, text):
    """Detect an unavailable model from the adapter's configured patterns."""
    return any(_matching_lines(adapter.get("model_missing_patterns", []), text))


def failure_reason(rc, timeout_s=None, paused_s=0.0):
    """Describe a failed exit, including whole paused seconds for a timeout."""
    if rc is None:
        return "killed or died"
    if rc == 0:
        return None
    if rc == 124:
        reason = "timeout" if timeout_s is None else f"timeout after {timeout_s}s"
        if paused_s >= 1:
            reason += f" (paused {int(paused_s)}s not counted)"
        return reason
    if rc == 127:
        return "could not start the CLI"
    if rc < 0:
        return f"killed by signal {-rc}"
    if compat.WINDOWS and rc >= 0xC0000000:
        return f"crashed (0x{rc:08X})"
    return f"exit code {rc}"


def _reject_constant(value):
    raise ValueError(value)


def structured_answer(text):
    """Read the last closed json fence, or a standalone JSON object or array."""
    if not isinstance(text, str):
        return None
    lines = re.split(r"\r\n?|\n", text)
    marker, info, start, last = "", "", 0, None
    for i, line in enumerate(lines):
        match = _FENCE.match(line)
        if not match:
            continue
        ticks, tail = match[1], match[2].strip(" \t")
        if marker:
            if ticks[0] == marker[0] and len(ticks) >= len(marker) and not tail:
                if info == "json":
                    last = (start, i)
                marker = ""
        elif ticks[0] != "`" or "`" not in tail:
            marker, info, start = ticks, tail, i + 1
    source = text if last is None else "\n".join(lines[last[0]:last[1]])
    try:
        value = json.loads(source, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
    return value if last is not None or isinstance(value, (dict, list)) else None


def field(obj, path):
    """Look up dotted dict keys and decimal list indices, naming the missing segment."""
    for segment in path.split("."):
        try:
            if isinstance(obj, dict):
                obj = obj[segment]
            elif isinstance(obj, list) and segment.isdecimal():
                obj = obj[int(segment)]
            else:
                raise KeyError(segment)
        except (IndexError, ValueError):
            raise KeyError(segment) from None
    return obj


def resolve_timeout(cfg, cli, kind, explicit=None, default=1800):
    """Prefer an explicit timeout, then valid cli:kind, cli, and kind settings."""
    if explicit is not None:
        return explicit
    timeouts = cfg.get("timeouts")
    if isinstance(timeouts, dict):
        for key in (f"{cli}:{kind}", cli, kind):
            value = timeouts.get(key)
            if type(value) is int and value > 0:
                return value
    return default


def review_warning(candidates, author_pool):
    """Warn if none of the candidates can independently review the author's diff."""
    if author_pool and not any(c.pool != author_pool and not c.needs_approval for c in candidates):
        return f"Review diversity is gone. {author_pool} wrote the diff, and a same-pool review shares its blind spots."
    return None
