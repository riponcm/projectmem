"""Secret redaction for event text fields.

projectmem stores event data — `summary`, `notes`, `command`, etc. — verbatim
on disk in `.projectmem/events.jsonl`. That's a privacy promise: 100% local,
the user can `git diff` everything. The flip side is that careless input
("the bug only repros when I set `OPENAI_API_KEY=sk-...`") would otherwise
land an API key on disk, in plain text, often in a file that's committed to
git.

This module scrubs high-confidence secret patterns out of event text *before*
it touches disk, replacing each match with `[REDACTED:<kind>]`. It is
intentionally **conservative**: patterns have low false-positive rates so we
don't mangle ordinary debugging notes (e.g. "tried `contain: layout`"
must never trigger redaction).

Escape hatch: set ``PROJECTMEM_NO_REDACT=1`` to skip scrubbing entirely (for
debugging the redactor itself, or for trusted offline contexts).
"""
from __future__ import annotations

import os
import re
import sys
from typing import Iterable

# A run of the characters most tokens are made of.
_B64URL = r"[A-Za-z0-9_-]"

# Each pattern is intentionally narrow — anchored to a recognisable prefix
# or structural shape with a minimum length. False positives are worse than
# false negatives in projectmem's domain, so we err toward specificity.
# A group named `keep` is context that stays in the text; the rest of the
# match is replaced. Every pattern must stay linear on hostile input: bound
# each repeat that can fail, including the ones inside lookaheads.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # OpenAI / Anthropic / OpenRouter — keys begin `sk-` and are ≥40 random chars.
    # Only lowercase words with hyphens, like `sk-learn-compatible-...`, are a name.
    ("openai_key",     re.compile(r"\bsk-(?=[a-z_-]{0,200}(?:[A-Z0-9]|[a-z]{20}))[A-Za-z0-9_-]{40,}\b")),

    # GitHub fine-grained PAT (`github_pat_<22 chars>_<59 chars>`).
    ("github_pat",     re.compile(r"\bgithub_pat_[A-Za-z0-9_]{82}\b")),

    # Classic GitHub tokens: ghp_, gho_, ghu_, ghs_, ghr_ followed by 36 chars.
    ("github_token",   re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b")),

    # AWS access key ID — `AKIA` + 16 uppercase alphanumerics.
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),

    # Google API key — `AIza` + 35 chars.
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),

    # Slack tokens (xoxa, xoxb, xoxp, xoxr, xoxs) — long.
    ("slack_token",    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),

    # Stripe live/test secret + publishable + restricted keys.
    ("stripe_key",     re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{24,}\b")),

    # GitLab personal access token; newer ones end in `.xx.xxxxxxxxx`. Mixed
    # case keeps a slug such as `glpat-rotation-runbook-2026` readable.
    ("gitlab_token",   re.compile(
        r"\bglpat-(?=[a-z0-9_-]{0,40}[A-Z])(?=[A-Z0-9_-]{0,40}[a-z])"
        r"[A-Za-z0-9_-]{20,}(?:\.[0-9a-z]{2}\.[0-9a-z]{9}\b)?"
    )),

    # npm, Groq: prefix + fixed length. A digit rules out long identifiers.
    ("npm_token",      re.compile(r"\bnpm_(?=[A-Za-z]{0,35}[0-9])[A-Za-z0-9]{36}\b")),
    ("groq_key",       re.compile(r"\bgsk_(?=[A-Za-z]{0,51}[0-9])[A-Za-z0-9]{52}\b")),

    # PyPI and TestPyPI upload tokens (a serialised macaroon).
    ("pypi_token",     re.compile(r"\bpypi-AgE[A-Za-z0-9_-]{50,}")),

    # Hugging Face: 34 random characters. Nine capitals tell it apart from
    # a function name such as `hf_AutoModelFor...`.
    ("huggingface_token", re.compile(
        r"\bhf_(?=[A-Za-z0-9]{34}\b)(?=(?:[a-z0-9]*[A-Z]){9})[A-Za-z0-9]{34}"
    )),

    # AWS temporary access key ID. A digit rules out `ASIAPACIFICSOUTHEAST`.
    ("aws_access_key", re.compile(r"\bASIA(?=[A-Z]{0,15}[0-9])[0-9A-Z]{16}\b")),

    # AWS secret access key, only when labelled as one.
    ("aws_secret_key", re.compile(
        r"(?P<keep>(?i:secret_?access_?key)[\"']?[ \t]{0,8}[:=][ \t]{0,8}[\"']?)"
        r"(?=[a-z0-9/+]{0,39}[A-Z])(?=[A-Z0-9/+]{0,39}[a-z])(?=[A-Za-z/+]{0,39}[0-9])"
        r"[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+])"
    )),

    # Password in a `scheme://user:password@host` URL; the rest is kept. Not
    # for local hosts. It needs 6+ characters and a digit, so `password`,
    # `changeme` and the like stay, as do `$VAR`, `{var}`, `<...>` and `***`, and
    # the tag in `docker://alpine:3.18.4@sha256:...`.
    ("url_password",   re.compile(
        r"(?P<keep>://[^\s/:@'\"?#]{0,64}:)(?![$<{\[*])"
        r"(?=[^\s/@'\"?#]{0,255}[0-9])[^\s/'\"?#]{6,256}"
        r"(?=@(?!sha\d{3}:)(?!(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]|host\.docker\.internal)(?![\w.-]))"
        r"[\w\[])"
    )),

    # Telegram bot token: bot id, colon, `AA` + 33 characters.
    ("telegram_token", re.compile(
        r"(?<![0-9])[0-9]{8,10}:AA[A-Za-z0-9_-]{33}(?![A-Za-z0-9_-])"
    )),

    ("sendgrid_key",   re.compile(
        r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
    )),
    ("azure_storage_key", re.compile(
        r"(?P<keep>AccountKey=)[A-Za-z0-9+/]{86}=="
    )),
    ("slack_webhook",  re.compile(
        r"(?P<keep>hooks\.slack\.com/services/)T[A-Z0-9]{6,20}/B[A-Z0-9]{6,20}/"
        r"(?!X{24})[A-Za-z0-9]{24}(?![A-Za-z0-9])"
    )),
    ("slack_app_token", re.compile(
        r"\bxapp-[0-9]-[A-Z0-9]{6,20}-[0-9]{6,20}-[A-Za-z0-9]{32,}"
    )),
    ("stripe_webhook_secret", re.compile(
        r"\bwhsec_(?=[A-Za-z]{0,64}[0-9])[A-Za-z0-9]{32,}"
    )),
    ("google_oauth_secret", re.compile(
        r"\bGOCSPX-[A-Za-z0-9_-]{28}(?![A-Za-z0-9_-])"
    )),
    ("digitalocean_token", re.compile(r"\bdo[opr]_v1_[a-f0-9]{64}\b")),
    ("shopify_token",  re.compile(r"\bshp(?:at|ss|ca|pa)_[a-fA-F0-9]{32}\b")),

    # JWT — three base64url segments, header always begins `eyJ`. The match
    # starts at the head of a run and keeps what precedes the first `eyJ`;
    # trying every `eyJ` inside a long run would take quadratic time.
    ("jwt",            re.compile(
        rf"(?<!{_B64URL})(?P<keep>(?:(?!\beyJ){_B64URL})*)"
        rf"\beyJ{_B64URL}{{8,}}\.eyJ{_B64URL}{{8,}}\.{_B64URL}{{10,}}\b"
    )),

    # Bearer tokens after the literal "Bearer" / "bearer" keyword.
    ("bearer_token",   re.compile(r"(?<![A-Za-z])[Bb]earer\s+[A-Za-z0-9._~+/=\-]{20,}")),

    # PEM / PGP private-key blocks, from BEGIN to END. If the block is cut off,
    # the armor headers and base64 lines that follow BEGIN. Lines may carry a
    # diff or quote prefix.
    ("private_key",    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
        r"(?:(?:(?!-----(?:BEGIN|END) )[\s\S])*"
        r"-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
        r"|(?:(?:\s|\\[rn])+(?:[-+>|#][ \t]*)?"
        r"(?:(?:Proc-Type|DEK-Info|Version|Comment): [^\r\n\\]*"
        r"|[A-Za-z0-9+/=]{20,}))*)"
    )),
]


