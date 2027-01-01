from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
import republic
from pydantic import ValidationError

from bub.builtin.settings import DEFAULT_MODEL, AgentSettings, load_settings
from bub.builtin.spill import SpillSettings
from bub.configure import ensure_config
from bub.core.store import AsyncTapeStoreAdapter, InMemoryTapeStore
from bub.core.tape import Tape, TapeContext
from bub.prompt import to_content
from tests.model_fakes import ProviderService, StepRunner, chat_events, sse


def _settings_with_env(env: dict[str, str]) -> AgentSettings:
    with patch.dict("os.environ", env, clear=True):
        return AgentSettings()


@pytest.mark.parametrize("prefix", ["", "! a"])
def test_command_prefix_rejects_empty_or_whitespace(prefix: str) -> None:
    with pytest.raises(ValidationError, match="command_prefix"):
        _settings_with_env({"BUB_COMMAND_PREFIX": prefix})


def test_bash_timeout_setting_default_override_and_validation() -> None:
    assert _settings_with_env({}).bash_timeout_seconds == 120
    assert _settings_with_env({"BUB_BASH_TIMEOUT_SECONDS": "45"}).bash_timeout_seconds == 45
    with pytest.raises(ValidationError, match="bash_timeout_seconds"):
        _settings_with_env({"BUB_BASH_TIMEOUT_SECONDS": "0"})


def test_settings_single_api_key_and_base() -> None:
    settings = _settings_with_env({"BUB_API_KEY": "sk-test", "BUB_API_BASE": "https://api.example.com"})

    assert isinstance(settings.api_key, str)
    assert isinstance(settings.api_base, str)


def test_settings_per_provider_keys() -> None:
    settings = _settings_with_env({
        "BUB_OPENAI_API_KEY": "sk-openai",
        "BUB_OPENAI_API_BASE": "https://api.openai.com",
        "BUB_ANTHROPIC_API_KEY": "sk-anthropic",
    })

    assert isinstance(settings.api_key, dict)
    assert settings.api_key["openai"] == "sk-openai"
    assert settings.api_key["anthropic"] == "sk-anthropic"
    assert isinstance(settings.api_base, dict)
    assert settings.api_base["openai"] == "https://api.openai.com"


def test_settings_no_keys_return_none() -> None:
    settings = _settings_with_env({})

    assert settings.api_key is None
    assert settings.api_base is None
    assert settings.client_args == {}
    assert settings.completion_args == {}


def test_settings_provider_names_are_lowercased() -> None:
    settings = _settings_with_env({"BUB_OPENROUTER_API_KEY": "sk-or"})

    assert isinstance(settings.api_key, dict)
    assert "openrouter" in settings.api_key


def test_settings_mixed_single_key_with_per_provider_base() -> None:
    settings = _settings_with_env({
        "BUB_API_KEY": "sk-global",
        "BUB_OPENAI_API_BASE": "https://api.openai.com",
    })

    assert settings.api_key == "sk-global"
    assert isinstance(settings.api_base, dict)
    assert settings.api_base["openai"] == "https://api.openai.com"


def test_settings_load_values_from_yaml(load_config) -> None:
    with patch.dict(os.environ, {}, clear=True):
        load_config(
            """
model: openai:gpt-5
fallback_models:
  - openai:gpt-4o-mini
max_steps: 77
bash_timeout_seconds: 180
api_key:
  openai: sk-yaml
api_base:
  openai: https://api.openai.com
client_args:
  headers:
    HTTP-Referer: https://openclaw.ai
    X-Title: OpenClaw
completion_args:
  reasoning_effort: high
""".strip(),
        )

        settings = load_settings()

    assert settings.model == "openai:gpt-5"
    assert settings.fallback_models == ["openai:gpt-4o-mini"]
    assert settings.max_steps == 77
    assert settings.bash_timeout_seconds == 180
    assert settings.api_key == {"openai": "sk-yaml"}
    assert settings.api_base == {"openai": "https://api.openai.com"}
    assert settings.client_args == {
        "headers": {"HTTP-Referer": "https://openclaw.ai", "X-Title": "OpenClaw"},
    }
    assert settings.completion_args == {"reasoning_effort": "high"}


