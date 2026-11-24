from __future__ import annotations

from cryptography.fernet import InvalidToken, MultiFernet
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from repopilot.domain.settings import (
    GitHubSettingsUpdate,
    InvalidGitHubSettingsError,
    ModelSettings,
    ensure_ssh_pair,
    normalize_github_api_token,
    resolve_api_key,
    validate_ssh_pair,
)
from repopilot.persistence.credentials import InvalidCredentialsKeyError, build_credentials_cipher
from repopilot.persistence.database import Database, GitHubSettingsRow, ModelSettingsRow


class StoredModelSettings(ModelSettings):
    api_key: str = Field(default="", repr=False)
    executor_api_key: str = Field(default="", repr=False)

    def executor_settings(self) -> StoredModelSettings:
        """Return the effective execution settings without persisting inherited values."""
        if not self.executor_base_url:
            return self
        return StoredModelSettings(
            base_url=self.executor_base_url,
            model=self.executor_model,
            api_key=self.executor_api_key,
        )


class SettingsStorageError(Exception):
    pass


class GitHubEncryptionUnavailableError(Exception):
    def __init__(self) -> None:
        super().__init__('Configure a valid GITHUB_CREDENTIALS_KEY to use GitHub settings')


class ModelEncryptionUnavailableError(GitHubEncryptionUnavailableError, SettingsStorageError):
    def __init__(self) -> None:
        SettingsStorageError.__init__(
            self, 'Configure a valid GITHUB_CREDENTIALS_KEY to use model settings'
        )


MODEL_API_KEY_ENCRYPTION_PREFIX = "enc:v1:"


class SettingsRepository:
    def __init__(self, database: Database, encryption_key: SecretStr | None = None) -> None:
        self.database = database
        self.encryption_key = encryption_key
        self._fernet: MultiFernet | None = None

    def _cipher(self) -> MultiFernet:
        if self._fernet is None:
            try:
                self._fernet = build_credentials_cipher(self.encryption_key)
            except InvalidCredentialsKeyError:
                raise ModelEncryptionUnavailableError() from None
        return self._fernet

    def _decrypt_saved_api_key(self, value: str) -> str:
        if not value:
            return ""
        cipher = self._cipher()
        if not value.startswith(MODEL_API_KEY_ENCRYPTION_PREFIX):
            raise SettingsStorageError("Saved model settings require API key migration")
        try:
            token = value.removeprefix(MODEL_API_KEY_ENCRYPTION_PREFIX)
            return cipher.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, TypeError):
            raise SettingsStorageError(
                "Unable to decrypt saved model settings; check GITHUB_CREDENTIALS_KEY"
            ) from None

    def _encrypt_api_key(self, value: str) -> str:
        if not value:
            return ""
        try:
            encrypted = self._cipher().encrypt(value.encode("utf-8")).decode("ascii")
            return MODEL_API_KEY_ENCRYPTION_PREFIX + encrypted
        except (ValueError, TypeError):
            raise SettingsStorageError("Unable to encrypt saved model settings") from None

    async def initialize(self) -> None:
        try:
            async with self.database.session() as session, session.begin():
                row = await session.scalar(
                    select(ModelSettingsRow).where(ModelSettingsRow.id == 1).with_for_update()
                )
                if row is None:
                    raise SettingsStorageError("Saved model settings are unavailable")
                for field in ("api_key", "executor_api_key"):
                    value = getattr(row, field)
                    if not value:
                        continue
                    if value.startswith(MODEL_API_KEY_ENCRYPTION_PREFIX):
                        self._decrypt_saved_api_key(value)
                    else:
                        setattr(row, field, self._encrypt_api_key(value))
        except (SQLAlchemyError, OSError):
            raise SettingsStorageError("Unable to initialize model settings") from None

    async def load(self) -> StoredModelSettings:
        try:
            async with self.database.session() as session:
                row = await session.scalar(select(ModelSettingsRow).where(ModelSettingsRow.id == 1))
        except (SQLAlchemyError, OSError):
            raise SettingsStorageError("Unable to read saved model settings") from None
        if row is None:
            raise SettingsStorageError("Saved model settings are unavailable")
        api_key = self._decrypt_saved_api_key(row.api_key)
        executor_api_key = self._decrypt_saved_api_key(row.executor_api_key)
        try:
            return StoredModelSettings(
                base_url=row.base_url,
                model=row.model,
                api_key=api_key,
                executor_base_url=row.executor_base_url,
                executor_model=row.executor_model,
                executor_api_key=executor_api_key,
            )
        except ValueError:
            raise SettingsStorageError("Saved model settings are invalid") from None

    async def save(
        self, settings: ModelSettings, api_key: str | None,
        executor_api_key: str | None = None,
    ) -> StoredModelSettings:
        try:
            async with self.database.session() as session:
                async with session.begin():
                    row = await session.scalar(
                        select(ModelSettingsRow).where(ModelSettingsRow.id == 1).with_for_update()
                    )
                    if row is None:
                        raise SettingsStorageError("Saved model settings are unavailable")
                    saved_api_key = self._decrypt_saved_api_key(row.api_key)
                    saved_executor_api_key = self._decrypt_saved_api_key(row.executor_api_key)
                    token = resolve_api_key(
                        base_url=settings.base_url, api_key=api_key,
                        saved_base_url=row.base_url, saved_api_key=saved_api_key,
                    )
                    if settings.executor_base_url:
                        executor_token = resolve_api_key(
                            base_url=settings.executor_base_url, api_key=executor_api_key,
                            saved_base_url=row.executor_base_url,
                            saved_api_key=saved_executor_api_key,
                        )
                    else:
                        executor_token = ""
                    row.base_url = settings.base_url
                    row.model = settings.model
                    row.api_key = self._encrypt_api_key(token)
                    row.executor_base_url = settings.executor_base_url
                    row.executor_model = settings.executor_model
                    row.executor_api_key = self._encrypt_api_key(executor_token)
                    saved = StoredModelSettings(
                        **settings.model_dump(exclude={'api_key', 'executor_api_key'}),
                        api_key=token, executor_api_key=executor_token,
                    )
                return saved
        except (SQLAlchemyError, OSError):
            raise SettingsStorageError("Unable to save model settings") from None


