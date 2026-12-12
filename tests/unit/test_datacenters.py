import pytest

from inventory_agent_bridge.auth.datacenters import (
    DATACENTERS,
    detect_datacenter,
    get_datacenter,
    is_trusted_api_domain,
)
from inventory_agent_bridge.config import ConfigError


def test_india_hosts() -> None:
    dc = get_datacenter("in")
    assert dc.accounts_url == "https://accounts.zoho.in"
    assert dc.inventory_base_url() == "https://www.zohoapis.in/inventory/v1"
    assert dc.api_host_suffix == "zohoapis.in"


def test_unknown_dc_names_valid_options() -> None:
    with pytest.raises(ConfigError, match="Use one of"):
        get_datacenter("mars")


@pytest.mark.parametrize(
    ("location", "server", "expected"),
    [
        ("in", None, "in"),
        ("us", None, "com"),
        (None, "https://accounts.zoho.eu", "eu"),
        ("in", "https://accounts.zoho.com", "com"),  # accounts-server wins
        ("xx", None, None),
        (None, None, None),
    ],
)
def test_detect_datacenter(location: str | None, server: str | None, expected: str | None) -> None:
    dc = detect_datacenter(location, server)
    assert (dc.code if dc else None) == expected


@pytest.mark.parametrize(
    ("domain", "trusted"),
    [
        ("https://www.zohoapis.in", True),
        ("https://zohoapis.in", True),
        ("http://www.zohoapis.in", False),
        ("https://www.zohoapis.com", False),
        ("https://zohoapis.in.evil.example", False),
        ("https://evilzohoapis.in", False),
    ],
)
def test_trusted_api_domain(domain: str, trusted: bool) -> None:
    assert is_trusted_api_domain(domain, DATACENTERS["in"]) is trusted
