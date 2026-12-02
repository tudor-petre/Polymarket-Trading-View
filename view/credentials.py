# Adapted from Polymarket-5min-Crypto-Bot bot/credentials.py (copied 2026-12-02)
"""Load the view's Polymarket US API key from its fixed file outside the repo.

Rules (CLAUDE.md hard rule 2):
- The file is always ``~/.config/pm5m-view/credentials.env`` (:data:`CREDENTIALS_PATH`).
  It is not configurable in config.yaml, so the view can never be pointed at the
  bot's key by mistake.
- Refused: a path inside this repository; a path under ``~/.config/pm5m/`` (the bot's
  key, which belongs to the 24/7 recorder); a symlink that resolves to either; a file
  readable by group or others (needs chmod 600); a folder that group or others can
  enter (needs chmod 700).
- Only ``POLYMARKET_US_KEY_ID`` and ``POLYMARKET_US_SECRET_KEY`` are read. Every other
  line is skipped without being stored.
- Values go straight into :class:`Secret`. No error message ever contains a value or
  the text of a line from the file, only variable names and line numbers.
- Nothing here touches ``os.environ``.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KEY_ID_VAR = "POLYMARKET_US_KEY_ID"
SECRET_VAR = "POLYMARKET_US_SECRET_KEY"
ALLOWED = (KEY_ID_VAR, SECRET_VAR)

CREDENTIALS_PATH = Path.home() / ".config" / "pm5m-view" / "credentials.env"
BOT_KEY_DIR = Path.home() / ".config" / "pm5m"            # the bot's key: never ours to read
REPO_DIR = Path(__file__).resolve().parents[1]


class CredentialsError(Exception):
    """The credentials file is missing, unsafe or incomplete. Never contains values."""


class Secret:
    """Holds a secret string; never reveals it through repr, str or format."""

    __slots__ = ("_value",)
    _MASK = "Secret('***')"

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise CredentialsError("Secret value must be a non-empty string")
        self._value = value

    def reveal(self) -> str:
        """Return the raw value. Call only where the value is actually used (signing)."""
        return self._value

    def scrub(self, text: str) -> str:
        """Replace every occurrence of the secret in ``text`` with ***, without revealing it."""
        return text.replace(self._value, "***")

    def __repr__(self) -> str:
        return self._MASK

    __str__ = __repr__

    def __format__(self, format_spec: str) -> str:
        return self._MASK

    def __reduce__(self) -> Any:  # block pickling, which would copy the value out
        raise TypeError("Secret cannot be pickled")

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash((Secret, self._value))


@dataclass(frozen=True)
class ApiCredentials:
    """Both fields are Secret: repr/str/format print Secret('***')."""

    key_id: Secret
    secret_key: Secret


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_credentials(text: str) -> ApiCredentials:
    """Extract the two allowed variables from KEY=VALUE text (``export`` and quotes allowed)."""
    found: dict[str, Secret] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        name, sep, value = line.partition("=")
        if not sep:
            name = line.split(None, 1)[0]      # "NAME value" without '=': report it, by name only
        name = name.strip()
        if name not in ALLOWED:
            continue                           # everything else: ignored, never stored
        if not sep:
            raise CredentialsError(f"line {lineno}: {name} has no '='")
        if name in found:
            raise CredentialsError(f"line {lineno}: {name} is defined more than once")
        value = _unquote(value.strip())
        if not value:
            raise CredentialsError(f"line {lineno}: {name} is empty")
        found[name] = Secret(value)
    missing = [n for n in ALLOWED if n not in found]
    if missing:
        raise CredentialsError(f"missing {', '.join(missing)}")
    return ApiCredentials(key_id=found[KEY_ID_VAR], secret_key=found[SECRET_VAR])


def _within(path: Path, folder: Path) -> bool:
    """True if ``path`` is ``folder`` or inside it (compares whole path parts, not text
    prefixes, so ``~/.config/pm5m-view`` is NOT inside ``~/.config/pm5m``)."""
    return path == folder or folder in path.parents


def check_location(path: Path, *, repo_dir: Path = REPO_DIR, bot_key_dir: Path = BOT_KEY_DIR) -> Path:
    """Refuse locations we must never read from. Returns the resolved path.

    The path AS GIVEN is checked first with pure path logic, so a forbidden path is
    refused before anything on disk is touched (the bot's folder is never even
    stat-ed). Only then is it resolved (symlinks followed) and checked again, which
    catches a symlink pointing into a forbidden folder."""
    if not path.is_absolute():
        raise CredentialsError(f"credentials path must be absolute: {path}")
    repo = repo_dir.resolve()

    def refuse_if_forbidden(candidate: Path) -> None:
        if _within(candidate, repo) or _within(candidate, repo_dir):
            raise CredentialsError(f"credentials file must be outside the repository: {path}")
        if _within(candidate, bot_key_dir):
            raise CredentialsError(f"refusing the bot's key folder {bot_key_dir}: the view has its own key")

    refuse_if_forbidden(path)
    resolved = path.resolve()
    refuse_if_forbidden(resolved)
    return resolved


def load_credentials(path: str | os.PathLike[str] = CREDENTIALS_PATH, *, repo_dir: Path = REPO_DIR,
                     bot_key_dir: Path = BOT_KEY_DIR) -> ApiCredentials:
    """Read the credentials file after checking its location, folder and file modes.

    ``repo_dir`` and ``bot_key_dir`` exist so tests can use temporary folders; the
    program always uses the defaults.
    """
    p = Path(os.path.expanduser(os.fspath(path)))
    resolved = check_location(p, repo_dir=repo_dir, bot_key_dir=bot_key_dir)
    folder = resolved.parent
    try:
        st_dir = folder.stat()
    except FileNotFoundError:
        raise CredentialsError(f"credentials folder not found: {folder}") from None
    except OSError as exc:
        raise CredentialsError(f"cannot access credentials folder {folder}: {exc.strerror}") from None
    if st_dir.st_mode & 0o077:
        raise CredentialsError(
            f"credentials folder {folder} is accessible by group or others "
            f"(mode {stat.S_IMODE(st_dir.st_mode):o}); run: chmod 700 {folder}")
    try:
        st = resolved.stat()
    except FileNotFoundError:
        raise CredentialsError(f"credentials file not found: {p}") from None
    except OSError as exc:
        raise CredentialsError(f"cannot access credentials file {p}: {exc.strerror}") from None
    if not stat.S_ISREG(st.st_mode):
        raise CredentialsError(f"credentials path is not a regular file: {p}")
    if st.st_mode & 0o077:
        raise CredentialsError(
            f"credentials file {p} is readable by group or others "
            f"(mode {stat.S_IMODE(st.st_mode):o}); run: chmod 600 {p}")
    try:
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CredentialsError(f"cannot read credentials file {p}: {type(exc).__name__}") from None
    return parse_credentials(text)
