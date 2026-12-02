# Adapted from Polymarket-5min-Crypto-Bot tests/test_credentials.py (copied 2026-12-02)
"""view/credentials.py: only two variables read, unsafe locations refused, values never
in errors or logs.

Every file here is fake and lives in pytest's tmp_path. No test ever reads, stats or
lists the real ~/.config/pm5m-view/ or ~/.config/pm5m/ folders: the location checks are
pure path logic, and every load uses an explicit temporary path.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from view.credentials import (
    BOT_KEY_DIR,
    CREDENTIALS_PATH,
    ApiCredentials,
    CredentialsError,
    Secret,
    check_location,
    load_credentials,
    parse_credentials,
)

KEY = "fake-key-id-0000"
SECRET = "ZmFrZS1zZWNyZXQtdGhhdC1tdXN0LW5ldmVyLWFwcGVhcg=="
GOOD = f"POLYMARKET_US_KEY_ID={KEY}\nPOLYMARKET_US_SECRET_KEY={SECRET}\n"


def write(tmp_path: Path, text: str, mode: int = 0o600, dir_mode: int = 0o700) -> Path:
    folder = tmp_path / "pm5m-view"
    folder.mkdir(exist_ok=True)
    os.chmod(folder, dir_mode)
    p = folder / "credentials.env"
    p.write_text(text, encoding="utf-8")
    os.chmod(p, mode)
    return p


def test_default_location_is_fixed_and_not_the_bots() -> None:
    # Path arithmetic only: nothing on disk is touched.
    assert CREDENTIALS_PATH == Path.home() / ".config" / "pm5m-view" / "credentials.env"
    assert BOT_KEY_DIR == Path.home() / ".config" / "pm5m"
    assert BOT_KEY_DIR not in CREDENTIALS_PATH.parents


def test_reads_exactly_the_two_variables(tmp_path: Path) -> None:
    creds = load_credentials(write(tmp_path, GOOD))
    assert isinstance(creds, ApiCredentials)
    assert isinstance(creds.key_id, Secret) and isinstance(creds.secret_key, Secret)
    assert creds.key_id.reveal() == KEY and creds.secret_key.reveal() == SECRET


def test_every_other_variable_is_ignored_and_not_stored(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("OTHER_SECRET", raising=False)
    p = write(tmp_path, "\n".join([
        "LIVE=1",
        "OTHER_SECRET=should-not-be-kept",
        f"POLYMARKET_US_KEY_ID={KEY}",
        f"POLYMARKET_US_SECRET_KEY={SECRET}",
        "garbage line without equals",
    ]))
    creds = load_credentials(p)
    assert "OTHER_SECRET" not in os.environ                      # nothing goes into the environment
    assert set(vars(creds)) == {"key_id", "secret_key"}
    assert "should-not-be-kept" not in repr(creds)


@pytest.mark.parametrize(
    "text",
    [
        f'POLYMARKET_US_KEY_ID="{KEY}"\nPOLYMARKET_US_SECRET_KEY=\'{SECRET}\'\n',
        f"export POLYMARKET_US_KEY_ID={KEY}\n  POLYMARKET_US_SECRET_KEY = {SECRET}  \n",
        f"# comment\n\nPOLYMARKET_US_KEY_ID={KEY}\r\nPOLYMARKET_US_SECRET_KEY={SECRET}\r\n",
    ],
)
def test_quotes_export_spaces_comments(text: str) -> None:
    creds = parse_credentials(text)
    assert creds.key_id.reveal() == KEY and creds.secret_key.reveal() == SECRET


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        (f"POLYMARKET_US_KEY_ID={KEY}\n", "POLYMARKET_US_SECRET_KEY"),                    # missing
        (f"POLYMARKET_US_SECRET_KEY={SECRET}\n", "POLYMARKET_US_KEY_ID"),
        (f"POLYMARKET_US_KEY_ID=\nPOLYMARKET_US_SECRET_KEY={SECRET}\n", "empty"),
        (f"POLYMARKET_US_KEY_ID={KEY}\nPOLYMARKET_US_KEY_ID={KEY}\nPOLYMARKET_US_SECRET_KEY={SECRET}\n", "more than once"),
        (f"POLYMARKET_US_KEY_ID {KEY}\nPOLYMARKET_US_SECRET_KEY={SECRET}\n", "no '='"),
    ],
)
def test_errors_name_variables_but_never_values(text: str, needle: str) -> None:
    with pytest.raises(CredentialsError) as caught:
        parse_credentials(text)
    msg = str(caught.value)
    assert needle in msg
    assert KEY not in msg and SECRET not in msg


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_group_or_world_readable_file_is_refused(tmp_path: Path, mode: int) -> None:
    with pytest.raises(CredentialsError) as caught:
        load_credentials(write(tmp_path, GOOD, mode=mode))
    assert "chmod 600" in str(caught.value)
    assert SECRET not in str(caught.value)


@pytest.mark.parametrize("dir_mode", [0o750, 0o755, 0o705, 0o770])
def test_open_folder_is_refused(tmp_path: Path, dir_mode: int) -> None:
    p = write(tmp_path, GOOD, dir_mode=dir_mode)
    try:
        with pytest.raises(CredentialsError) as caught:
            load_credentials(p)
        assert "chmod 700" in str(caught.value)
    finally:
        os.chmod(p.parent, 0o700)


def test_missing_file_folder_and_directory_are_refused(tmp_path: Path) -> None:
    folder = tmp_path / "pm5m-view"
    with pytest.raises(CredentialsError, match="folder not found"):
        load_credentials(folder / "credentials.env")
    folder.mkdir(mode=0o700)
    os.chmod(folder, 0o700)
    with pytest.raises(CredentialsError, match="file not found"):
        load_credentials(folder / "nope.env")
    d = folder / "dir"
    d.mkdir(mode=0o700)
    with pytest.raises(CredentialsError, match="not a regular file"):
        load_credentials(d)


def test_relative_path_is_refused() -> None:
    with pytest.raises(CredentialsError, match="absolute"):
        check_location(Path("credentials.env"))


@pytest.mark.parametrize("inside", ["credentials.env", "sub/credentials.env", ".env"])
def test_path_inside_repo_is_refused(tmp_path: Path, inside: str) -> None:
    repo = tmp_path / "repo"
    with pytest.raises(CredentialsError, match="outside the repository"):
        check_location(repo / inside, repo_dir=repo, bot_key_dir=tmp_path / "bot")


def test_real_repo_is_refused() -> None:
    # The default repo_dir is this project: a key file inside it is refused before any read.
    with pytest.raises(CredentialsError, match="outside the repository"):
        load_credentials(Path(__file__).resolve().parents[1] / "credentials.env")


def test_bots_key_folder_is_refused(tmp_path: Path) -> None:
    bot = tmp_path / ".config" / "pm5m"
    for p in (bot / "credentials.env", bot / "sub" / "x.env", bot):
        with pytest.raises(CredentialsError, match="bot's key"):
            check_location(p, repo_dir=tmp_path / "repo", bot_key_dir=bot)


def test_real_bot_key_path_is_refused_without_reading() -> None:
    # check_location is path logic only (resolve() of a missing path does not read it).
    with pytest.raises(CredentialsError, match="bot's key"):
        load_credentials(BOT_KEY_DIR / "credentials.env")


def test_sibling_folder_with_similar_name_is_allowed(tmp_path: Path) -> None:
    # "pm5m-view" starts with "pm5m" but is a different folder.
    bot = tmp_path / "pm5m"
    ok = tmp_path / "pm5m-view" / "credentials.env"
    assert check_location(ok, repo_dir=tmp_path / "repo", bot_key_dir=bot) == ok.resolve()


def test_symlink_into_bots_folder_is_refused(tmp_path: Path) -> None:
    bot = tmp_path / "pm5m"
    bot.mkdir(mode=0o700)
    target = bot / "credentials.env"
    target.write_text(GOOD, encoding="utf-8")
    os.chmod(target, 0o600)
    mine = tmp_path / "pm5m-view"
    mine.mkdir(mode=0o700)
    link = mine / "credentials.env"
    link.symlink_to(target)
    with pytest.raises(CredentialsError, match="bot's key"):
        load_credentials(link, repo_dir=tmp_path / "repo", bot_key_dir=bot)


def test_credentials_never_appear_in_repr_or_logs(tmp_path: Path, caplog) -> None:
    creds = load_credentials(write(tmp_path, GOOD))
    with caplog.at_level(logging.INFO, logger="test.creds"):
        logging.getLogger("test.creds").info("creds %s %r %s", creds, creds, creds.secret_key)
    for text in (repr(creds), str(creds), f"{creds.secret_key}", caplog.text):
        assert KEY not in text and SECRET not in text


BARE = "BareSecretOnItsOwnLine0123456789abcdefXYZ"
OTHER = "secretvalue-of-something-else-987654"


def _assert_absent(*texts: str) -> None:
    for text in texts:
        assert BARE not in text and OTHER not in text, text


@pytest.mark.parametrize("with_required", [False, True])
def test_bare_secret_and_other_variable_never_leak(tmp_path: Path, caplog, with_required: bool) -> None:
    """A lone secret (no '=') and SOMETHING_ELSE=... must never reach an exception
    message, its repr/args, log output or the repr of the loaded credentials."""
    lines = [BARE, f"SOMETHING_ELSE={OTHER}", f"  {BARE}  ", f"export {BARE}"]
    if with_required:
        lines += [f"POLYMARKET_US_KEY_ID={KEY}", f"POLYMARKET_US_SECRET_KEY={SECRET}"]
    p = write(tmp_path, "\n".join(lines) + "\n")
    log = logging.getLogger("test.bare")
    with caplog.at_level(logging.DEBUG):
        if with_required:
            creds = load_credentials(p)
            log.info("loaded %s %r", creds, creds)
            _assert_absent(repr(creds), str(creds), repr(vars(creds)))
            assert set(vars(creds)) == {"key_id", "secret_key"}
        else:
            with pytest.raises(CredentialsError) as caught:
                load_credentials(p)
            err = caught.value
            _assert_absent(str(err), repr(err), repr(err.args), str(err.__context__), str(err.__cause__))
            try:
                raise err
            except CredentialsError:
                log.exception("credentials failed")               # traceback goes through caplog
            assert "missing" in str(err)
    _assert_absent(caplog.text)


def test_secret_scrub_masks_without_revealing() -> None:
    s = Secret(SECRET)
    assert s.scrub(f"header {SECRET} end") == "header *** end"
    assert repr(s) == str(s) == f"{s}" == "Secret('***')"


def test_secret_cannot_be_pickled() -> None:
    import pickle

    with pytest.raises(TypeError):
        pickle.dumps(Secret(SECRET))