def test_env_settings_override_yaml(load_config) -> None:
    config = """
model: openai:gpt-5
api_key: sk-yaml
max_steps: 77
client_args:
  headers:
    HTTP-Referer: https://yaml.example
    X-Title: YAML App
""".strip()

    with patch.dict(
        "os.environ",
        {
            "BUB_MODEL": "anthropic:claude-3-7-sonnet",
            "BUB_API_KEY": "sk-env",
            "BUB_CLIENT_ARGS": '{"headers":{"HTTP-Referer":"https://env.example","X-Title":"Env App"}}',
            "BUB_COMPLETION_ARGS": '{"reasoning_effort":"medium"}',
            "BUB_MAX_STEPS": "12",
        },
        clear=True,
    ):
        load_config(config)
        settings = load_settings()

    assert settings.model == "anthropic:claude-3-7-sonnet"
    assert settings.api_key == "sk-env"
    assert settings.max_steps == 12
    assert settings.client_args == {
        "headers": {"HTTP-Referer": "https://env.example", "X-Title": "Env App"},
    }
    assert settings.completion_args == {"reasoning_effort": "medium"}


def test_settings_client_args_can_be_disabled() -> None:
    settings = _settings_with_env({"BUB_CLIENT_ARGS": "null", "BUB_COMPLETION_ARGS": "null"})

    assert settings.client_args == {}
    assert settings.completion_args == {}


def test_spill_sidecar_settings_can_be_configured_or_disabled() -> None:
    with patch.dict("os.environ", {"BUB_SPILL_THRESHOLD": "64"}, clear=True):
        assert SpillSettings().threshold == 64
    with patch.dict("os.environ", {"BUB_SPILL_THRESHOLD": "0"}, clear=True):
        assert SpillSettings().threshold == 0


def test_spill_sidecar_settings_load_from_the_plugin_section(load_config) -> None:
    load_config("spill:\n  threshold: 64")

    assert ensure_config(SpillSettings).threshold == 64


def test_load_settings_returns_defaults_without_loaded_config() -> None:
    with patch.dict(os.environ, {}, clear=True):
        settings = load_settings()

    assert settings.model == DEFAULT_MODEL
    assert settings.max_steps == AgentSettings.model_fields["max_steps"].default


def test_load_settings_returns_loaded_config(load_config) -> None:
    with patch.dict(os.environ, {}, clear=True):
        load_config(
            """
model: openrouter:openrouter/free
""".strip(),
        )

        settings = load_settings()

    assert settings.model == "openrouter:openrouter/free"


