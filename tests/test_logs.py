"""Secret scrubbing in logs (CLAUDE.md hard rule 2, plan Revision 6).

- The scrubbing formatter is installed BEFORE config.yaml or the key is loaded.
- Once the key is loaded, every log line (tracebacks and chained exceptions included)
  comes out with the key id, the secret and handshake signatures masked.

The key loader is replaced by a fake: no test reads the real credentials file.
"""

from __future__ import annotations

import base64
import io
import logging

import pytest
from nacl.signing import SigningKey

from view.credentials import ApiCredentials, Secret
from view.exchange import MarketDataConnector
from view.logs import RedactingFormatter

FAKE_KEY_ID = "11111111-2222-3333-4444-555555555555"
FAKE_SECRET = base64.b64encode(bytes(SigningKey.generate())).decode()     # test-only key pair


def fake_creds() -> ApiCredentials:
    return ApiCredentials(key_id=Secret(FAKE_KEY_ID), secret_key=Secret(FAKE_SECRET))


@pytest.fixture
def restore_root_logging():
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    yield
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in saved[0]:
        root.addHandler(h)
    root.setLevel(saved[1])


def root_formatter():
    handlers = logging.getLogger().handlers
    return handlers[0].formatter if handlers else None


def test_logged_traceback_contains_no_secrets() -> None:
    """Moved here from Step 2: a chained exception logged with its traceback, carrying the
    key, the secret, the headers dict and a real signature, is fully scrubbed."""
    conn = MarketDataConnector(fake_creds(), url="ws://127.0.0.1:9/v1/ws/markets")
    headers = conn._handshake_headers()                        # a real signature to leak
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    fmt = RedactingFormatter()
    fmt.redactors.append(conn.redact)
    handler.setFormatter(fmt)
    logger = logging.getLogger("test.leak")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        try:
            try:
                raise RuntimeError(f"inner {headers}")
            except RuntimeError as inner:
                raise ValueError(f"key={FAKE_KEY_ID} secret={FAKE_SECRET}") from inner
        except ValueError:
            logger.exception("handshake failed: %s", headers["X-PM-Signature"])
    finally:
        logger.removeHandler(handler)
    out = stream.getvalue()
    assert "Traceback" in out and "inner" in out              # the traceback really was logged
    for secret in (FAKE_KEY_ID, FAKE_SECRET, headers["X-PM-Signature"]):
        assert secret not in out


def test_formatter_is_installed_before_config_is_loaded(monkeypatch, restore_root_logging) -> None:
    import view.__main__ as main_mod
    import view.config

    seen = {}

    def fake_load_config(*a, **k):
        seen["formatter"] = root_formatter()
        raise view.config.ConfigError("stop here")

    monkeypatch.setattr(view.config, "load_config", fake_load_config)
    assert main_mod.main([]) == 2
    assert isinstance(seen["formatter"], RedactingFormatter)


def test_key_is_scrubbed_from_every_log_line_once_loaded(monkeypatch, capsys, restore_root_logging) -> None:
    """main() end to end with a fake key, stopped at the port: the formatter was already in
    place when the key was read, and afterwards no log line can show the key or secret."""
    import view.__main__ as main_mod
    import view.credentials
    import view.server

    seen = {}

    def fake_load_credentials(*a, **k):
        seen["formatter"] = root_formatter()
        seen["redactors_before"] = len(seen["formatter"].redactors)
        return fake_creds()

    async def port_taken(self):
        raise OSError(48, "Address already in use")

    monkeypatch.setattr(view.credentials, "load_credentials", fake_load_credentials)
    monkeypatch.setattr(view.server.PageServer, "start", port_taken)
    assert main_mod.main(["--port", "9999"]) == 2
    assert isinstance(seen["formatter"], RedactingFormatter) and seen["redactors_before"] == 0
    assert len(root_formatter().redactors) == 1               # the key's scrubber, attached at load

    log = logging.getLogger("view.test")
    log.error("key %s secret %s header X-PM-Signature: abc==", FAKE_KEY_ID, FAKE_SECRET)
    try:
        raise RuntimeError(f"boom {FAKE_SECRET}")
    except RuntimeError:
        log.exception("with traceback")
    err = capsys.readouterr().err
    assert "cannot listen on 127.0.0.1:9999" in err            # the run really got that far
    assert "***" in err and "Traceback" in err
    assert FAKE_KEY_ID not in err and FAKE_SECRET not in err and "abc==" not in err


def test_missing_key_file_is_a_clear_error_without_values(monkeypatch, capsys, restore_root_logging) -> None:
    import view.__main__ as main_mod
    import view.credentials

    def missing(*a, **k):
        raise view.credentials.CredentialsError("credentials file not found: /x/credentials.env")

    monkeypatch.setattr(view.credentials, "load_credentials", missing)
    assert main_mod.main([]) == 2
    err = capsys.readouterr().err
    assert "API key: credentials file not found" in err and "chmod 600" in err


def test_noisy_libraries_cannot_log_handshake_headers(restore_root_logging) -> None:
    from view.logs import setup_logging

    setup_logging()
    for name in ("websockets", "httpx", "httpcore"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


def test_snapshot_sent_to_the_browser_never_contains_the_key(cfg) -> None:
    """An App built with a REAL connector holding a (fake) key: the JSON for the page has no
    trace of it. The default book and spot feeds are built but never run (no network)."""
    import json

    from tests.conftest import FakeClient
    from view.app import App
    from view.exchange import PolymarketReader

    class Quiet:
        def level_alert(self, ev): pass
        def clock_alert(self, ev): pass

    conn = MarketDataConnector(fake_creds())
    sig = conn._handshake_headers()["X-PM-Signature"]
    app = App(cfg, reader=PolymarketReader(0.001, timeout_s=5, client=FakeClient()), notifier=Quiet(),
              connector=conn)
    app.tick()
    text = json.dumps(app.snapshot_data)
    for secret in (FAKE_KEY_ID, FAKE_SECRET, sig):
        assert secret not in text
