"""Fixtures are recorded from a live org: make sure nothing real ever slips into the repo."""

from __future__ import annotations

import json
import re
import runpy
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = sorted((ROOT / "tests" / "fixtures").glob("*.json"))
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PERSON_KEY = re.compile(r"(_by$|_by_(name|id)$|approver|submitter|salesperson|owner)", re.I)

sanitize = runpy.run_path(str(ROOT / "scripts" / "probe_api.py"))["sanitize"]


def walk(value: Any, key: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, dict):
        for k, v in value.items():
            yield from walk(v, k)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v, key)
    else:
        yield key, value


def test_fixtures_exist() -> None:
    assert len(FIXTURES) >= 6


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.name)
def test_fixture_has_only_fictional_people(path: Path) -> None:
    for key, value in walk(json.loads(path.read_text())):
        if not isinstance(value, str) or not value:
            continue
        for email in EMAIL.findall(value):
            assert email.endswith("@example.com"), f"{path.name}:{key} has a non-fictional email"
        if PERSON_KEY.search(key) and "email" not in key and "url" not in key:
            assert value in {"Demo User", "100000001"}, f"{path.name}:{key} not scrubbed"
        if key == "organization_id":
            assert value == "900000001"


def test_sanitize_rules() -> None:
    raw = {
        "organization_id": "123456",
        "note": "org 123456 by someone@company.in",
        "created_by_name": "Real Person",
        "created_by_id": "777",
        "commented_by": "Real Person",
        "created_by_email": "real@company.in",
        "due_by_days": "5",
        "email": "aarav.mehta@example.com",
        "salesperson_name": "Seller",
        "nested": [{"last_modified_by_id": "888"}],
    }
    out = sanitize(raw, "123456")
    assert out == {
        "organization_id": "900000001",
        "note": "org 900000001 by owner@example.com",
        "created_by_name": "Demo User",
        "created_by_id": "100000001",
        "commented_by": "Demo User",
        "created_by_email": "owner@example.com",
        "due_by_days": "5",
        "email": "aarav.mehta@example.com",
        "salesperson_name": "Demo User",
        "nested": [{"last_modified_by_id": "100000001"}],
    }
