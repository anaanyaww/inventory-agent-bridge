from pathlib import Path

import pytest

from inventory_agent_bridge import __version__
from inventory_agent_bridge.cli import main


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_auth_scopes_needs_no_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["auth", "scopes", "--profile", "runtime"]) == 0
    out = capsys.readouterr().out
    assert "ZohoInventory.items.READ" in out
    assert "salesorders.CREATE" not in out


def test_missing_client_config_is_a_clean_error(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("IAB_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.delenv("ZOHO_CLIENT_ID", raising=False)
    monkeypatch.delenv("ZOHO_CLIENT_SECRET", raising=False)
    assert main(["auth", "status"]) == 1
    assert "Set ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET" in capsys.readouterr().err


def test_no_command_prints_help_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout is reserved for the MCP stdio channel
    assert "usage: iab" in captured.err