class StoredGitHubSettings(BaseModel):
    public_key: str
    private_key: SecretStr
    api_token: SecretStr


class GitHubSettingsRepository:
    def __init__(self, database: Database, encryption_key: SecretStr | None) -> None:
        self.database = database
        self.encryption_key = encryption_key
        self._fernet: MultiFernet | None = None

    def _cipher(self) -> MultiFernet:
        if self._fernet is None:
            try:
                self._fernet = build_credentials_cipher(self.encryption_key)
            except InvalidCredentialsKeyError:
                raise GitHubEncryptionUnavailableError() from None
        return self._fernet

    def _stored(self, row: GitHubSettingsRow | None, cipher: MultiFernet) -> StoredGitHubSettings:
        if row is None:
            raise SettingsStorageError('Saved GitHub settings are unavailable')
        try:
            private = cipher.decrypt(row.private_key_ciphertext.encode()).decode() if row.private_key_ciphertext else ''
            token = cipher.decrypt(row.api_token_ciphertext.encode()).decode() if row.api_token_ciphertext else ''
        except (InvalidToken, ValueError, TypeError):
            raise SettingsStorageError('Unable to decrypt saved GitHub credentials; check GITHUB_CREDENTIALS_KEY') from None
        validate_ssh_pair(row.public_key, private)
        return StoredGitHubSettings(public_key=row.public_key, private_key=SecretStr(private), api_token=SecretStr(token))

    async def load(self) -> StoredGitHubSettings:
        cipher = self._cipher()
        try:
            async with self.database.session() as session:
                row = await session.scalar(select(GitHubSettingsRow).where(GitHubSettingsRow.id == 1))
                return self._stored(row, cipher)
        except (SQLAlchemyError, OSError):
            raise SettingsStorageError('Unable to load GitHub settings') from None

    async def save(self, payload: GitHubSettingsUpdate) -> StoredGitHubSettings:
        cipher = self._cipher()
        try:
            async with self.database.session() as session:
                async with session.begin():
                    row = await session.scalar(select(GitHubSettingsRow).where(GitHubSettingsRow.id == 1).with_for_update())
                    current = self._stored(row, cipher)
                    old_private = current.private_key.get_secret_value()
                    old_token = current.api_token.get_secret_value()
                    token = old_token if payload.api_token is None else payload.api_token.get_secret_value()
                    token = normalize_github_api_token(token)
                    if not token:
                        raise InvalidGitHubSettingsError('GitHub API token is required')
                    public, private = ensure_ssh_pair(current.public_key, old_private)
                    assert row is not None
                    row.public_key = public
                    try:
                        if private != old_private:
                            row.private_key_ciphertext = cipher.encrypt(private.encode()).decode() if private else ''
                        if token != old_token:
                            row.api_token_ciphertext = cipher.encrypt(token.encode()).decode() if token else ''
                    except (ValueError, TypeError):
                        raise SettingsStorageError('Unable to save GitHub settings') from None
                    saved = StoredGitHubSettings(public_key=public, private_key=SecretStr(private), api_token=SecretStr(token))
                return saved
        except (SQLAlchemyError, OSError):
            raise SettingsStorageError('Unable to save GitHub settings') from None
