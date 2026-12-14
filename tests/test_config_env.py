"""Tests for AI_* environment variable configuration and OpenAI-compatible resolution."""

from desktop_agent.config import load_config


def test_ai_env_overrides(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "AI_PROVIDER=OpenAI",
                "AI_BASE_URL=https://bedrock-mantle.us-east-1.api.aws/v1",
                "AI_API_KEY=test-secret-key",
                "AI_MODEL=openai.gpt-oss-120b",
                "ASPNETCORE_ENVIRONMENT=Production",
            ]
        ),
        encoding="utf-8",
    )
    # Clear any ambient env vars first so load_dotenv reads tmp .env cleanly
    for k in ("AI_PROVIDER", "AI_BASE_URL", "AI_API_KEY", "AI_MODEL"):
        monkeypatch.delenv(k, raising=False)

    cfg = load_config(config_path=tmp_path / "missing.yaml", env_path=env_file)
    assert cfg.llm.provider == "openai"
    assert cfg.llm.model == "openai.gpt-oss-120b"
    assert cfg.resolve_base_url() == "https://bedrock-mantle.us-east-1.api.aws/v1"
    assert cfg.resolve_api_key() == "test-secret-key"
