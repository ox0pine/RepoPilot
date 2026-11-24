from __future__ import annotations

from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr, ValidationError

from repopilot.domain.settings import ModelSettings
from repopilot.persistence.database import ModelSettingsRow
from repopilot.persistence.settings import (
    MODEL_API_KEY_ENCRYPTION_PREFIX,
    SettingsRepository,
    StoredModelSettings,
)

PLANNER_KEY = "planner-secret-marker"
EXECUTOR_KEY = "executor-secret-marker"


def test_executor_settings_inherit_planner_or_use_independent_credentials():
    inherited = StoredModelSettings(
        base_url="https://planner.example.invalid/v1", model="planner-model", api_key=PLANNER_KEY,
    )
    actual = inherited.executor_settings()
    assert (actual.base_url, actual.model, actual.api_key) == (
        inherited.base_url, inherited.model, PLANNER_KEY,
    )

    custom = StoredModelSettings(
        base_url="https://planner.example.invalid/v1", model="planner-model", api_key=PLANNER_KEY,
        executor_base_url="https://executor.example.invalid/v1", executor_model="executor-model",
        executor_api_key=EXECUTOR_KEY,
    )
    actual = custom.executor_settings()
    assert (actual.base_url, actual.model, actual.api_key) == (
        "https://executor.example.invalid/v1", "executor-model", EXECUTOR_KEY,
    )
    assert custom.base_url == "https://planner.example.invalid/v1"
    assert custom.api_key == PLANNER_KEY
    assert PLANNER_KEY not in repr(custom) and EXECUTOR_KEY not in repr(custom)


@pytest.mark.parametrize("executor", [
    {"executor_base_url": "https://executor.example.invalid/v1"},
    {"executor_model": "executor-model"},
    {"executor_base_url": "https://user@executor.example.invalid/v1", "executor_model": "executor-model"},
    {"executor_base_url": "not-a-url", "executor_model": "executor-model"},
])
def test_custom_executor_requires_a_model_pair_and_strict_url(executor):
    with pytest.raises(ValidationError):
        ModelSettings(**executor)


async def test_repository_encrypts_reuses_rotates_and_clears_role_credentials(database):
    key = Fernet.generate_key().decode()
    repository = SettingsRepository(database, SecretStr(key))
    planner_url = "https://planner.example.invalid/v1"
    executor_url = "https://executor.example.invalid/v1"
    settings = ModelSettings(
        base_url=planner_url, model="planner-a",
        executor_base_url=executor_url, executor_model="executor-a",
    )

    saved = await repository.save(settings, PLANNER_KEY, EXECUTOR_KEY)
    assert saved.api_key == PLANNER_KEY
    assert saved.executor_api_key == EXECUTOR_KEY
    async with database.session() as session:
        row = await session.get(ModelSettingsRow, 1)
        assert row.api_key.startswith(MODEL_API_KEY_ENCRYPTION_PREFIX)
        assert row.executor_api_key.startswith(MODEL_API_KEY_ENCRYPTION_PREFIX)
        assert PLANNER_KEY not in row.api_key and EXECUTOR_KEY not in row.executor_api_key
        cipher = Fernet(key.encode())
        assert cipher.decrypt(row.api_key.removeprefix(MODEL_API_KEY_ENCRYPTION_PREFIX).encode()).decode() == PLANNER_KEY
        assert cipher.decrypt(row.executor_api_key.removeprefix(MODEL_API_KEY_ENCRYPTION_PREFIX).encode()).decode() == EXECUTOR_KEY

    reused = await repository.save(
        ModelSettings(
            base_url=planner_url, model="planner-b",
            executor_base_url=executor_url, executor_model="executor-b",
        ),
        None, None,
    )
    assert (reused.api_key, reused.executor_api_key) == (PLANNER_KEY, EXECUTOR_KEY)

    rotated = await repository.save(settings, "new-planner-secret", "new-executor-secret")
    assert (rotated.api_key, rotated.executor_api_key) == ("new-planner-secret", "new-executor-secret")

    cleared = await repository.save(
        ModelSettings(
            base_url=planner_url, model="planner-c",
            executor_base_url="https://other-executor.example.invalid/v1", executor_model="executor-c",
        ),
        None, None,
    )
    assert cleared.api_key == "new-planner-secret"
    assert cleared.executor_api_key == ""

    inherited = await repository.save(
        ModelSettings(base_url=planner_url, model="planner-d"), None, EXECUTOR_KEY,
    )
    assert inherited.api_key == "new-planner-secret"
    assert inherited.executor_settings().api_key == "new-planner-secret"
    assert inherited.executor_api_key == ""
    async with database.session() as session:
        row = await session.get(ModelSettingsRow, 1)
        assert (row.executor_base_url, row.executor_model, row.executor_api_key) == ("", "", "")


async def test_initialize_migrates_both_legacy_model_keys(database):
    key = Fernet.generate_key().decode()
    repository = SettingsRepository(database, SecretStr(key))
    async with database.session() as session, session.begin():
        row = await session.get(ModelSettingsRow, 1)
        row.api_key = PLANNER_KEY
        row.executor_base_url = "https://executor.example.invalid/v1"
        row.executor_model = "executor-model"
        row.executor_api_key = EXECUTOR_KEY

    await repository.initialize()
    async with database.session() as session:
        row = await session.get(ModelSettingsRow, 1)
        assert row.api_key.startswith(MODEL_API_KEY_ENCRYPTION_PREFIX)
        assert row.executor_api_key.startswith(MODEL_API_KEY_ENCRYPTION_PREFIX)
        assert PLANNER_KEY not in row.api_key and EXECUTOR_KEY not in row.executor_api_key
    loaded = await repository.load()
    assert (loaded.api_key, loaded.executor_api_key) == (PLANNER_KEY, EXECUTOR_KEY)


async def test_public_settings_and_role_refresh_never_mix_or_expose_keys(app_client, monkeypatch):
    master_key = Fernet.generate_key()
    url = f"https://{uuid4().hex}.example.invalid/v1"
    calls = []

    async def fetch_models(base_url, api_key):
        calls.append((base_url, api_key))
        return ["planner-model"] if api_key == PLANNER_KEY else ["executor-model"]

    monkeypatch.setattr("repopilot.application.settings.fetch_models", fetch_models)
    async with app_client(master_key=master_key) as client:
        response = await client.put("/api/settings/model", json={
            "base_url": url + "/", "model": " planner-model ", "api_key": PLANNER_KEY,
            "executor_base_url": url, "executor_model": " executor-model ",
            "executor_api_key": EXECUTOR_KEY,
        })
        assert response.status_code == 200
        assert response.json() == {
            "base_url": url, "model": "planner-model", "api_key_configured": True,
            "executor_base_url": url, "executor_model": "executor-model",
            "executor_api_key_configured": True,
        }
        assert PLANNER_KEY not in response.text and EXECUTOR_KEY not in response.text
        public = await client.get("/api/settings")
        assert public.json() == response.json()
        assert PLANNER_KEY not in public.text and EXECUTOR_KEY not in public.text

        planner = await client.post("/api/models/refresh", json={"base_url": url})
        executor = await client.post("/api/models/refresh", json={"base_url": url, "role": "executor"})
        assert planner.json() == {"models": ["planner-model"]}
        assert executor.json() == {"models": ["executor-model"]}
        assert calls == [(url, PLANNER_KEY), (url, EXECUTOR_KEY)]
        assert PLANNER_KEY not in planner.text + executor.text
        assert EXECUTOR_KEY not in planner.text + executor.text