# A pattern listed here runs only when the text contains this substring.
# The JWT one looks at every character, so most events should skip it.
_REQUIRES = {"jwt": "eyJ"}


# Fields on an Event that may legitimately contain user-supplied text and so
# warrant scrubbing. Structural fields (id, type, outcome, timestamp, etc.)
# are excluded — they're machine-generated and never carry secrets.
REDACTABLE_FIELDS: tuple[str, ...] = (
    "summary",
    "notes",
    "command",
    "git_message",
    "location",
)


def redact(text: str) -> tuple[str, list[str]]:
    """Scrub known secret patterns from ``text``.

    Returns the redacted text plus the list of pattern names that fired
    (one entry per match — duplicates indicate multiple secrets of the
    same type). Callers can use the list length as a count and/or to
    decide whether to emit a notice.

    Conservative by design: an absent pattern is preferred over a
    pattern that occasionally clobbers legitimate prose. New patterns
    should be added only with a clear, low-FP signature.
    """
    if not text:
        return text, []
    matched: list[str] = []

    def _make_repl(name: str):
        def _repl(match: re.Match[str]) -> str:
            matched.append(name)
            keep = match.groupdict().get("keep") or ""
            return f"{keep}[REDACTED:{name}]"
        return _repl

    out = text
    for name, pat in _PATTERNS:
        if _REQUIRES.get(name, "") in out:
            out = pat.sub(_make_repl(name), out)
    return out, matched


