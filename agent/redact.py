"""Secret redaction and log excerpting. Runs before anything is sent to the model."""

import re

REDACTED = "***REDACTED***"

# Unambiguous token formats: safe to apply to source code as well as logs.
TOKEN_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), REDACTED),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), REDACTED),
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}\b"), REDACTED),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), REDACTED),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), REDACTED),          # Google / Gemini API keys
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), REDACTED),
    (re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), REDACTED),
    (re.compile(r"(?i)(://[^/\s:@]+:)[^@\s/]+(@)"), r"\1" + REDACTED + r"\2"),
]

# Broader key=value patterns: logs and reports only (they would corrupt source code).
LOG_PATTERNS = [
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 " + REDACTED),
    (re.compile(r"(?i)\b(AccountKey|SharedAccessKey|Password|Pwd)\s*=\s*[^;\s\"']+"), r"\1=" + REDACTED),
    (re.compile(
        r"(?i)\b([A-Za-z0-9_.-]*(?:secret|token|passwd|password|api[_-]?key|access[_-]?key|private[_-]?key)"
        r"[A-Za-z0-9_.-]*)(\s*[:=]\s*)([\"']?)[^\s\"',;]{6,}"),
     r"\1\2\3" + REDACTED),
]


def redact(text: str) -> str:
    """Redaction for logs, tool output and reports."""
    for pattern, repl in TOKEN_PATTERNS + LOG_PATTERNS:
        text = pattern.sub(repl, text or "")
    return text


def redact_source(text: str) -> str:
    """Redaction for source files: only unambiguous token formats."""
    for pattern, repl in TOKEN_PATTERNS:
        text = pattern.sub(repl, text or "")
    return text


ERROR_RE = re.compile(
    r"(##\[error\]|\berror\b[:\s\[]|\bERR!|\bFAIL(?:ED|URE)?\b|Traceback \(most recent call last\)|"
    r"AssertionError|\bException\b|exit code [1-9]|\bKilled\b|ENOMEM|ETIMEDOUT|ECONNRESET|"
    r"No space left on device|Resource not accessible|\b\w+Error:|"
    r"\b[A-Z]{1,3}\d{3,4} (?:\[\*\] )?\S)",          # lint codes, e.g. ruff "F401 [*] `os` imported…"
    re.I,
)
NOT_ERROR_RE = re.compile(r"\b0 (errors?|failed|failures)\b|\berrors?: 0\b", re.I)


def log_excerpt(raw: str, cfg: dict) -> tuple[str, int | None]:
    """Keep the first error +/- N lines and the tail, number the lines, redact."""
    lc = cfg["logs"]
    lines = raw.splitlines()
    first = next((i for i, line in enumerate(lines)
                  if ERROR_RE.search(line) and not NOT_ERROR_RE.search(line)), None)
    keep: set[int] = set(range(max(0, len(lines) - lc["tail_lines"]), len(lines)))
    if first is not None:
        keep.update(range(max(0, first - lc["lines_before_first_error"]),
                          min(len(lines), first + lc["lines_after_first_error"] + 1)))
    out, prev = [], None
    for i in sorted(keep):
        if prev is not None and i != prev + 1:
            out.append("        … [lines omitted] …")
        out.append(f"{i + 1:>7}: {lines[i]}")
        prev = i
    text = redact("\n".join(out))
    if len(text) > lc["max_chars"]:
        text = text[: lc["max_chars"]] + "\n        … [excerpt truncated] …"
    return text, (first + 1 if first is not None else None)
