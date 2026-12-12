"""Zoho data centers.

Each Zoho DC holds only the data of orgs registered there, and OAuth clients, tokens and API
calls must all use the same DC. Using `.com` hosts for an India org fails with `invalid_client`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from inventory_agent_bridge.config import ConfigError


@dataclass(frozen=True, slots=True)
class DataCenter:
    code: str
    accounts_url: str
    api_domain: str

    @property
    def api_host_suffix(self) -> str:
        """`zohoapis.in` for India: every trusted API host must end with this."""
        host = urlsplit(self.api_domain).hostname or ""
        return host.removeprefix("www.")

    def inventory_base_url(self, api_domain: str | None = None) -> str:
        return f"{(api_domain or self.api_domain).rstrip('/')}/inventory/v1"


DATACENTERS: Final[dict[str, DataCenter]] = {
    "in": DataCenter("in", "https://accounts.zoho.in", "https://www.zohoapis.in"),
    "com": DataCenter("com", "https://accounts.zoho.com", "https://www.zohoapis.com"),
    "eu": DataCenter("eu", "https://accounts.zoho.eu", "https://www.zohoapis.eu"),
    "com.au": DataCenter("com.au", "https://accounts.zoho.com.au", "https://www.zohoapis.com.au"),
    "jp": DataCenter("jp", "https://accounts.zoho.jp", "https://www.zohoapis.jp"),
    "ca": DataCenter("ca", "https://accounts.zohocloud.ca", "https://www.zohoapis.ca"),
    "sa": DataCenter("sa", "https://accounts.zoho.sa", "https://www.zohoapis.sa"),
    "com.cn": DataCenter("com.cn", "https://accounts.zoho.com.cn", "https://www.zohoapis.com.cn"),
}

# `location` values Zoho appends to the OAuth redirect.
_LOCATION_TO_DC: Final[dict[str, str]] = {
    "in": "in",
    "us": "com",
    "eu": "eu",
    "au": "com.au",
    "jp": "jp",
    "ca": "ca",
    "sa": "sa",
    "cn": "com.cn",
}


def get_datacenter(code: str) -> DataCenter:
    try:
        return DATACENTERS[code]
    except KeyError:
        valid = ", ".join(DATACENTERS)
        raise ConfigError(f"Unknown ZOHO_DC={code!r}. Use one of: {valid}.") from None


def detect_datacenter(location: str | None, accounts_server: str | None) -> DataCenter | None:
    """Work out which DC the user's org lives in from the OAuth callback params."""
    if accounts_server:
        wanted = accounts_server.rstrip("/").lower()
        for dc in DATACENTERS.values():
            if dc.accounts_url == wanted:
                return dc
    if location and (code := _LOCATION_TO_DC.get(location.lower())):
        return DATACENTERS[code]
    return None


def is_trusted_api_domain(api_domain: str, dc: DataCenter) -> bool:
    """Only send tokens to https hosts under the configured DC's zohoapis domain."""
    parts = urlsplit(api_domain)
    host = (parts.hostname or "").lower()
    suffix = dc.api_host_suffix
    return parts.scheme == "https" and (host == suffix or host.endswith("." + suffix))