def is_redaction_enabled() -> bool:
    """Default-on; ``PROJECTMEM_NO_REDACT=1`` disables."""
    return os.environ.get("PROJECTMEM_NO_REDACT", "").strip() not in {"1", "true", "yes"}


def print_notice(fired: list[str]) -> None:
    """Tell the user, on stderr, what was scrubbed."""
    if fired:
        kinds = ", ".join(sorted(set(fired)))
        print(
            f"projectmem: redacted {len(fired)} secret(s) before write ({kinds})",
            file=sys.stderr,
        )


def redact_text(text: str) -> str:
    """Scrub one string that is about to be stored, with the usual notice.

    For text that is not an Event field. Like ``append_event``, it never
    loses the text: on any failure the input comes back unchanged.
    """
    if not is_redaction_enabled():
        return text
    try:
        out, fired = redact(text)
        print_notice(fired)
        return out
    except Exception:
        return text


def redact_event_fields(obj: object, fields: Iterable[str] = REDACTABLE_FIELDS) -> list[str]:
    """Scrub each redactable string field on ``obj`` in place.

    Returns the flat list of pattern names that fired across all fields.
    Used by ``storage.append_event`` to scrub an Event before it hits
    disk.
    """
    if not is_redaction_enabled():
        return []
    fired: list[str] = []
    for field in fields:
        val = getattr(obj, field, None)
        if isinstance(val, str) and val:
            new_val, matched = redact(val)
            if matched:
                setattr(obj, field, new_val)
                fired.extend(matched)

    files = getattr(obj, "files", None)
    if isinstance(files, list):
        for index, path in enumerate(files):
            if isinstance(path, str):
                new_path, matched = redact(path)
                if matched:
                    files[index] = new_path
                    fired.extend(matched)
    return fired
