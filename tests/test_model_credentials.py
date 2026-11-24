from __future__ import annotations

import pytest
from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr
from sqlalchemy import select

from repopilot.domain.settings import ModelSettings
from repopilot.persistence.database import ModelSettingsRow
from repopilot.persistence.settings import (
    MODEL_API_KEY_ENCRYPTION_PREFIX,
    GitHubEncryptionUnavailableError,
    SettingsRepository,
    SettingsStorageError,
)

API_KEY = "model-provider-secret-marker"


@pytest.fixture
def encryption_key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
def model_settings() -> ModelSettings:
    return ModelSettings(base_url="https://models.example.invalid/v1", model="model-a")


@pytest.fixture
def repository(database, encryption_key: str) -> SettingsRepository:
    return SettingsRepository(database, SecretStr(encryption_key))


async def stored_api_key(database) -> str:
    async with database.session() as session:
        return await session.scalar(
            select(ModelSettingsRow.api_key).where(ModelSettingsRow.id == 1)
        )


async def set_stored_api_key(database, value: str) -> None:
    async with database.session() as session, session.begin():
        row = await session.get(ModelSettingsRow, 1)
        row.api_key = value


def decrypt_current(value: str, encryption_key: str) -> str:
    assert value.startswith(MODEL_API_KEY_ENCRYPTION_PREFIX)
    token = value.removeprefix(MODEL_API_KEY_ENCRYPTION_PREFIX)
    return Fernet(encryption_key.encode()).decrypt(token.encode()).decode()


async def test_saved_api_key_is_encrypted_at_rest_and_decrypted_in_memory(
    database, repository, model_settings, encryption_key
):
    await repository.initialize()
    saved = await repository.save(model_settings, API_KEY)

    assert saved.api_key == API_KEY
    assert API_KEY not in repr(saved)
    raw = await stored_api_key(database)
    assert raw != API_KEY
    assert API_KEY not in raw
    assert decrypt_current(raw, encryption_key) == API_KEY

    restarted = SettingsRepository(database, SecretStr(encryption_key))
    assert (await restarted.load()).api_key == API_KEY


async def test_initialize_migrates_legacy_plaintext_once(database, repository):
    await set_stored_api_key(database, API_KEY)
    with pytest.raises(SettingsStorageError) as error:
        await repository.load()
    assert API_KEY not in str(error.value)

    await repository.initialize()
    encrypted = await stored_api_key(database)
    assert encrypted != API_KEY
    assert API_KEY not in encrypted
    assert (await repository.load()).api_key == API_KEY

    await repository.initialize()
    assert await stored_api_key(database) == encrypted
    migrated = await repository.load()
    unchanged = ModelSettings(base_url=migrated.base_url, model=migrated.model)
    await repository.save(unchanged, None)
    assert (await repository.load()).api_key == API_KEY


async def test_previous_key_decrypts_and_reused_key_is_reencrypted_with_current(
    database, model_settings, encryption_key
):
    previous = SettingsRepository(database, SecretStr(encryption_key))
    await previous.save(model_settings, API_KEY)
    old_ciphertext = await stored_api_key(database)

    current_key = Fernet.generate_key().decode()
    rotated = SettingsRepository(
        database, SecretStr(f"{current_key},{encryption_key}")
    )
    assert (await rotated.load()).api_key == API_KEY

    saved = await rotated.save(model_settings, None)
    assert saved.api_key == API_KEY
    rotated_ciphertext = await stored_api_key(database)
    assert rotated_ciphertext != old_ciphertext
    assert decrypt_current(rotated_ciphertext, current_key) == API_KEY
    with pytest.raises(InvalidToken):
        Fernet(encryption_key).decrypt(
            rotated_ciphertext.removeprefix(MODEL_API_KEY_ENCRYPTION_PREFIX).encode()
        )


async def test_wrong_key_never_returns_or_overwrites_credentials(
    database, repository, model_settings
):
    await repository.save(model_settings, API_KEY)
    before = await stored_api_key(database)
    wrong = SettingsRepository(database, SecretStr(Fernet.generate_key().decode()))

    for operation in (wrong.load, wrong.initialize):
        with pytest.raises(SettingsStorageError) as error:
            await operation()
        assert API_KEY not in str(error.value)
        assert before not in str(error.value)
        assert await stored_api_key(database) == before
    with pytest.raises(SettingsStorageError) as error:
        await wrong.save(model_settings, None)
    assert API_KEY not in str(error.value)
    assert await stored_api_key(database) == before


@pytest.mark.parametrize("key", [None, "", "  ", "invalid-key", ",", " , "])
async def test_empty_default_settings_do_not_require_a_key(database, model_settings, key):
    repository = SettingsRepository(
        database, SecretStr(key) if key is not None else None
    )
    await repository.initialize()
    assert (await repository.load()).api_key == ""
    saved = await repository.save(model_settings, None)
    assert saved.api_key == ""
    assert await stored_api_key(database) == ""

    with pytest.raises(GitHubEncryptionUnavailableError) as error:
        await repository.save(model_settings, API_KEY)
    assert API_KEY not in str(error.value)
    assert await stored_api_key(database) == ""


@pytest.mark.parametrize("separator", ["{key},", ",{key}", "{key},,{key}", "{key},invalid-key"])
async def test_empty_or_invalid_rotation_entries_are_rejected_for_nonempty_legacy_values(
    database, encryption_key, separator
):
    await set_stored_api_key(database, API_KEY)
    repository = SettingsRepository(
        database, SecretStr(separator.format(key=encryption_key))
    )
    with pytest.raises(GitHubEncryptionUnavailableError) as error:
        await repository.initialize()
    assert API_KEY not in str(error.value)
    assert await stored_api_key(database) == API_KEY


async def test_reuse_decrypts_before_resolving_and_endpoint_change_clears(
    database, repository, model_settings
):
    await repository.save(model_settings, API_KEY)
    same_endpoint = ModelSettings(base_url=model_settings.base_url, model="model-b")
    reused = await repository.save(same_endpoint, None)
    assert reused.api_key == API_KEY
    assert (await repository.load()).api_key == API_KEY

    other_endpoint = ModelSettings(
        base_url="https://other-models.example.invalid/v1", model="model-c"
    )
    replaced = await repository.save(other_endpoint, " replacement-secret ")
    assert replaced.api_key == "replacement-secret"

    cleared = await repository.save(
        ModelSettings(base_url="https://keyless.example.invalid/v1", model="model-d"),
        None,
    )
    assert cleared.api_key == ""
    assert await stored_api_key(database) == ""
    assert (await repository.load()).api_key == ""
