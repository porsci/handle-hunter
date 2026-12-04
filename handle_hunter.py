#!/usr/bin/env python3
"""Handle Hunter - a taste-driven Telegram username hunter.

Generates memorable 5- and 6-character ASCII handles locally, ranks them,
checks them one at a time with a single authorised Telethon user session,
and claims the first verified free name.

Nothing is checked by --preview.  No Telegram login is needed for preview.

Environment:
    TG_API_ID     numeric Telegram API id (https://my.telegram.org)
    TG_API_HASH   Telegram API hash

Progress and the session live under %LOCALAPPDATA%\\HandleHunter by default.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import logging
import logging.handlers
import os
import random
import re
import sqlite3
import string
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

APP_NAME = "HandleHunter"
APP_VERSION = "1.0.0"
DEFAULT_SEED = "handle-hunter-v1"
DEFAULT_COOLDOWN_HOURS = 6.0
MIN_CLAIM_LENGTH = 5
MAX_CLAIM_LENGTH = 6
LOG = logging.getLogger("handle_hunter")

# --------------------------------------------------------------------------
# Taste model
# --------------------------------------------------------------------------

ONSETS = list("bcdfghjklmnprstvwz")
VOWELS = list("aeiou")
CODAS = list("lmnrstk")
SOFT_OUTER = list("aeioulnrsvtz")
MIDDLE = list("bcdfgklmnprstvz") + list("23456789")
DIGITS = list("23456789")

# A few hand-picked shapes that make the preview immediately legible.
CURATED = [
    "rever",
    "mimimi",
    "v7v7v",
    "level",
    "rotor",
    "civic",
    "kayak",
    "murmur",
    "bonbon",
    "a1b2c3",
    "lumo42",
    "vanti",
    "bapor",
]
CURATED_SET = frozenset(CURATED)


@dataclass(frozen=True)
class Candidate:
    name: str
    score: int
    tier: int
    family: str
    reasons: tuple[str, ...]
    tags: frozenset[str]


def is_palindrome(value: str) -> bool:
    return value == value[::-1]


def periodic_unit(value: str) -> int:
    """Return the smallest repeated unit length (2 or 3), otherwise 0."""
    n = len(value)
    for unit in (2, 3):
        if n >= unit * 2:
            if all(value[i] == value[i % unit] for i in range(n)):
                return unit
    return 0


def is_alternating(value: str) -> bool:
    if sum(c.isdigit() for c in value) < 2:
        return False
    return all(c.isdigit() == (i % 2 == 1) for i, c in enumerate(value))


def is_pronounceable(value: str) -> bool:
    letters = "".join(c for c in value if c.isalpha())
    if len(letters) < 4:
        return False
    if not letters.isascii() or letters != letters.lower():
        return False
    if any(c not in string.ascii_lowercase for c in letters):
        return False
    if re.search(r"[^aeiou]{3,}", letters):
        return False
    if re.search(r"(.)\1\1", letters):
        return False
    vowels = sum(c in VOWELS for c in letters)
    ratio = vowels / len(letters)
    return 0.30 <= ratio <= 0.65


def digit_run_is_ordered(digits: str) -> bool:
    values = [int(c) for c in digits]
    if len(values) < 2:
        return False
    step = values[1] - values[0]
    if step not in (-1, 1):
        return False
    return all(b - a == step for a, b in zip(values, values[1:]))


def analyse(name: str) -> Candidate:
    n = len(name)
    score = 0
    reasons: list[str] = []
    tags: set[str] = set()

    palindrome = is_palindrome(name)
    alternating = is_alternating(name)
    unit_len = periodic_unit(name)
    pronounceable = is_pronounceable(name)
    digits = "".join(c for c in name if c.isdigit())

    if palindrome:
        score += 58
        reasons.append("palindrome (same both ways)")
        tags.add("palindrome")

    if alternating:
        score += 54
        reasons.append("letter-digit alternation")
        tags.add("alternating")

    if unit_len:
        unit = name[:unit_len]
        reps = n / unit_len
        reps_text = f"{reps:.1f}".rstrip("0").rstrip(".")
        score += 50 if unit_len == 2 else 44
        reasons.append(f"repeats '{unit}' {reps_text}x")
        tags.add("repeated")

    if pronounceable:
        score += 34
        reasons.append("easy consonant-vowel flow")
        tags.add("pronounceable")

    if digits:
        if len(digits) == 1:
            score += 3
            reasons.append("digit accent")
            tags.add("digit-pattern")
        elif len(set(digits)) == 1:
            score += 12
            reasons.append(f"digit rhythm '{digits}'")
            tags.add("digit-pattern")
        elif digit_run_is_ordered(digits):
            score += 9
            reasons.append(f"digit run {digits}")
            tags.add("digit-pattern")
        elif is_palindrome(digits):
            score += 7
            reasons.append("mirrored digits")
            tags.add("digit-pattern")
        else:
            score += 2
            reasons.append("digit pair")

    if n == 5:
        score += 7
        reasons.append("compact 5-character shape")
        tags.add("five")
    else:
        score += 1

    if name[0] in VOWELS and name[-1] in VOWELS:
        score += 2

    if not digits:
        score += 2

    if name in CURATED_SET:
        score += 80

    letters = "".join(c for c in name if c.isalpha())
    longest_cluster = max((len(m) for m in re.findall(r"[^aeiou]+", letters)), default=0)
    if longest_cluster >= 4:
        score -= 12
    elif longest_cluster == 3:
        score -= 6

    score -= min(2, sum(c in "jqx" for c in name))

    if not reasons:
        reasons.append("readable random letter mix" if not digits else "direct letter shape")

    if pronounceable or palindrome or alternating or unit_len:
        tier = 0
    elif n == 5:
        tier = 1
    else:
        tier = 2

    if palindrome and (alternating or unit_len):
        family = "triple"
    elif palindrome:
        family = "palindrome"
    elif alternating:
        family = "alternating"
    elif unit_len:
        family = "repeat"
    elif pronounceable:
        family = "pronounceable"
    else:
        family = "generic"

    return Candidate(name, score, tier, family, tuple(reasons[:3]), frozenset(tags))


# --------------------------------------------------------------------------
# Candidate generation
# --------------------------------------------------------------------------

def _allowed(value: str) -> bool:
    return (
        MIN_CLAIM_LENGTH <= len(value) <= MAX_CLAIM_LENGTH
        and value[0].isalpha()
        and value.isascii()
        and value.isalnum()
        and value == value.lower()
        and not re.search(r"(.)\1\1", value)
        and sum(c.isdigit() for c in value) <= 3
    )


def _add(out: set[str], value: str) -> None:
    if _allowed(value):
        out.add(value)


def _pronounceable_base(rng: random.Random, length: int) -> str:
    if length == 4:
        return rng.choice(ONSETS) + rng.choice(VOWELS) + rng.choice(ONSETS) + rng.choice(VOWELS)
    if length == 5:
        return (
            rng.choice(ONSETS)
            + rng.choice(VOWELS)
            + rng.choice(ONSETS)
            + rng.choice(VOWELS)
            + rng.choice(CODAS)
        )
    return (
        rng.choice(ONSETS)
        + rng.choice(VOWELS)
        + rng.choice(ONSETS)
        + rng.choice(VOWELS)
        + rng.choice(ONSETS)
        + rng.choice(VOWELS)
    )


CENTER = VOWELS + list("lnrsvz")


def _gen_palindromes(rng: random.Random, out: set[str]) -> None:
    for _ in range(9000):
        length = rng.choice((5, 6))
        a = rng.choice(SOFT_OUTER)
        b = rng.choice(MIDDLE)
        c = rng.choice(CENTER if length == 5 else MIDDLE)
        if length == 5:
            _add(out, a + b + c + b + a)
        else:
            _add(out, a + b + c + c + b + a)


def _gen_repeats(rng: random.Random, out: set[str]) -> None:
    syllables = [o + v for o in ONSETS for v in VOWELS]
    rng.shuffle(syllables)
    for syllable in syllables[:120]:
        _add(out, syllable + syllable + syllable)          # mimimi
        _add(out, syllable + syllable + syllable[0])       # mimim
        reversed_syllable = syllable[::-1]
        _add(out, reversed_syllable * 3)
        _add(out, reversed_syllable * 2 + reversed_syllable[0])

    for _ in range(500):
        syllable = rng.choice(ONSETS) + rng.choice(VOWELS) + rng.choice(CODAS)
        _add(out, syllable * 2)                            # murmur, bonbon
        _add(out, syllable + syllable[:2])                 # murmu


def _gen_alternating(rng: random.Random, out: set[str]) -> None:
    styles = ("constant", "ascending", "descending", "pair")
    letter_styles = ("consonants", "cv")
    for length in (5, 6):
        digit_count = 2 if length == 5 else 3
        for style in styles:
            for letter_style in letter_styles:
                for _ in range(700):
                    if style == "constant":
                        digit_seq = [rng.choice(DIGITS)] * digit_count
                    elif style == "ascending":
                        start = rng.randint(2, 7 - digit_count)
                        digit_seq = [str(start + i) for i in range(digit_count)]
                    elif style == "descending":
                        start = rng.randint(2 + digit_count, 9)
                        digit_seq = [str(start - i) for i in range(digit_count)]
                    else:
                        pair = [rng.choice(DIGITS), rng.choice(DIGITS)]
                        digit_seq = [pair[i % 2] for i in range(digit_count)]

                    letters: list[str] = []
                    for i in range(digit_count + 1):
                        if letter_style == "consonants":
                            letters.append(rng.choice(ONSETS))
                        else:
                            letters.append(rng.choice(ONSETS if i % 2 == 0 else VOWELS))

                    value = ""
                    for i in range(length):
                        value += letters[i // 2] if i % 2 == 0 else digit_seq[(i - 1) // 2]
                    _add(out, value)


def _gen_pronounceable(rng: random.Random, out: set[str]) -> None:
    for length, count in ((5, 7000), (6, 7000)):
        for _ in range(count):
            if length == 5 and rng.random() < 0.18:
                value = (
                    rng.choice(ONSETS)
                    + rng.choice(VOWELS)
                    + rng.choice(ONSETS)
                    + rng.choice(CODAS)
                    + rng.choice(VOWELS)
                )
            else:
                value = _pronounceable_base(rng, length)
            _add(out, value)

    for _ in range(3500):
        base = _pronounceable_base(rng, 4)
        _add(out, base + rng.choice(DIGITS))
    for _ in range(3500):
        base = _pronounceable_base(rng, 5)
        digit = rng.choice(DIGITS)
        if rng.random() < 0.35:
            digit = digit * 2
        _add(out, base + digit)


def _gen_generic(rng: random.Random, out: set[str]) -> None:
    for length in (5, 6):
        for _ in range(6000):
            value = ""
            previous_vowel = False
            for i in range(length):
                wants_vowel = rng.random() < 0.42
                if i and wants_vowel == previous_vowel and rng.random() < 0.72:
                    wants_vowel = not wants_vowel
                value += rng.choice(VOWELS if wants_vowel else ONSETS)
                previous_vowel = wants_vowel
            _add(out, value)


def build_pool(seed: str = DEFAULT_SEED) -> list[Candidate]:
    rng = random.Random(seed)
    raw: set[str] = set(CURATED)
    _gen_palindromes(rng, raw)
    _gen_repeats(rng, raw)
    _gen_alternating(rng, raw)
    _gen_pronounceable(rng, raw)
    _gen_generic(rng, raw)

    family_order = {
        "triple": 0,
        "palindrome": 1,
        "alternating": 2,
        "repeat": 3,
        "pronounceable": 4,
        "generic": 5,
    }
    candidates = [analyse(value) for value in raw]
    candidates.sort(
        key=lambda c: (
            c.tier,
            family_order[c.family],
            -c.score,
            hashlib.sha256(f"{seed}:{c.name}".encode()).hexdigest(),
        )
    )

    # Round-robin the families and lengths inside each quality tier.  This is
    # what puts a strong six-character pattern ahead of the endless tail of
    # five-character names, without letting any one shape flood the run.
    groups: dict[tuple[int, str, int], deque[Candidate]] = {}
    for candidate in candidates:
        key = (candidate.tier, candidate.family, len(candidate.name))
        groups.setdefault(key, deque()).append(candidate)

    ordered: list[Candidate] = []
    for tier in sorted({candidate.tier for candidate in candidates}):
        families = sorted(
            {family for (group_tier, family, _length) in groups if group_tier == tier},
            key=family_order.get,
        )
        while True:
            moved = False
            for family in families:
                for amount, length in ((2, 5), (1, 6)):
                    queue = groups.get((tier, family, length))
                    if not queue:
                        continue
                    for _ in range(amount):
                        if queue:
                            ordered.append(queue.popleft())
                            moved = True
            if not moved:
                break
    return ordered


def preview(count: int, seed: str) -> int:
    pool = build_pool(seed)
    print()
    print(f"Handle Hunter preview - next {count} local candidates")
    print(f"seed: {seed}   pool: {len(pool):,}   nothing is checked or claimed")
    print()
    print(f"{'#':>3}  {'handle':<6} {'score':>5}  why it ranked highly")
    print("-" * 78)
    for index, candidate in enumerate(pool[:count], 1):
        print(f"{index:>3}  {candidate.name:<6} {candidate.score:>5}  {'; '.join(candidate.reasons)}")
    print("-" * 78)
    print("Availability is unknown until claim mode asks Telegram.")
    print("Claim mode interleaves pattern tiers, so strong 6-character shapes are")
    print("tested before the long tail of ordinary 5-character names.")
    print()
    return 0


# --------------------------------------------------------------------------
# Paths, locking, logging
# --------------------------------------------------------------------------

def app_home(override: str | None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    if os.environ.get("HANDLE_HUNTER_HOME"):
        return Path(os.environ["HANDLE_HUNTER_HOME"]).expanduser().resolve()
    base = os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME


def secure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        user = os.environ.get("USERNAME") or os.environ.get("USER")
        if user:
            try:
                subprocess.run(
                    ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F"],
                    check=False,
                    capture_output=True,
                )
            except OSError:
                pass
    else:
        try:
            path.chmod(0o700)
        except OSError:
            pass


class RedactFilter(logging.Filter):
    def __init__(self, secrets: Iterable[str]):
        super().__init__()
        self.secrets = [s for s in secrets if s]

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        for secret in self.secrets:
            message = message.replace(secret, "***")
        record.msg = message
        record.args = ()
        return True


def setup_logging(home: Path, secrets: Iterable[str]) -> logging.Logger:
    logger = logging.getLogger("handle_hunter")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()
    logger.propagate = False

    redact = RedactFilter(secrets)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(logging.Formatter("%(message)s"))
    console.addFilter(redact)

    log_path = home / "handle_hunter.log"
    file_handler = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    file_handler.addFilter(redact)

    logger.addHandler(console)
    logger.addHandler(file_handler)

    telethon_log = logging.getLogger("telethon")
    telethon_log.setLevel(logging.WARNING)
    telethon_log.propagate = False
    telethon_log.handlers.clear()
    telethon_log.addHandler(console)
    telethon_log.addHandler(file_handler)
    try:
        log_path.chmod(0o600)
    except OSError:
        pass
    return logger


class InstanceLock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def acquire(self) -> None:
        self.handle = open(self.path, "a+")
        if self.handle.tell() == 0:
            self.handle.write("0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit(
                f"Another Handle Hunter instance is already using {self.path.parent}."
            )

    def release(self) -> None:
        if not self.handle:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self.handle.close()


# --------------------------------------------------------------------------
# SQLite progress
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    baseline_username TEXT,
    confirmed_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    account_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'active',
    claimed_username TEXT,
    completed_at TEXT,
    flood_wait_until TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS progress (
    account_id TEXT NOT NULL,
    candidate TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    detail TEXT,
    last_checked TEXT NOT NULL,
    cooldown_until TEXT,
    PRIMARY KEY (account_id, candidate)
);
CREATE TABLE IF NOT EXISTS pending (
    account_id TEXT PRIMARY KEY,
    candidate TEXT NOT NULL,
    requested_at TEXT NOT NULL
);
"""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def open_db(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.executescript(SCHEMA)
    connection.commit()
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return connection


def ensure_account(connection: sqlite3.Connection, account_id: str, current: str) -> sqlite3.Row:
    now = iso(utc_now())
    connection.execute(
        "INSERT OR IGNORE INTO accounts(account_id, baseline_username, confirmed_at, created_at)"
        " VALUES (?, NULL, NULL, ?)",
        (account_id, now),
    )
    connection.execute(
        "INSERT OR IGNORE INTO state(account_id, status, updated_at) VALUES (?, 'active', ?)",
        (account_id, now),
    )
    connection.commit()
    return connection.execute(
        "SELECT * FROM accounts WHERE account_id = ?", (account_id,)
    ).fetchone()


def get_state(connection: sqlite3.Connection, account_id: str) -> sqlite3.Row:
    connection.execute(
        "INSERT OR IGNORE INTO state(account_id, status, updated_at) VALUES (?, 'active', ?)",
        (account_id, iso(utc_now())),
    )
    connection.commit()
    return connection.execute(
        "SELECT * FROM state WHERE account_id = ?", (account_id,)
    ).fetchone()


def set_pending(connection: sqlite3.Connection, account_id: str, candidate: str) -> None:
    connection.execute(
        "INSERT INTO pending(account_id, candidate, requested_at) VALUES (?, ?, ?)"
        " ON CONFLICT(account_id) DO UPDATE SET candidate = excluded.candidate,"
        " requested_at = excluded.requested_at",
        (account_id, candidate, iso(utc_now())),
    )
    connection.commit()
    LOG.debug("pending claim saved: account=%s candidate=%s", account_id, candidate)


def clear_pending(connection: sqlite3.Connection, account_id: str) -> None:
    connection.execute("DELETE FROM pending WHERE account_id = ?", (account_id,))
    connection.commit()


def get_pending(connection: sqlite3.Connection, account_id: str) -> str | None:
    row = connection.execute(
        "SELECT candidate FROM pending WHERE account_id = ?", (account_id,)
    ).fetchone()
    return row["candidate"] if row else None


def record_check(
    connection: sqlite3.Connection,
    account_id: str,
    candidate: str,
    status: str,
    detail: str,
    cooldown_seconds: int | None,
) -> None:
    now = utc_now()
    cooldown = iso(now + timedelta(seconds=cooldown_seconds)) if cooldown_seconds else None
    connection.execute(
        "INSERT INTO progress(account_id, candidate, status, attempts, detail, last_checked, cooldown_until)"
        " VALUES (?, ?, ?, 1, ?, ?, ?)"
        " ON CONFLICT(account_id, candidate) DO UPDATE SET status = excluded.status,"
        " attempts = progress.attempts + 1, detail = excluded.detail,"
        " last_checked = excluded.last_checked, cooldown_until = excluded.cooldown_until",
        (account_id, candidate, status, detail, iso(now), cooldown),
    )
    connection.commit()
    LOG.debug("check %s -> %s (%s)", candidate, status, detail)


def record_success(connection: sqlite3.Connection, account_id: str, username: str) -> None:
    now = iso(utc_now())
    connection.execute(
        "UPDATE state SET status = 'completed', claimed_username = ?, completed_at = ?,"
        " flood_wait_until = NULL, updated_at = ? WHERE account_id = ?",
        (username, now, now, account_id),
    )
    connection.execute(
        "INSERT INTO progress(account_id, candidate, status, attempts, detail, last_checked)"
        " VALUES (?, ?, 'claimed', 1, 'verified', ?)"
        " ON CONFLICT(account_id, candidate) DO UPDATE SET status = 'claimed',"
        " attempts = progress.attempts + 1, last_checked = excluded.last_checked",
        (account_id, username, now),
    )
    connection.execute("DELETE FROM pending WHERE account_id = ?", (account_id,))
    connection.commit()
    LOG.debug("verified success: account=%s username=%s", account_id, username)


def count_progress(connection: sqlite3.Connection, account_id: str) -> dict[str, int]:
    rows = connection.execute(
        "SELECT status, COUNT(*) AS amount FROM progress WHERE account_id = ? GROUP BY status",
        (account_id,),
    ).fetchall()
    return {row["status"]: row["amount"] for row in rows}


# --------------------------------------------------------------------------
# Telegram helpers
# --------------------------------------------------------------------------

def load_telegram():
    try:
        from telethon import TelegramClient, errors
        # Telethon 1.46 has no client.checkUsername wrapper; the raw TL calls are
        # the same account.checkUsername / account.updateUsername methods.
        from telethon.tl.functions.account import CheckUsernameRequest, UpdateUsernameRequest
    except ImportError:
        raise SystemExit(
            "Telethon is not installed. Run: pip install -r requirements.txt"
        )
    return TelegramClient, errors, CheckUsernameRequest, UpdateUsernameRequest


def load_api_credentials() -> tuple[int, str]:
    raw_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    if not raw_id or not api_hash:
        raise SystemExit(
            "Set TG_API_ID and TG_API_HASH first. Create an app at https://my.telegram.org."
        )
    try:
        api_id = int(raw_id)
    except ValueError:
        raise SystemExit("TG_API_ID must be numeric.")
    return api_id, api_hash


def format_wait(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


async def sleep_wait(seconds: float, reason: str) -> None:
    print(f"  {reason}: waiting {format_wait(seconds)} (full flood wait is honoured)")
    await asyncio.sleep(seconds + 2)


def transient_error(errors, exc: BaseException) -> bool:
    names = (
        "RpcCallFailError",
        "RpcMcgetFailError",
        "ServerError",
        "TimedOutError",
    )
    classes = [getattr(errors, name, None) for name in names]
    transient = tuple(cls for cls in classes if isinstance(cls, type)) + (
        ConnectionError,
        OSError,
        asyncio.TimeoutError,
    )
    if isinstance(exc, transient):
        return True
    if isinstance(exc, errors.RPCError):
        code = getattr(exc, "code", None)
        return code is None or int(code) >= 500
    return False


def make_client(TelegramClient, api_id: int, api_hash: str, session: Path):
    return TelegramClient(
        str(session),
        api_id,
        api_hash,
        device_model="Handle Hunter",
        system_version="Windows",
        app_version=APP_VERSION,
        auto_reconnect=True,
        request_retries=3,
        timeout=30,
        flood_sleep_threshold=0,
    )


async def login_with_flood(client, errors) -> None:
    while True:
        try:
            await login_client(client)
            return
        except errors.FloodWaitError as exc:
            await sleep_wait(exc.seconds, "login flood wait")


async def login_client(client) -> None:
    def ask_phone() -> str:
        return input("Phone number (international format, e.g. +491234567890): ").strip()

    def ask_code() -> str:
        return input("Telegram login code: ").strip()

    def ask_password() -> str:
        return getpass.getpass("Two-step verification password (Enter if disabled): ")

    await client.start(
        phone=ask_phone,
        code_callback=ask_code,
        password=ask_password,
        max_attempts=3,
    )


async def fetch_me(client):
    last: BaseException | None = None
    for attempt in range(4):
        try:
            if not client.is_connected():
                await client.connect()
            return await client.get_me()
        except Exception as exc:  # classification happens at the caller
            last = exc
            try:
                from telethon import errors as tg_errors

                if isinstance(exc, tg_errors.FloodWaitError):
                    await sleep_wait(exc.seconds, "profile flood wait")
                    continue
            except ImportError:
                pass
            await asyncio.sleep(1.5 * (attempt + 1))
    if last:
        raise last
    return None


async def ensure_connected(client) -> None:
    if not client.is_connected():
        await client.connect()


def render_state(connection: sqlite3.Connection, account_id: str) -> None:
    state = get_state(connection, account_id)
    counts = count_progress(connection, account_id)
    print(f"Status        : {state['status']}")
    if state["claimed_username"]:
        print(f"Claimed       : @{state['claimed_username']}")
    if state["completed_at"]:
        print(f"Completed at  : {state['completed_at']}")
    if state["flood_wait_until"]:
        remaining = (parse_iso(state["flood_wait_until"]) - utc_now()).total_seconds()
        if remaining > 0:
            print(f"Flood wait    : {format_wait(remaining)} remaining")
    if counts:
        summary = ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
        print(f"Checks        : {summary}")
    else:
        print("Checks        : none yet")


# --------------------------------------------------------------------------
# Claim engine
# --------------------------------------------------------------------------

async def wait_out_saved_flood(connection: sqlite3.Connection, account_id: str) -> None:
    state = get_state(connection, account_id)
    until = parse_iso(state["flood_wait_until"])
    if until:
        remaining = (until - utc_now()).total_seconds()
        if remaining > 0:
            await sleep_wait(remaining, "Saved flood wait")
        connection.execute(
            "UPDATE state SET flood_wait_until = NULL WHERE account_id = ?", (account_id,)
        )
        connection.commit()


def set_flood_wait(connection: sqlite3.Connection, account_id: str, seconds: float) -> None:
    connection.execute(
        "UPDATE state SET flood_wait_until = ?, updated_at = ? WHERE account_id = ?",
        (iso(utc_now() + timedelta(seconds=seconds)), iso(utc_now()), account_id),
    )
    connection.commit()


def ordered_candidates(connection: sqlite3.Connection, account_id: str, pool: Sequence[Candidate]) -> list[str]:
    now = utc_now()
    rows = {
        row["candidate"]: row
        for row in connection.execute(
            "SELECT candidate, status, cooldown_until FROM progress WHERE account_id = ?",
            (account_id,),
        ).fetchall()
    }
    result: list[str] = []
    for candidate in pool:
        row = rows.get(candidate.name)
        if row is None:
            result.append(candidate.name)
            continue
        if row["status"] in ("invalid", "purchase", "claimed"):
            continue
        cooldown = parse_iso(row["cooldown_until"])
        if cooldown and cooldown > now:
            continue
        result.append(candidate.name)
    return result


def earliest_cooldown(connection: sqlite3.Connection, account_id: str) -> float:
    row = connection.execute(
        "SELECT MIN(cooldown_until) AS soonest FROM progress"
        " WHERE account_id = ? AND cooldown_until IS NOT NULL",
        (account_id,),
    ).fetchone()
    soonest = parse_iso(row["soonest"]) if row else None
    if not soonest:
        return 60.0
    return max(5.0, (soonest - utc_now()).total_seconds())


async def check_candidate(
    client,
    errors,
    CheckUsernameRequest,
    connection: sqlite3.Connection,
    account_id: str,
    candidate: str,
) -> str:
    transient_attempts = 0
    while True:
        try:
            await ensure_connected(client)
            available = await client(CheckUsernameRequest(candidate))
            return "available" if available else "occupied"
        except errors.FloodWaitError as exc:
            set_flood_wait(connection, account_id, exc.seconds)
            await sleep_wait(exc.seconds, f"check flood wait for @{candidate}")
            connection.execute(
                "UPDATE state SET flood_wait_until = NULL WHERE account_id = ?", (account_id,)
            )
            connection.commit()
        except errors.UsernamePurchaseAvailableError:
            return "purchase"
        except errors.UsernameInvalidError:
            return "invalid"
        except errors.UsernameNotOccupiedError:
            return "available"
        except errors.UsernameOccupiedError:
            return "occupied"
        except errors.UnauthorizedError:
            raise
        except Exception as exc:
            if not transient_error(errors, exc):
                raise
            transient_attempts += 1
            if transient_attempts > 5:
                return "transient"
            delay = min(30.0, 2.0 ** transient_attempts)
            print(f"  network problem ({type(exc).__name__}); backing off {delay:.0f}s")
            await asyncio.sleep(delay)


async def verify_username(client, expected: str, errors=None) -> bool:
    for attempt in range(7):
        try:
            me = await client.get_me()
            current = (me.username or "").lower() if me else ""
            if current == expected:
                return True
            if attempt == 6:
                return False
        except Exception as exc:
            if errors is not None and isinstance(exc, errors.FloodWaitError):
                await sleep_wait(exc.seconds, "profile flood wait")
        await asyncio.sleep(min(2.5, 0.8 * (attempt + 1)))
    return False


class ClaimUncertain(Exception):
    pass


async def claim_candidate(
    client,
    errors,
    UpdateUsernameRequest,
    connection: sqlite3.Connection,
    account_id: str,
    baseline: str,
    candidate: str,
    cooldown_seconds: int,
) -> str:
    """Return success, occupied, invalid, purchase or transient.

    The pending row is committed before the update request leaves the machine.
    After every reconnect the current account username is checked first.
    """
    set_pending(connection, account_id, candidate)

    async def still_down() -> str:
        try:
            me = await client.get_me()
            current = (me.username or "").lower() if me else ""
        except Exception:
            current = ""
        if current and current != baseline:
            if await verify_username(client, current, errors):
                record_success(connection, account_id, current)
                return "success"
        raise ClaimUncertain(
            "The network did not recover during the claim. The pending claim is saved; "
            "restart and the current username will be checked before anything else."
        )

    transient_attempts = 0
    while True:
        try:
            await ensure_connected(client)
            me = await client.get_me()
            current = (me.username or "").lower() if me else ""
        except errors.UnauthorizedError:
            raise
        except errors.FloodWaitError as exc:
            set_flood_wait(connection, account_id, exc.seconds)
            await sleep_wait(exc.seconds, "profile flood wait")
            connection.execute(
                "UPDATE state SET flood_wait_until = NULL WHERE account_id = ?", (account_id,)
            )
            connection.commit()
            continue
        except Exception as exc:
            if not transient_error(errors, exc):
                raise
            transient_attempts += 1
            if transient_attempts > 8:
                return await still_down()
            delay = min(60.0, 2.5 ** transient_attempts)
            print(f"  connect problem; verifying account after {delay:.0f}s")
            await asyncio.sleep(delay)
            continue

        if current and current != baseline:
            if await verify_username(client, current, errors):
                record_success(connection, account_id, current)
                print(f"  account already carries @{current}; recording it as the result.")
                return "success"
            raise ClaimUncertain(
                f"Current username @{current} is not the baseline @{baseline}."
            )

        try:
            user = await client(UpdateUsernameRequest(candidate))
        except errors.FloodWaitError as exc:
            set_flood_wait(connection, account_id, exc.seconds)
            await sleep_wait(exc.seconds, f"claim flood wait for @{candidate}")
            connection.execute(
                "UPDATE state SET flood_wait_until = NULL WHERE account_id = ?", (account_id,)
            )
            connection.commit()
            continue
        except errors.UsernameOccupiedError:
            record_check(connection, account_id, candidate, "occupied", "taken during claim", cooldown_seconds)
            clear_pending(connection, account_id)
            return "occupied"
        except errors.UsernameInvalidError:
            record_check(connection, account_id, candidate, "invalid", "invalid during claim", None)
            clear_pending(connection, account_id)
            return "invalid"
        except errors.UsernamePurchaseAvailableError:
            record_check(connection, account_id, candidate, "purchase", "purchase-only during claim", None)
            clear_pending(connection, account_id)
            return "purchase"
        except errors.UsernameNotModifiedError:
            if await verify_username(client, candidate, errors):
                record_success(connection, account_id, candidate)
                return "success"
            clear_pending(connection, account_id)
            return "transient"
        except errors.UsernameNotOccupiedError:
            if await verify_username(client, candidate, errors):
                record_success(connection, account_id, candidate)
                return "success"
            clear_pending(connection, account_id)
            return "transient"
        except errors.UnauthorizedError:
            raise
        except Exception as exc:
            if not transient_error(errors, exc):
                raise
            transient_attempts += 1
            if transient_attempts > 8:
                return await still_down()
            delay = min(60.0, 2.5 ** transient_attempts)
            print(f"  update problem ({type(exc).__name__}); checking account after {delay:.0f}s")
            await asyncio.sleep(delay)
            continue

        reported = (getattr(user, "username", None) or "").lower()
        if reported == candidate or await verify_username(client, candidate, errors):
            record_success(connection, account_id, candidate)
            return "success"

        raise ClaimUncertain(
            f"updateUsername('{candidate}') returned, but the profile still does not show it. "
            "The pending claim stays saved; restart to resolve it safely."
        )


async def search(
    client,
    errors,
    CheckUsernameRequest,
    UpdateUsernameRequest,
    connection: sqlite3.Connection,
    account_id: str,
    baseline: str,
    pool: Sequence[Candidate],
    delay: float,
    cooldown_hours: float,
) -> str:
    pending = get_pending(connection, account_id)
    pending_first = pending
    seen: set[str] = set()
    cooldown_seconds = max(1, int(cooldown_hours * 3600))
    last_print = 0.0

    while True:
        if pending_first:
            queue = [pending_first] + [
                name
                for name in ordered_candidates(connection, account_id, pool)
                if name != pending_first
            ]
            pending_first = None
        else:
            queue = ordered_candidates(connection, account_id, pool)

        queue = [name for name in queue if name not in seen]
        if not queue:
            wait = earliest_cooldown(connection, account_id)
            print(f"Pool exhausted for now; revisiting occupied names in {format_wait(wait)}.")
            await asyncio.sleep(wait + 1)
            seen.clear()
            continue

        for name in queue:
            if name in seen:
                continue
            seen.add(name)

            if get_pending(connection, account_id):
                known = False
                current = ""
                for attempt in range(4):
                    try:
                        me = await client.get_me()
                        current = (me.username or "").lower() if me else ""
                        known = True
                        break
                    except errors.FloodWaitError as exc:
                        set_flood_wait(connection, account_id, exc.seconds)
                        await sleep_wait(exc.seconds, "profile flood wait")
                    except Exception:
                        await asyncio.sleep(1.5 * (attempt + 1))
                if not known:
                    raise ClaimUncertain(
                        "A pending claim exists and the account profile cannot be read. "
                        "Restart when the connection is stable."
                    )
                if current and current != baseline:
                    if await verify_username(client, current, errors):
                        record_success(connection, account_id, current)
                        print(f"Pending claim landed as @{current}; stopping.")
                        return current
                    raise ClaimUncertain(
                        f"Username @{current} differs from baseline @{baseline}."
                    )

            if delay > 0:
                await asyncio.sleep(delay + random.uniform(0.0, delay * 0.35))

            try:
                result = await check_candidate(
                    client, errors, CheckUsernameRequest, connection, account_id, name
                )
            except errors.UnauthorizedError:
                raise
            except ClaimUncertain:
                raise
            except Exception as exc:
                print(f"  check error for @{name}: {type(exc).__name__}: {exc}")
                record_check(connection, account_id, name, "transient", type(exc).__name__, 900)
                continue

            if result == "available":
                print(f"AVAILABLE  @{name} -> sending claim")
                LOG.debug("candidate available: %s", name)
                try:
                    outcome = await claim_candidate(
                        client,
                        errors,
                        UpdateUsernameRequest,
                        connection,
                        account_id,
                        baseline,
                        name,
                        cooldown_seconds,
                    )
                except ClaimUncertain:
                    raise
                except errors.UnauthorizedError:
                    raise
                except Exception as exc:
                    print(f"  claim error for @{name}: {type(exc).__name__}: {exc}")
                    record_check(connection, account_id, name, "transient", type(exc).__name__, 900)
                    continue

                if outcome == "success":
                    return name
                if outcome == "occupied":
                    print(f"  @{name} was taken between check and claim; continuing.")
                elif outcome == "purchase":
                    print(f"  @{name} is purchase-only; skipping permanently.")
                elif outcome == "invalid":
                    print(f"  @{name} is invalid; skipping permanently.")
                else:
                    print(f"  @{name} hit a transient error; retrying it later.")
                continue

            if result == "occupied":
                record_check(connection, account_id, name, "occupied", "occupied", cooldown_seconds)
            elif result == "purchase":
                record_check(connection, account_id, name, "purchase", "purchase-only", None)
                print(f"  purchase-only: @{name}")
            elif result == "invalid":
                record_check(connection, account_id, name, "invalid", "invalid", None)
            elif result == "transient":
                record_check(connection, account_id, name, "transient", "network backoff exhausted", 900)

            now = time.monotonic()
            if now - last_print > 45:
                counts = count_progress(connection, account_id)
                print(
                    f"  progress: {counts.get('occupied', 0)} occupied, "
                    f"{counts.get('invalid', 0)} invalid, "
                    f"{counts.get('purchase', 0)} purchase-only"
                )
                last_print = now


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

async def run_claim(args, home: Path, connection: sqlite3.Connection) -> int:
    TelegramClient, errors, CheckUsernameRequest, UpdateUsernameRequest = load_telegram()
    api_id, api_hash = load_api_credentials()

    session = home / "session" / "handle_hunter"
    secure_dir(session.parent)

    client = make_client(TelegramClient, api_id, api_hash, session)
    try:
        await login_with_flood(client, errors)
        try:
            Path(str(session) + ".session").chmod(0o600)
        except OSError:
            pass
        me = await fetch_me(client)
        if me is None:
            raise SystemExit("Could not read the logged-in account.")

        account_id = str(me.id)
        current = (me.username or "").lower()
        row = ensure_account(connection, account_id, current)

        print()
        print(f"Logged in as account ID {account_id} (@{current})" if current else
              f"Logged in as account ID {account_id} (no username)")
        print(f"Local data: {home}")

        state = get_state(connection, account_id)
        pending = get_pending(connection, account_id)
        if state["status"] == "completed" and not args.force:
            print(f"Search already completed for this account: @{state['claimed_username']}")
            print("Use --force to start a new search (this may replace that username).")
            render_state(connection, account_id)
            return 0

        if args.force:
            if state["status"] == "completed":
                print(f"Starting a new search over the completed result @{state['claimed_username']}.")
            elif pending:
                print(f"--force requested, but pending claim @{pending} is resolved first.")
            else:
                print("Starting a new search with --force.")

        if not row["confirmed_at"]:
            print()
            print("  Account check")
            print(f"  Account ID : {account_id}")
            print(f"  Username   : @{current}" if current else "  Username   : (none)")
            print()
            print("  A successful claim may REPLACE this account's current basic username.")
            assert current is not None
            answer = input('  Type "yes" to confirm this is the intended account: ').strip().lower()
            if answer != "yes":
                print("Not confirmed. Nothing was changed.")
                return 0
            connection.execute(
                "UPDATE accounts SET confirmed_at = ?, baseline_username = ? WHERE account_id = ?",
                (iso(utc_now()), current, account_id),
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM accounts WHERE account_id = ?", (account_id,)
            ).fetchone()
            print("  Confirmed and bound to this account ID.")
        else:
            baseline_shown = row["baseline_username"]
            print(
                f"Confirmed account; original basic username: @{baseline_shown}"
                if baseline_shown
                else "Confirmed account; original basic username: (none)"
            )

        baseline = row["baseline_username"] or ""
        if args.force and not pending:
            connection.execute(
                "UPDATE accounts SET baseline_username = ? WHERE account_id = ?",
                (current, account_id),
            )
            connection.execute(
                "UPDATE state SET status = 'active', claimed_username = NULL,"
                " completed_at = NULL, updated_at = ? WHERE account_id = ?",
                (iso(utc_now()), account_id),
            )
            connection.commit()
            baseline = current
            state = get_state(connection, account_id)

        # Resolve a claim that may have landed before a crash or disconnect.
        if pending:
            print(f"Pending claim found: @{pending}")
            if current and current != baseline:
                if await verify_username(client, current, errors):
                    record_success(connection, account_id, current)
                    print(f"Recovered verified success: @{current}")
                    return 0
                raise SystemExit(
                    f"Current username @{current} changed, but cannot verify it. Inspect the account."
                )
            if not current:
                for _ in range(4):
                    await asyncio.sleep(1.5)
                    me = await fetch_me(client)
                    current = (me.username or "").lower() if me else ""
                    if current:
                        break
                if current and current != baseline:
                    record_success(connection, account_id, current)
                    print(f"Recovered verified success: @{current}")
                    return 0
            print("Pending claim did not land; it will be retried first.")
        elif current != baseline and state["status"] != "completed":
            if await verify_username(client, current, errors):
                record_success(connection, account_id, current)
                print(
                    f"Username changed outside this run to @{current}; "
                    "recording it as complete so a restart will not replace it."
                )
                return 0
            raise ClaimUncertain(
                f"Username @{current} differs from baseline @{baseline}, but cannot be verified."
            )

        if not baseline and not current:
            connection.execute(
                "UPDATE accounts SET baseline_username = '' WHERE account_id = ?",
                (account_id,),
            )
            connection.commit()

        await wait_out_saved_flood(connection, account_id)
        pool = build_pool(args.seed)
        print()
        print(f"Searching {len(pool):,} ranked candidates; delay {args.delay:.1f}s;"
              f" occupied cooldown {args.cooldown_hours:g}h")
        print("Press Ctrl+C to stop. Progress is saved after every check.")
        print()

        claimed = await search(
            client,
            errors,
            CheckUsernameRequest,
            UpdateUsernameRequest,
            connection,
            account_id,
            baseline,
            pool,
            args.delay,
            args.cooldown_hours,
        )

        state = get_state(connection, account_id)
        if state["status"] == "completed":
            print()
            print(f"SUCCESS - this account now has @{state['claimed_username']}")
            print("Completion is recorded; a normal restart will not replace it.")
            return 0
        print(f"SUCCESS - @{claimed}")
        return 0

    except errors.UnauthorizedError:
        raise SystemExit("Session is no longer authorised. Run: python handle_hunter.py login")
    except ClaimUncertain as exc:
        print()
        print(f"CLAIM UNCERTAIN: {exc}")
        print("The pending claim is saved. Restart the same command; it checks the")
        print("account's current username before touching another candidate.")
        return 3
    except errors.RPCError as exc:
        raise SystemExit(f"Telegram error: {type(exc).__name__}: {exc}")
    except KeyboardInterrupt:
        print()
        print("Stopped. Any pending claim stays saved for a safe restart.")
        return 130
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def run_login(args, home: Path, connection: sqlite3.Connection) -> int:
    TelegramClient, errors, _, _ = load_telegram()
    api_id, api_hash = load_api_credentials()
    session = home / "session" / "handle_hunter"
    secure_dir(session.parent)
    client = make_client(TelegramClient, api_id, api_hash, session)
    try:
        await login_with_flood(client, errors)
        try:
            Path(str(session) + ".session").chmod(0o600)
        except OSError:
            pass
        me = await fetch_me(client)
        if me is None:
            raise SystemExit("Could not read the logged-in account.")
        account_id = str(me.id)
        current = (me.username or "").lower()
        row = ensure_account(connection, account_id, current)

        print()
        print(f"Account ID   : {account_id}")
        print(f"Username     : @{current}" if current else "Username     : (none)")
        print(f"Session file : {session}.session (private)")
        print(f"Database     : {home / 'progress.sqlite3'}")
        print()
        if row["confirmed_at"]:
            baseline = row["baseline_username"]
            print(
                f"Already confirmed; baseline basic username: @{baseline}"
                if baseline
                else "Already confirmed; baseline basic username: (none)"
            )
        else:
            print("A successful claim may REPLACE the current basic username.")
            answer = input('Type "yes" to confirm this is the intended account: ').strip().lower()
            if answer != "yes":
                print("Login kept, but account is not confirmed yet.")
                return 0
            connection.execute(
                "UPDATE accounts SET confirmed_at = ?, baseline_username = ? WHERE account_id = ?",
                (iso(utc_now()), current, account_id),
            )
            connection.commit()
            print("Confirmed. You can now run claim mode.")
        render_state(connection, account_id)
        return 0
    except errors.UnauthorizedError:
        raise SystemExit("Login failed or the session is unauthorised. Run login again.")
    except errors.RPCError as exc:
        raise SystemExit(f"Telegram error during login: {type(exc).__name__}: {exc}")
    except KeyboardInterrupt:
        print("\nLogin cancelled.")
        return 130
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


def run_status(home: Path, connection: sqlite3.Connection) -> int:
    accounts = connection.execute("SELECT * FROM accounts ORDER BY created_at").fetchall()
    if not accounts:
        print("No account has logged in yet.")
        return 0
    for account in accounts:
        print(f"Account ID : {account['account_id']}")
        print(f"Baseline   : @{account['baseline_username']}" if account["baseline_username"]
              else "Baseline   : (none)")
        print(f"Confirmed  : {account['confirmed_at'] or 'no'}")
        render_state(connection, account["account_id"])
        print()
    return 0


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="handle_hunter.py",
        description="Generate, rank, check and claim memorable Telegram handles.",
    )
    parser.add_argument("--home", help="data/session directory (default: %%LOCALAPPDATA%%\\HandleHunter)")
    parser.add_argument("--preview", action="store_true", help="print the next 30 local candidates and exit")
    parser.add_argument("--count", type=int, default=30, help="preview count (default 30)")
    parser.add_argument("--seed", default=DEFAULT_SEED, help="deterministic generator seed")

    commands = parser.add_subparsers(dest="command")
    commands.add_parser("login", help="log in locally and show/confirm the account")

    claim = commands.add_parser("claim", help="check and claim the next verified free handle")
    claim.add_argument("--cooldown-hours", type=float, default=DEFAULT_COOLDOWN_HOURS,
                       help="wait before revisiting an occupied name (default 6)")
    claim.add_argument("--delay", type=float, default=1.4,
                       help="minimum seconds between checks (default 1.4)")
    claim.add_argument("--force", action="store_true",
                       help="start a new search even if completion is recorded")

    commands.add_parser("status", help="show saved progress without logging in")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])

    if args.preview:
        if args.count < 1:
            raise SystemExit("--count must be at least 1.")
        return preview(args.count, args.seed)

    if not args.command:
        parse_args(["--help"])
        return 0

    home = app_home(args.home)
    secure_dir(home)
    secrets = [os.environ.get("TG_API_HASH", ""), os.environ.get("TG_API_ID", "")]
    setup_logging(home, secrets)
    lock = InstanceLock(home / "handle_hunter.lock")
    lock.acquire()
    connection = None
    try:
        connection = open_db(home / "progress.sqlite3")
        if args.command == "status":
            return run_status(home, connection)
        if args.command == "login":
            return asyncio.run(run_login(args, home, connection))
        if args.command == "claim":
            if not 0 <= args.cooldown_hours <= 24 * 14:
                raise SystemExit("--cooldown-hours must be between 0 and 336.")
            if args.delay < 0:
                raise SystemExit("--delay cannot be negative.")
            return asyncio.run(run_claim(args, home, connection))
        raise SystemExit("Unknown command.")
    finally:
        if connection is not None:
            connection.close()
        lock.release()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