async def _run(settings: AgentSettings, tmp_path: Path) -> str:
    tape = Tape(AsyncTapeStoreAdapter(InMemoryTapeStore()), TapeContext(anchor=None)).scoped("settings")
    events = [
        event
        async for event in StepRunner(settings).run(
            tape=tape, model=settings.model, tools=[], system_prompt=None, prompt=to_content("Hello")
        )
    ]
    assert events[-1].data["ok"]
    return events[-1].data["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "acme"])
async def test_client_options_resolve_provider_names(
    provider: str, tmp_path: Path, provider_transport: ProviderService
) -> None:
    provider_transport.reply_chat()
    env = {
        f"BUB_{provider.upper()}_API_KEY": "environment-key",
        f"BUB_{provider.upper()}_API_BASE": "https://example.test/v1",
        "BUB_CLIENT_ARGS": '{"api_key": "ignored-key", "api_base": "https://ignored.test", "api_format": "chat"}',
    }
    if provider == "acme":
        env["BUB_PROVIDERS"] = '{"acme": {"type": "openai"}}'
    settings = _settings_with_env(env)
    settings.model = f"{provider}:model"
    assert await _run(settings, tmp_path) == "done"
    assert provider_transport.requests[0].url.host == "example.test"
    assert provider_transport.requests[0].headers["authorization"] == "Bearer environment-key"


@pytest.mark.asyncio
async def test_provider_headers_are_scoped_and_override_global_headers(
    load_config, tmp_path: Path, provider_transport: ProviderService
) -> None:
    load_config(
        """
api_key:
  openrouter: sk-openrouter
  openai: sk-openai
  other: sk-other
client_args:
  api_format: chat
  headers:
    user-agent: GlobalAgent
    X-Shared: global
    X-Common: kept
providers:
  openrouter:
    type: openrouter
    headers:
      HTTP-Referer: https://example.com
      X-OpenRouter-Title: Example App
      x-shared: scoped
      USER-AGENT: ScopedAgent
  other:
    type: openrouter
""".strip(),
    )
    settings = load_settings()
    for provider in ("openrouter", "openai", "other"):
        provider_transport.reply_chat()
        settings.model = f"{provider}:model"
        assert await _run(settings, tmp_path) == "done"

    attributed, *unrelated = (request.headers for request in provider_transport.requests)
    assert attributed["http-referer"] == "https://example.com"
    assert attributed["x-openrouter-title"] == "Example App"
    assert attributed.get_list("x-shared") == ["scoped"]
    assert attributed.get_list("user-agent") == ["ScopedAgent"]
    assert attributed["x-common"] == "kept"
    assert attributed["authorization"] == "Bearer sk-openrouter"
    for headers in unrelated:
        assert "http-referer" not in headers
        assert "x-openrouter-title" not in headers
        assert headers.get_list("x-shared") == ["global"]
        assert headers.get_list("user-agent") == ["GlobalAgent"]
        assert headers["x-common"] == "kept"


@pytest.mark.asyncio
async def test_provider_completion_args_are_scoped_and_override_global_args(
    load_config, tmp_path: Path, provider_transport: ProviderService
) -> None:
    load_config("""
api_key: sk-test
client_args:
  api_format: chat
completion_args:
  temperature: 0.2
  extra_body:
    metadata:
      source: global
      common: kept
providers:
  proxy:
    type: openai
    completion_args:
      temperature: 0.6
      extra_body:
        service_tier: ultrafast
        metadata:
          source: proxy
          scoped: kept
  other:
    type: openai
""")
    settings = load_settings()
    for provider in ("proxy", "openrouter", "other"):
        provider_transport.reply_chat()
        settings.model = f"{provider}:model"
        assert await _run(settings, tmp_path) == "done"

    scoped, unrelated, other_alias = [provider_transport.body(index) for index in range(3)]
    assert scoped["temperature"] == 0.6
    assert scoped["service_tier"] == "ultrafast"
    assert scoped["metadata"] == {"source": "proxy", "common": "kept", "scoped": "kept"}
    for body in (unrelated, other_alias):
        assert body["temperature"] == 0.2
        assert "service_tier" not in body
        assert body["metadata"] == {"source": "global", "common": "kept"}


@pytest.mark.asyncio
async def test_provider_completion_args_do_not_leak_to_fallback(
    tmp_path: Path, provider_transport: ProviderService
) -> None:
    provider_transport.reply(httpx2.Response(503, json={"error": {"message": "unavailable"}}))
    provider_transport.reply(
        sse([
            {"type": "message_start", "message": {"id": "test", "usage": {}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done"}},
            {"type": "message_stop"},
        ])
    )
    settings = AgentSettings(
        model="proxy:primary",
        fallback_models=["backup:secondary"],
        api_key="sk-test",
        client_args={"max_retries": 0},
        completion_args={"temperature": 0.2, "extra_body": {"metadata": {"user_id": "test"}}},
        providers={
            "proxy": {"type": "openai", "completion_args": {"extra_body": {"service_tier": "ultrafast"}}},
            "backup": {"type": "anthropic", "completion_args": {"extra_body": {"cache_control": {"ttl": "5m"}}}},
        },
    )
    assert await _run(settings, tmp_path) == "done"
    primary, fallback = [provider_transport.body(index) for index in range(2)]
    assert primary["model"] == "primary"
    assert primary["service_tier"] == "ultrafast"
    assert fallback["model"] == "secondary"
    assert "service_tier" not in fallback
    assert fallback["temperature"] == 0.2
    assert fallback["metadata"] == {"user_id": "test"}
    assert fallback["cache_control"] == {"type": "ephemeral", "ttl": "5m"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("override", "expected"), [(None, "medium"), ("high", "high")])
async def test_explicit_completion_options_override_provider_defaults(
    provider_transport: ProviderService, override: str | None, expected: str
) -> None:
    provider_transport.reply_chat()
    settings = AgentSettings(
        model="proxy:gpt-5",
        api_key="sk-test",
        client_args={"api_format": "chat"},
        completion_args={"reasoning_effort": "low", "extra_body": {"metadata": {"common": "kept"}}},
        providers={
            "proxy": {
                "type": "openai",
                "completion_args": {
                    "reasoning_effort": "medium",
                    "tools": [republic.Tool("ignored")],
                    "max_tokens": 1,
                    "extra_body": {"metadata": {"source": "proxy"}},
                },
            },
        },
    )
    model = settings.chat_model(reasoning_effort=override)
    async with model.open_stream(
        [republic.user("Hello")],
        spec=model.spec,
        options={"max_tokens": 80, "tools": [], "extra_body": {"metadata": {"source": "call"}}},
    ) as (_, stream):
        async for _ in stream:
            pass
        assert stream.text == "done"

    body = provider_transport.body()
    assert body["reasoning_effort"] == expected
    assert body["max_completion_tokens"] == 80
    assert body["stream"] is True
    assert "tools" not in body
    assert body["metadata"] == {"common": "kept", "source": "call"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,header", [("google", "x-goog-api-key"), ("azure-openai", "api-key"), ("openrouter", "authorization")]
)
@pytest.mark.parametrize("explicit_key", [False, True])
async def test_provider_requests_use_environment_or_explicit_credentials(
    provider: str, header: str, explicit_key: bool, tmp_path: Path, provider_service: ProviderService
) -> None:
    prefix = provider.upper().replace("-", "_")
    provider_service.reply(
        sse(
            [{"candidates": [{"content": {"parts": [{"text": "done"}]}, "finishReason": "STOP"}]}]
            if provider == "google"
            else chat_events()
        )
    )
    with patch.dict(
        os.environ,
        {f"{prefix}_API_KEY": "environment-key", f"{prefix}_API_BASE": "https://provider.test/v1"},
        clear=True,
    ):
        async with provider_service.client() as client:
            settings = AgentSettings(
                model=f"{provider}:model:variant",
                api_key={provider: "explicit-key"} if explicit_key else None,
                client_args={"http_client": client, "api_format": "gemini" if provider == "google" else "chat"},
            )
            assert await _run(settings, tmp_path) == "done"
    request = provider_service.requests[0]
    key = "explicit-key" if explicit_key else "environment-key"
    assert request.headers[header] == (f"Bearer {key}" if header == "authorization" else key)
    assert request.url.host == "provider.test"
    if provider == "google":
        assert "model:variant" in request.url.path
    else:
        assert provider_service.body()["model"] == "model:variant"


@pytest.mark.asyncio
async def test_provider_and_completion_extras_follow_republic_deep_merge(
    tmp_path: Path, provider_service: ProviderService
) -> None:
    provider_service.reply(sse([{"candidates": [{"content": {"parts": [{"text": "done"}]}, "finishReason": "STOP"}]}]))
    async with provider_service.client() as client:
        settings = AgentSettings(
            model="google:test",
            max_tokens=100,
            client_args={
                "http_client": client,
                "extra_body": {"generationConfig": {"maxOutputTokens": 1, "temperature": 0.4, "topK": 12}},
            },
            completion_args={"extra_body": {"generationConfig": {"temperature": 0.9, "topP": 0.8}}},
        )
        assert await _run(settings, tmp_path) == "done"
    assert provider_service.body()["contents"] == [{"role": "user", "parts": [{"text": "Hello"}]}]
    assert provider_service.body()["generationConfig"] == {
        "maxOutputTokens": 1,
        "temperature": 0.9,
        "topK": 12,
        "topP": 0.8,
    }


@pytest.mark.asyncio
async def test_named_endpoint_and_builtin_fallback_use_separate_credentials(
    load_config, tmp_path: Path, provider_service: ProviderService
) -> None:
    provider_service.reply(httpx2.Response(503, json={"error": {"message": "unavailable"}}))
    provider_service.reply(sse(chat_events()))
    with patch.dict(os.environ, {}, clear=True):
        load_config("""
model: relay:qwen/kimi-k3
fallback_models:
  - openai:gpt-5
api_key:
  openai: openai-key
api_base:
  openai: https://openai.test/v1
providers:
  relay:
    type: openai
    api_base: https://relay.test/v1
    api_key: relay-key
""")
        async with provider_service.client() as client:
            settings = load_settings()
            settings.client_args = {"http_client": client, "api_format": "chat", "max_retries": 0}
            assert await _run(settings, tmp_path) == "done"
    assert [request.url.host for request in provider_service.requests] == ["relay.test", "openai.test"]
    assert [request.headers["authorization"] for request in provider_service.requests] == [
        "Bearer relay-key",
        "Bearer openai-key",
    ]
    assert [provider_service.body(index)["model"] for index in range(2)] == ["qwen/kimi-k3", "gpt-5"]


@pytest.mark.asyncio
async def test_named_endpoint_uses_its_environment_credentials(
    tmp_path: Path, provider_service: ProviderService
) -> None:
    provider_service.reply(
        sse([
            {"type": "message_start", "message": {"id": "test", "usage": {}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done"}},
            {"type": "message_stop"},
        ])
    )
    with patch.dict(
        os.environ,
        {
            "BUB_MODEL": "relay:test",
            "BUB_PROVIDERS": '{"relay": {"type": "anthropic", "api_base": "https://relay.test"}}',
            "BUB_RELAY_API_KEY": "environment-key",
        },
        clear=True,
    ):
        async with provider_service.client() as client:
            settings = AgentSettings(client_args={"http_client": client})
            assert await _run(settings, tmp_path) == "done"
    assert provider_service.requests[0].url.host == "relay.test"
    assert provider_service.requests[0].headers["x-api-key"] == "environment-key"


def test_custom_provider_completion_args_can_be_disabled() -> None:
    settings = _settings_with_env({"BUB_PROVIDERS": '{"proxy": {"type": "openai", "completion_args": null}}'})

    assert settings.providers["proxy"].completion_args == {}


def test_custom_provider_rejects_unknown_type() -> None:
    with pytest.raises(ValidationError, match="providers"):
        _settings_with_env({"BUB_PROVIDERS": '{"relay": {"type": "nope"}}'})


@pytest.mark.parametrize("provider", ["azure-openai", "github-copilot"])
def test_hyphenated_provider_names_resolve_environment_credentials(provider: str) -> None:
    prefix = provider.upper().replace("-", "_")
    settings = _settings_with_env({f"BUB_{prefix}_API_KEY": "provider-key"})
    assert settings.api_key == {provider: "provider-key"}


def test_model_clients_identify_as_bub() -> None:
    import bub

    settings = AgentSettings(api_key="sk-test")
    kwargs = settings.model_client_kwargs("openai")
    provider = republic.get_provider("openai", **kwargs)

    assert provider.headers["User-Agent"] == f"bub/{bub.__version__}"
    custom = AgentSettings(api_key="sk-test", client_args={"headers": {"User-Agent": "mine", "X-Team": "a"}})
    assert custom.model_client_kwargs("openai")["headers"] == {"User-Agent": "mine", "X-Team": "a"}


def test_bub_model_resolves_custom_providers_and_default_fallbacks() -> None:
    from bub.builtin.model import BubModel

    model = BubModel(
        "relay:gpt", fallbacks=["OpenAI:mini"], providers={"relay": "openai"}, client_options=lambda name: {"n": name}
    )

    assert [(c.provider, c.model_id, c.provider_name) for c in model.candidates()] == [
        ("openai", "gpt", "relay"),
        ("openai", "mini", None),
    ]
    assert [c.name for c in model.candidates("anthropic:claude")] == ["anthropic:claude"]
    assert model.client_kwargs("relay") == {"n": "relay"}


@pytest.mark.asyncio
async def test_bub_model_lists_provider_models_with_custom_provider_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bub.builtin.model import BubModel

    opened: list[tuple[str, dict[str, object]]] = []

    class FakeProvider:
        async def __aenter__(self) -> FakeProvider:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def list_models(self) -> list[republic.ModelInfo]:
            return [republic.ModelInfo("gpt-b"), republic.ModelInfo("gpt-a"), republic.ModelInfo("gpt-a")]

    def get_provider(name: str, **options: object) -> FakeProvider:
        opened.append((name, options))
        return FakeProvider()

    monkeypatch.setattr(republic, "get_provider", get_provider)
    model = BubModel("relay:gpt", providers={"relay": "openai"}, client_options=lambda name: {"n": name})

    assert await model.list_models("relay") == ["relay:gpt-a", "relay:gpt-b"]
    assert await model.list_models("OpenAI") == ["openai:gpt-a", "openai:gpt-b"]
    assert opened == [("openai", {"n": "relay"}), ("openai", {"n": "openai"})]


def test_model_providers_cover_explicitly_configured_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("BUB_"):
            monkeypatch.delenv(name)
    settings = AgentSettings(
        model="OpenAI:gpt-5",
        fallback_models=["anthropic:claude"],
        api_key={"openrouter": "sk-or", "gemini": ""},
        api_base={"zai": "https://zai.test"},
        providers={"relay": {"type": "openai", "api_key": "sk-relay"}},
    )

    assert settings.model_providers("deepseek:chat") == [
        "deepseek",
        "openai",
        "anthropic",
        "relay",
        "openrouter",
        "zai",
    ]
    # A key shared by all providers names none of them.
    assert AgentSettings(model="openai:gpt-5", api_key="sk-global").model_providers() == ["openai"]


@pytest.mark.asyncio
async def test_bub_model_lists_all_models_skipping_failed_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    from bub.builtin.model import BubModel

    async def list_models(self: BubModel, provider: str) -> list[str]:
        if provider == "broken":
            raise RuntimeError("cannot list")
        return [f"{provider}:a", "shared:x"]

    monkeypatch.setattr(BubModel, "list_models", list_models)

    models = await BubModel("openai:a").list_all_models(["openai", "broken", "anthropic", "openai"])

    assert models == ["openai:a", "shared:x", "anthropic:a"]
