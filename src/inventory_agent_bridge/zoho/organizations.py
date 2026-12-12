"""Organization discovery (GET /organizations), used right after login."""

from __future__ import annotations

from dataclasses import dataclass

from inventory_agent_bridge.zoho.client import ZohoClient


@dataclass(frozen=True, slots=True)
class Organization:
    organization_id: str
    name: str
    is_default: bool
    currency_code: str | None
    time_zone: str | None


async def list_organizations(client: ZohoClient) -> list[Organization]:
    payload = await client.get("/organizations")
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
