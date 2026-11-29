"""Agent registration inherits the deployment environment unless one is explicit."""

from __future__ import annotations

from agentfox.core.config import reset_settings_cache
from agentfox.platform.registry.service import register_agent


def test_registration_without_an_environment_uses_the_configured_one(session, monkeypatch):
    monkeypatch.setenv("AGENTFOX_ENVIRONMENT", "staging")
    reset_settings_cache()

    agent = register_agent(session, "staging-bot")

    assert agent.environment == "staging"


def test_registration_with_an_explicit_environment_keeps_it(session, monkeypatch):
    monkeypatch.setenv("AGENTFOX_ENVIRONMENT", "staging")
    reset_settings_cache()

    agent = register_agent(session, "production-bot", environment="production")

    assert agent.environment == "production"


def test_reregistration_without_an_environment_preserves_the_existing_one(session, monkeypatch):
    monkeypatch.setenv("AGENTFOX_ENVIRONMENT", "staging")
    reset_settings_cache()

    register_agent(session, "production-bot", environment="production")
    agent = register_agent(session, "production-bot")

    assert agent.environment == "production"
