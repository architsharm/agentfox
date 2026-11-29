"""An agent's Settings say where its traffic comes from, not only where it was registered.

`agentfox init` registers a new agent as development; `auto()` reports its calls as
production. The agent's page said "Environment development" for an agent whose every
run was production.
"""

from __future__ import annotations

from sqlalchemy import select

from agentfox.core.db import session_scope
from agentfox.core.models import User
from agentfox.core.tenancy import system_scope
from agentfox.platform.identity.operators import issue_token
from tests.conftest import as_user

ADMIN = as_user("admin@example.com")
SLUG = "env-bot"


def _bearer(email: str = "admin@example.com") -> dict[str, str]:
    with system_scope("test setup"), session_scope() as session:
        user = session.scalars(select(User).where(User.email == email)).one()
        _record, raw = issue_token(session, user)
    return {"Authorization": f"Bearer {raw}"}


def test_agent_carries_the_environment_its_latest_traffic_came_from(client):
    r = client.post("/api/agents", json={"slug": SLUG, "environment": "development"}, headers=ADMIN)
    assert r.status_code == 201, r.text
    before = client.get(f"/api/agents/{SLUG}", headers=ADMIN).json()
    assert before["environment"] == "development"
    assert before["traffic_environment"] is None  # no traffic yet: nothing to say

    client.post("/v1/guard/input", json={"agent": SLUG, "content": "hello"})
    after = client.get(f"/api/agents/{SLUG}", headers=ADMIN).json()
    # What discovery stored is unchanged; the traffic's environment is beside it.
    assert after["environment"] == "development"
    assert after["traffic_environment"] == "production"
    # The agent's page reads it from its posture.
    posture = client.get(f"/api/agents/{SLUG}/posture", headers=ADMIN).json()
    assert posture["agent"]["traffic_environment"] == "production"

    client.post(
        "/v1/guard/input", json={"agent": SLUG, "content": "again", "environment": "staging"}
    )
    latest = client.get(f"/api/agents/{SLUG}", headers=ADMIN).json()
    assert latest["traffic_environment"] == "staging"


def test_create_agent_without_an_environment_uses_the_gateways(client, monkeypatch):
    from agentfox.core.config import reset_settings_cache

    monkeypatch.setenv("AGENTFOX_ENVIRONMENT", "staging")
    reset_settings_cache()

    r = client.post("/api/agents", json={"slug": "gateway-env-bot"}, headers=_bearer())

    assert r.status_code == 201, r.text
    assert r.json()["environment"] == "staging"


def test_create_agent_with_an_explicit_environment_keeps_it(client, monkeypatch):
    from agentfox.core.config import reset_settings_cache

    monkeypatch.setenv("AGENTFOX_ENVIRONMENT", "staging")
    reset_settings_cache()

    r = client.post(
        "/api/agents",
        json={"slug": "gateway-prod-bot", "environment": "production"},
        headers=_bearer(),
    )

    assert r.status_code == 201, r.text
    assert r.json()["environment"] == "production"
