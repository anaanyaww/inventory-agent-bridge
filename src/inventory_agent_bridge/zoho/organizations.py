"""Organization discovery (GET /organizations), used right after login.

P1 keeps this call minimal; from P2 on it goes through the rate governor like every other call.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from inventory_agent_bridge.auth.datacenters import get_datacenter
from inventory_agent_bridge.auth.manager import TokenManager


class ZohoApiError(Exception):
    def __init__(self, status: int, code: int | None, message: str) -> None:
        self.status = status
        self.code = code
        super().__init__(f"Zoho API error (HTTP {status}, code {code}): {message}")


@dataclass(frozen=True, slots=True)
class Organization:
    organization_id: str
    name: str
    is_default: bool
    currency_code: str | None
    time_zone: str | None


async def list_organizations(http: httpx.AsyncClient, tokens: TokenManager) -> list[Organization]:
    current = await tokens.current()
    url = get_datacenter(current.dc).inventory_base_url(current.api_domain) + "/organizations"
    for attempt in range(2):
        access = current.access_token.get_secret_value()
        response = await http.get(url, headers={"Authorization": f"Zoho-oauthtoken {access}"})
        if response.status_code == httpx.codes.UNAUTHORIZED and attempt == 0:
            current = await tokens.after_unauthorized(access)
            continue
        break
    payload: dict[str, Any] = response.json() if response.content else {}
    if response.status_code != httpx.codes.OK or payload.get("code") != 0:
        raise ZohoApiError(
            response.status_code, payload.get("code"), str(payload.get("message", ""))
        )
    return [
        Organization(
            organization_id=str(org["organization_id"]),
            name=str(org.get("name", "")),
            is_default=bool(org.get("is_default_org", False)),
            currency_code=org.get("currency_code"),
            time_zone=org.get("time_zone"),
        )
        for org in payload.get("organizations", [])
    ]
