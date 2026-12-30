"""Unit tests for the secret redaction scrubber.

Two priorities:
  1. Real high-confidence secret patterns get redacted.
  2. Ordinary projectmem prose ("tried `contain: layout`", file paths,
     plain English about auth) is left untouched.

False positives are the failure mode that matters most here — they would
mangle real user events. The test cases below pin the conservative
behavior we promise.

A note on fixture construction
──────────────────────────────
The secret-looking strings below are assembled programmatically (prefix +
filler chars) rather than written as string literals. This is deliberate:
GitHub's push protection scans source files for real-looking secrets
and would otherwise block this file from being pushed. The assembled
fixtures still match our redaction regex (they share the right prefix
and length) but are not high-entropy enough to look like genuine
credentials to any scanner.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from projectmem.redaction import (
    REDACTABLE_FIELDS,
    redact,
    is_redaction_enabled,
)


# ── fixture helpers (low-entropy, scanner-safe constructions) ───────────
#
# Each helper returns a string that matches the corresponding regex in
# redaction.py BUT is built from repeated low-entropy chars, so neither
# GitHub's push-protection scanner nor any real secret-leak detector
# would flag it as a credential.

_PRE_OPENAI = "s" + "k" + "-"
_PRE_GHPAT = "github" + "_" + "pat_"
_PRE_GHCLASSIC = "g" + "hp" + "_"
_PRE_AWS = "AKIA"
_PRE_GOOGLE = "AIza"
_PRE_SLACK = "x" + "oxb-"
_PRE_STRIPE_LIVE = "sk_live_"
_PRE_STRIPE_TEST = "pk_test_"
_PRE_JWT = "ey" + "J"


def _openai_key() -> str:           # sk- + 48 filler  → matches `sk-[A-Za-z0-9_-]{40,}`
    return _PRE_OPENAI + ("a" * 48)


def _github_classic_token() -> str:  # ghp_ + 36 filler → matches `gh[pousr]_[A-Za-z0-9]{36}`
    return _PRE_GHCLASSIC + ("a" * 36)


def _github_fine_grained_pat() -> str:  # github_pat_ + 22 + _ + 59 = 82 word chars
    return _PRE_GHPAT + ("a" * 22) + "_" + ("b" * 59)


def _aws_access_key() -> str:        # AKIA + 16 uppercase letters
    return _PRE_AWS + ("A" * 16)


def _google_api_key() -> str:        # AIza + 35 filler chars
    return _PRE_GOOGLE + ("a" * 35)


def _slack_token() -> str:           # xoxb-... long
    return _PRE_SLACK + ("1" * 12) + "-" + ("a" * 24)


def _stripe_live_key() -> str:       # sk_live_ + 24 chars
    return _PRE_STRIPE_LIVE + ("a" * 24)


def _stripe_test_pk() -> str:        # pk_test_ + 24 chars
    return _PRE_STRIPE_TEST + ("a" * 24)


def _jwt() -> str:
    # Three base64url-ish segments separated by dots. Segments start with
    # `eyJ` and are long enough to match our regex.
    seg = _PRE_JWT + ("a" * 30)
    return seg + "." + _PRE_JWT + ("b" * 30) + "." + ("c" * 30)


def _bearer_token() -> str:
    return "Bearer " + ("a" * 30)


def _private_key_header() -> str:
    return "-----BEGIN RSA PRIVATE KEY-----"


# ── true positives ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "input_text_fn, kind",
    [
        (lambda: "hit the API with " + _openai_key() + " key", "openai_key"),
        (lambda: "token=" + _github_classic_token(), "github_token"),
        (lambda: _github_fine_grained_pat(), "github_pat"),
        (lambda: "export AWS_ACCESS_KEY_ID=" + _aws_access_key(), "aws_access_key"),
        (lambda: "config: " + _google_api_key(), "google_api_key"),
        (lambda: "send to " + _slack_token(), "slack_token"),
        (lambda: "stripe key " + _stripe_live_key(), "stripe_key"),
        (lambda: "publishable " + _stripe_test_pk(), "stripe_key"),
        (lambda: "Authorization: " + _jwt(), "jwt"),
        (lambda: "curl -H 'Authorization: " + _bearer_token() + "'", "bearer_token"),
        (lambda: "config: " + _private_key_header(), "private_key"),
    ],
)
def test_redacts_known_secret_shapes(input_text_fn, kind: str) -> None:
    input_text = input_text_fn()
    out, fired = redact(input_text)
    assert fired, f"expected redaction for {kind!r} input but nothing fired"
    assert kind in fired
    assert f"[REDACTED:{kind}]" in out
    # The constructed secret payload itself must be gone from the output.
    if kind == "openai_key":
        assert _PRE_OPENAI + "a" * 10 not in out
    if kind == "github_token":
        assert _PRE_GHCLASSIC + "a" * 10 not in out
    if kind == "aws_access_key":
        assert _PRE_AWS + "A" * 10 not in out


# ── private keys: the whole block, not just the header ──────────────────


def _private_key_body() -> str:
    # Made-up base64 lines, with "+", "/" and "=" like a real key body.
    return "\n".join(["MII" + "a1B+" * 15, "c2/D" * 16, "e3F=="])


def _private_key_block(kind: str = "", suffix: str = "") -> str:
    label = kind + "PRIVATE " + "KEY" + suffix
    return (
        "-----BEGIN " + label + "-----\n"
        + _private_key_body()
        + "\n-----END " + label + "-----"
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\\n"])
@pytest.mark.parametrize("kind", ["", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "])
def test_redacts_whole_private_key(kind: str, newline: str) -> None:
    key = _private_key_block(kind).replace("\n", newline)
    out, fired = redact("deploy fails with " + key + " in the env")
    assert out == "deploy fails with [REDACTED:private_key] in the env"
    assert fired == ["private_key"]


def test_redacts_whole_pgp_private_key() -> None:
    out, _ = redact(_private_key_block("PGP ", " BLOCK"))
    assert out == "[REDACTED:private_key]"


def test_redacts_private_key_with_pem_headers() -> None:
    key = _private_key_block("RSA ").replace(
        "-----\n", "-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0A1B\n\n", 1
    )
    out, _ = redact(key)
    assert out == "[REDACTED:private_key]"


def test_redacts_private_key_that_is_cut_off() -> None:
    block = _private_key_block()
    out, _ = redact(block[: block.index("\ne3F==")])
    assert out == "[REDACTED:private_key]"


@pytest.mark.parametrize("prefix", ["-", "+", "> ", "# "])
def test_redacts_private_key_in_a_diff_or_quote(prefix: str) -> None:
    lines = _private_key_block("RSA ").split("\n")
    whole, _ = redact("\n".join(prefix + line for line in lines) + "\nok")
    assert whole == prefix + "[REDACTED:private_key]\nok"
    cut, _ = redact("\n".join(prefix + line for line in lines[:-2]))
    assert cut == prefix + "[REDACTED:private_key]"


@pytest.mark.parametrize(
    "headers",
    ["Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0A1B\n", "Version: GnuPG v2\n"],
)
def test_redacts_cut_off_private_key_with_armor_headers(headers: str) -> None:
    block = _private_key_block().replace("-----\n", "-----\n" + headers + "\n", 1)
    out, _ = redact(block[: block.index("\ne3F==")])
    assert out == "[REDACTED:private_key]"


def test_keeps_text_between_two_private_keys() -> None:
    key = _private_key_block()
    out, fired = redact("old: " + key + " new: " + key)
    assert out == "old: [REDACTED:private_key] new: [REDACTED:private_key]"
    assert fired == ["private_key", "private_key"]


def test_keeps_text_after_a_private_key_header() -> None:
    out, _ = redact("parser rejects " + _private_key_header() + " without a newline")
    assert out == "parser rejects [REDACTED:private_key] without a newline"


# ── false-positive guards ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "safe_text",
    [
        # The motivating example from the recording-notes Bug 1 — must never
        # be touched by redaction.
        "tried `contain: layout` in styles.css and it did not fix the layout shift",
        "summary: bug in src/auth.py — login form submits twice",
        "Decision: use bcrypt rounds=12 for password hashing.",
        # Looks superficially like an env var but is plain English.
        "OPENAI_API_KEY is required in the environment for this script to run.",
        # File paths
        ".projectmem/events.jsonl",
        # Short tokens that look prefix-y but are too short to be real keys
        "sk- short prefix only",
        "ghp_short",
        # Plain language about passwords
        "Forgot password reset flow needs a token email.",
        # Bearer without the long token
        "use bearer auth",
        # An npm package version that contains 'eyJ'
        "version eyJsomeshortstring",
    ],
)
def test_does_not_touch_ordinary_prose(safe_text: str) -> None:
    out, fired = redact(safe_text)
    assert fired == [], f"unexpected redaction in {safe_text!r}: {fired}"
    assert out == safe_text


# ── opt-out ─────────────────────────────────────────────────────────────


def test_is_redaction_enabled_default_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROJECTMEM_NO_REDACT", raising=False)
    assert is_redaction_enabled() is True


@pytest.mark.parametrize("value", ["1", "true", "yes"])
def test_env_var_disables(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PROJECTMEM_NO_REDACT", value)
    assert is_redaction_enabled() is False


def test_redact_event_fields_honours_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import dataclass

    from projectmem.redaction import redact_event_fields

    @dataclass
    class Fake:
        summary: str = ""
        notes: str | None = None

    monkeypatch.setenv("PROJECTMEM_NO_REDACT", "1")
    leaked = "leaked " + _openai_key() + " key"
    fake = Fake(summary=leaked)
    fired = redact_event_fields(fake)
    assert fired == []
    assert _PRE_OPENAI + "a" * 10 in fake.summary  # untouched when disabled


def test_redact_event_fields_default_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import dataclass

    from projectmem.redaction import redact_event_fields

    @dataclass
    class Fake:
        summary: str = ""
        notes: str | None = None
        command: str | None = None
        git_message: str | None = None
        location: str | None = None

    monkeypatch.delenv("PROJECTMEM_NO_REDACT", raising=False)
    fake = Fake(
        summary="see " + _openai_key(),
        notes="harmless note about auth",
    )
    fired = redact_event_fields(fake)
    assert len(fired) == 1
    assert "openai_key" in fired
    assert "[REDACTED:openai_key]" in fake.summary
    assert fake.notes == "harmless note about auth"  # untouched


def test_redactable_fields_constant_is_stable() -> None:
    # Pin the field set so a future refactor doesn't silently shrink the
    # surface that gets scrubbed.
    assert REDACTABLE_FIELDS == (
        "summary",
        "notes",
        "command",
        "git_message",
        "location",
    )


# ── provider tokens added in 0.3.9 ──────────────────────────────────────
#
# All fake, and assembled at run time so that no scanner sees a literal.

_MIXED = "aB3dE5fG7h" * 12          # upper, lower and digits
_HEX = "0123456789abcdef" * 4


def _m(n: int) -> str:
    return _MIXED[:n]


_TOKENS = {
    "gitlab": ("gitlab_token", "glp" + "at-" + _m(20)),
    "gitlab-routable": ("gitlab_token", "glp" + "at-" + _m(27) + ".01." + "0a1b2c3d4"),
    "npm": ("npm_token", "np" + "m_" + _m(36)),
    "pypi": ("pypi_token", "py" + "pi-AgEIcHlwaS5vcmc" + _m(100)),
    "huggingface": ("huggingface_token", "h" + "f_" + "aBcD" * 8 + "eF"),
    "aws-temporary": ("aws_access_key", "AS" + "IA" + "Q3EXAMPLE7ABCDEF"),
    "telegram": ("telegram_token", "123456789" + ":AA" + _m(33)),
    "telegram-url": ("telegram_token", "bot" + "7123456789" + ":AA" + _m(33) + "/getMe"),
    "sendgrid": ("sendgrid_key", "S" + "G." + _m(22) + "." + _m(43)),
    "slack-app": ("slack_app_token", "xa" + "pp-1-A0123456789-1234567890123-" + _HEX),
    "stripe-webhook": ("stripe_webhook_secret", "wh" + "sec_" + _m(32)),
    "google-oauth": ("google_oauth_secret", "GOC" + "SPX-" + _m(28)),
    "digitalocean": ("digitalocean_token", "do" + "p_v1_" + _HEX),
    "shopify": ("shopify_token", "shp" + "at_" + _HEX[:32]),
    "groq": ("groq_key", "gs" + "k_" + _m(52)),
    "jwt-after-hyphen": ("jwt", "ey" + "J" + _m(20) + ".ey" + "J" + _m(20) + "." + _m(30)),
}


@pytest.mark.parametrize("kind, token", _TOKENS.values(), ids=_TOKENS.keys())
def test_redacts_provider_token(kind: str, token: str) -> None:
    out, fired = redact("it failed with " + token + " in CI")
    assert fired == [kind]
    assert token[-20:] not in out
    assert out.startswith("it failed with ") and out.endswith(" in CI")


def test_jwt_keeps_what_precedes_it() -> None:
    out, _ = redact("cookie-" + _TOKENS["jwt-after-hyphen"][1])
    assert out == "cookie-[REDACTED:jwt]"


@pytest.mark.parametrize(
    "kind, keep, secret, after",
    [
        ("aws_secret_key", "aws_secret_access_key = ", "wJal/rX+" * 5, ""),
        ("aws_secret_key", "AWS_SECRET_ACCESS_KEY=", "wJ4l/rX+" * 5, " aws s3 ls"),
        ("aws_secret_key", '{"SecretAccessKey": "', "wJ4l/rX+" * 5, '"}'),
        ("azure_storage_key", "AccountName=acme;AccountKey=", _m(86) + "==", ";x"),
        ("slack_webhook", "https://hooks." + "slack.com/services/",
         "T0AB12CD/B0EF34GH/" + _m(24), " 404s"),
        ("url_password", "postgres://admin:", "S3cr3t" + "Pw9x", "@db.internal:5432/app"),
        ("url_password", "postgresql+asyncpg://admin:", "p4ss!w$rd", "@10.0.0.5/app"),
        ("url_password", "mongodb+srv://app:", "Xy7@zz91", "@cluster0.mongodb.net/"),
        ("url_password", "redis://:", "9f8e7d6c5b", "@cache.internal:6379/0"),
    ],
)
def test_redacts_only_the_secret_part(kind: str, keep: str, secret: str, after: str) -> None:
    if kind == "aws_secret_key" and not any(c.isdigit() for c in secret):
        secret = secret[:-1] + "7"
    out, fired = redact(keep + secret + after)
    assert fired == [kind]
    assert out == keep + f"[REDACTED:{kind}]" + after


@pytest.mark.parametrize(
    "host", ["localhost", "127.0.0.1", "[::1]", "host.docker.internal"]
)
def test_keeps_passwords_of_local_databases(host: str) -> None:
    text = "postgres://app:" + "pa55word9" + "@" + host + ":5432/db"
    assert redact(text) == (text, [])


# ── corpus: ordinary developer text must come out unchanged ─────────────

_CORPUS = [
    "commit 3f2a9c1d8e7b6a5f4c3d2e1f0a9b8c7d6e5f4a3b broke the build",
    "bisected to d45b8c6, revert of 74833ed fixes it",
    "request id 550e8400-e29b-41d4-a716-446655440000 timed out",
    "npm ERR! @babel/plugin-transform-runtime peer dependency conflict",
    "the npm_config_cache env var was wrong",
    "run npm_package_version in the prepublish script",
    "added npm_lifecycle_event check to postinstall",
    "upgraded sk-learn from 1.3 to 1.5",
    "Pin base: docker://alpine:3.18.4@sha256:" + "c5b1" * 16,
    "postgres://dev:devpass123@0.0.0.0:5432/app",
    "see sk-learn-compatible-estimator-wrapper-for-xgboost-models.md",
    "sklearn and sk-learn are not the same package on PyPI",
    "task-queue risk-register disk-usage-report-generator-for-nightly-builds",
    "hf_hub_download fails behind the proxy; HF_TOKEN unset",
    "use hf_" + "AutoModelForSequenceClassification_from_pretrained wrapper",
    "renamed hf_" + "AutoModelForSequenceClassification to load_model",
    "hf_transfer_enable_download_acceleration_for_large_files is off",
    "glpat tokens expire after a year, rotate them",
    "glpat- is the GitLab prefix; our docs mention glpat-XXXXXXXXXXXXXXXXXXXX",
    "see docs/glpat-rotation-runbook-for-the-platform-team.md",
    "pypi-server rejects uploads over 100MB",
    "pypi-AgE is the start of every upload token",
    "ASIA region bucket ASIAPACIFIC01 failed",
    "enum value ASIAPACIFICSOUTHEAST is missing",
    "set aws_secret_access_key in ~/.aws/credentials",
    "aws_secret_access_key = ${AWS_SECRET_ACCESS_KEY}",
    "secret_access_key: <your-secret-access-key>",
    "secret_access_key: 3f2a9c1d8e7b6a5f4c3d2e1f0a9b8c7d6e5f4a3b",
    "SecretAccessKey=process.env.AWS_SECRET_ACCESS_KEY",
    "SG.sendMail failed with 401",
    "SG.Models.UserAccountRepository.FindByEmailAddressAsync throws",
    "timestamp 1700000000:AAPL price feed",
    "port mapping 80808080:AAAA is nonsense",
    "AccountKey= is missing from the connection string",
    "DefaultEndpointsProtocol=https;AccountName=x;AccountKey=<key>;",
    "the whsec_ secret differs between test and live",
    "STRIPE_WEBHOOK_SECRET=whsec_XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX",
    "gsk_init and dop_v1_ prefixes, shpat_ too",
    "gsk_window_get_default_size_for_the_current_monitor_layout_v2",
    "xapp-1 is the old package name",
    "GOCSPX- prefixed values are Google client secrets",
    "https://hooks.slack.com/services/T00000000/B00000000/" + "X" * 24,
    "DATABASE_URL=postgres://user:password@localhost:5432/db works in docker",
    "use postgres://USER:PASSWORD@HOST/db as the template",
    "postgres://postgres:${DB_PASSWORD_V2}@db/app was not interpolated",
    "postgres://app:$DB_PASS_2@db/app",
    "postgres://app:{password_1}@{host}/{name}",
    "postgres://app:<password1>@db.example.com/app",
    "postgres://app:********@db.internal:5432/app",
    "amqp://guest:guest@mq:5672 and redis://:changeme@cache:6379",
    "mysql://root:secret@db/test or mysql://root:example@db/test",
    "redis://@localhost:6379 has no auth",
    "clone https://git@github.com/o/r.git",
    "ssh://git@host.example.com:22/repo timed out",
    "git@github.com:org/repo123456.git",
    "see http://localhost:3000/@vite/client 404",
    "http://example.com:8080/users/bob1234@example.com returns 500",
    "http://api.internal:65535?notify=ops2024@example.com",
    '{"url":"http://db:123456","email":"dev@example.com"}',
    "mail bob@example.com about https://example.com:8443/path",
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ" + "Ab1+/" * 40 + "==",
    "integrity sha512-" + "z4PhNX7vuL3xVChQ1m2AB9Yg5AULVxXcg/SpIdNs6c5H0NE8XYXysP+DGNKHfuwvY7kxvUdBeoGlODJ6+SfaPg" + "==",
    "FROM python@sha256:" + _HEX,
    "image ghcr.io/org/app:1.2.3@sha256:" + _HEX,
    "eyJhbGciOiJIUzI1NiJ9 is just a header, not a whole token",
    "修复了登录页面的问题：数据库连接 postgres://用户:密码@主机/库 只是示例",
    "缓存键 hf_ 和 npm_ 前缀冲突，见 文档@第3节",
    "src/components/auth/LoginForm.tsx",
    "node_modules/@types/node/index.d.ts",
    "tests/fixtures/npm_package_lock_v3_with_workspaces.json",
    "migrations/2026_12_30_123456_add_secret_access_key_column.py",
]


def test_corpus_is_large_enough() -> None:
    assert len(_CORPUS) >= 60


@pytest.mark.parametrize("text", _CORPUS)
def test_corpus_is_unchanged(text: str) -> None:
    assert redact(text) == (text, [])


# ── speed: this runs on every event ─────────────────────────────────────


@pytest.mark.parametrize(
    "unit",
    [
        "sk-", "glpat-", "glpat-aA", "npm_", "pypi-AgE", "hf_", "ASIA",
        "secretaccesskey=", "secretaccesskey: ", "://", "://a:1", "://a:1@",
        "@", "/", ":", "a", "A", "1", "+/", "SG.", "12345678:AA", "whsec_",
        "gsk_", "xapp-1-", "hooks.slack.com/services/", "AccountKey=",
        "eyJ", "eyJ-", "eyJaaaaaaaa.", "a-", "xoxb-", "Bearer ",
        "-----BEGIN ",
        "commit 3f2a9c1 fixed the flaky test on http://ci:8080/job/12 today. ",
    ],
)
def test_redact_is_fast_on_hostile_and_long_text(unit: str) -> None:
    text = (unit * (200_000 // len(unit) + 1))[:200_000]
    started = time.perf_counter()
    redact(text)
    # About 0.1 s when linear; quadratic backtracking takes many seconds.
    assert time.perf_counter() - started < 3


# ── the other ways text reaches disk ────────────────────────────────────


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECTMEM_HOME", str(tmp_path / "pjm-home"))
    monkeypatch.delenv("PROJECTMEM_NO_REDACT", raising=False)
    return tmp_path


def test_files_entries_are_redacted_and_paths_left_alone() -> None:
    from projectmem.models import Event
    from projectmem.redaction import redact_event_fields

    token = _TOKENS["npm"][1]
    paths = ["src/a b.py", "tmp/" + token + ".log", "docs/说明.md"]
    event = Event(type="note", summary="x", files=list(paths))
    original = list(event.files)
    assert redact_event_fields(event) == ["npm_token"]
    assert event.files == [paths[0], "tmp/[REDACTED:npm_token].log", paths[2]]
    assert event.files[0] is original[0] and event.files[2] is original[2]


def test_commit_subject_is_redacted_before_it_is_cut(home, capsys) -> None:
    from projectmem.commands.auto_capture import run

    repo = home / "repo"
    (repo / ".projectmem").mkdir(parents=True)

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=a@b.test", *args],
            cwd=repo, check=True, capture_output=True,
        )

    token = "gh" + "p_" + "a" * 36
    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "fix: " + "x" * 90 + " " + token)
    run("commit", root=repo)

    stored = (repo / ".projectmem" / "events.jsonl").read_text(encoding="utf-8")
    assert token[:12] not in stored
    assert "[REDACTED:github_token]" in stored
    assert "redacted 1 secret(s)" in capsys.readouterr().err


def test_global_memory_redacts_what_it_stores(home, capsys) -> None:
    from projectmem import global_memory as gm

    token = _TOKENS["groq"][1]
    gm.add_pattern("key " + token)
    gm.add_gotcha("fastapi", "key " + token)
    data = {
        "patterns": [{"id": "pat_x", "pattern": "key " + token}],
        "gotchas": [{"id": "got_x", "library": "vite", "gotcha": "key " + token}],
        "preferences": "key " + token,
    }
    before = json.dumps(data)
    for merge in (True, False):
        gm.import_all(data, merge=merge)
        for path in (gm.patterns_path(), gm.gotchas_path(), gm.preferences_path()):
            stored = path.read_text(encoding="utf-8")
            assert token not in stored and "[REDACTED:groq_key]" in stored
    assert json.dumps(data) == before  # the caller's data is not changed
    assert "redacted 1 secret(s) before write (groq_key)" in capsys.readouterr().err


def test_global_memory_honours_opt_out(home, monkeypatch) -> None:
    from projectmem import global_memory as gm

    monkeypatch.setenv("PROJECTMEM_NO_REDACT", "1")
    token = _TOKENS["groq"][1]
    assert token in gm.add_pattern("key " + token)["pattern"]
