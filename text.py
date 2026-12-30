"""Cleaning, redaction and formatting of message text."""
import html
import re
from datetime import datetime, timezone

_R = "[REDACTED]"
_SECRETS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), _R),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), _R),
    (re.compile(r"\bxox[a-z]-[A-Za-z0-9-]{10,}|\bxapp-[A-Za-z0-9-]{10,}"), _R),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{15,}|sk-[\w-]{20,})"), _R),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"), _R),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 " + _R),
    (re.compile(r"(?i)\b(\w*(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|token))"
                r"(\"?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|\S+)"), r"\1\2" + _R),
]


def redact(s):
    """Best effort. Runs before text reaches the database, Jira or an AI model."""
    for rx, repl in _SECRETS:
        s = rx.sub(repl, s)
    return s


def clean(s, name_of):
    """Slack markup -> plain text."""
    s = re.sub(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>", lambda m: "@" + name_of(m[1]), s or "")
    s = re.sub(r"<#\w+\|([^>]*)>", r"#\1", s)
    s = re.sub(r"<!(\w+)[^>]*>", r"@\1", s)
    s = re.sub(r"<([^|>]+)\|([^>]+)>", lambda m: m[1] if m[2] in m[1] else f"{m[2]} ({m[1]})", s)
    s = re.sub(r"<([^>]+)>", r"\1", s)
    return html.unescape(s).strip()


def take_pin(s):
    """Typing :pushpin: in a message counts the same as reacting with it."""
    return re.sub(r"\s*:(?:round_)?pushpin:\s*", " ", s).strip(), ":pushpin:" in s or ":round_pushpin:" in s


def esc(s):
    """Plain text -> safe for Slack. Stops pasted or AI text from pinging @channel."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def stamp(ts, fmt="%Y-%m-%d %H:%M UTC"):
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime(fmt)


def clip(s, n=2900, note="\n(cut for length; the full notes are in Jira)"):
    return s if len(s) <= n else s[: n - len(note)] + note


def duration(sec):
    m = int(sec // 60)
    d, h, m = m // 1440, m % 1440 // 60, m % 60
    return " ".join(p for p in (f"{d}d" if d else "", f"{h}h" if h else "", f"{m}m" if m else "") if p) or "under 1m"


def slug(s, n=40):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:n].strip("-") or "incident"
