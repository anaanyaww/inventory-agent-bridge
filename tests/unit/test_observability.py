import json
import logging

import pytest

from inventory_agent_bridge.observability import JsonFormatter, configure_logging, redact

FAKE_ZOHO_TOKEN = "1000." + "a" * 32 + "." + "b" * 32


@pytest.mark.parametrize(
    "text",
    [
        f"token is {FAKE_ZOHO_TOKEN}",
        "Authorization: Zoho-oauthtoken abc.def.ghi",
        "client_secret=supersecret&grant_type=x",
        '{"refresh_token": "r-123"}',
        "code=the-auth-code&state=x",
        "key gsk_" + "x" * 30,
    ],
)
def test_redact_removes_secrets(text: str) -> None:
    out = redact(text)
    for secret in (FAKE_ZOHO_TOKEN, "abc.def.ghi", "supersecret", "r-123", "the-auth-code"):
        assert secret not in out
    assert "gsk_" + "x" * 30 not in out
    assert "[REDACTED]" in out


def test_json_formatter_redacts_extras_and_message() -> None:
    record = logging.makeLogRecord(
        {
            "name": "t",
            "levelno": logging.INFO,
            "levelname": "INFO",
            "msg": "refreshed with refresh_token=r-9",
            "access_token": "a-9",
            "tool": "list_items",
            "headers": {"Authorization": "Zoho-oauthtoken z"},
        }
    )
    entry = json.loads(JsonFormatter().format(record))
    assert entry["event"] == "refreshed with refresh_token=[REDACTED]"
    assert entry["access_token"] == "[REDACTED]"
    assert entry["headers"] == {"Authorization": "[REDACTED]"}
    assert entry["tool"] == "list_items"
    assert entry["level"] == "info"


def test_logs_go_to_stderr_not_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    logging.getLogger("x").info("hello", extra={"tool": "t"})
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err.strip())["event"] == "hello"


def test_exception_info_is_redacted() -> None:
    try:
        raise ValueError("bad client_secret=s3cr3t")
    except ValueError:
        record = logging.makeLogRecord({"msg": "failed", "levelname": "ERROR"})
        import sys

        record.exc_info = sys.exc_info()
    entry = json.loads(JsonFormatter().format(record))
    assert entry["error_type"] == "ValueError"
    assert "s3cr3t" not in entry["error"]
