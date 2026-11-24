from __future__ import annotations

from typing import Literal

from repopilot.domain.settings import (
    GitHubAuthorizationResult,
    GitHubSettingsUpdate,
    InvalidGitHubSettingsError,
    ModelSettings,
    PublicGitHubSettings,
    PublicModelSettings,
    resolve_api_key,
)
from repopilot.integration.cache import ModelCache
from repopilot.integration.github import GitHubClient
from repopilot.integration.models import fetch_models
from repopilot.persistence.settings import (
    GitHubSettingsRepository,
    SettingsRepository,
    StoredGitHubSettings,
    StoredModelSettings,
)


class InvalidSettingsError(Exception):
    pass


class SettingsService:
    def __init__(self, repository: SettingsRepository, cache: ModelCache) -> None:
        self.repository = repository
        self.cache = cache

    @staticmethod
    def _public(settings: StoredModelSettings) -> PublicModelSettings:
        return PublicModelSettings(
            base_url=settings.base_url,
            model=settings.model,
            api_key_configured=bool(settings.api_key),
            executor_base_url=settings.executor_base_url,
            executor_model=settings.executor_model,
            executor_api_key_configured=bool(settings.executor_api_key),
        )

    async def public(self) -> PublicModelSettings:
        return self._public(await self.repository.load())

    def _validate(
        self, base_url: str, model: str = "",
        executor_base_url: str = "", executor_model: str = "",
    ) -> ModelSettings:
        try:
            return ModelSettings(
                base_url=base_url, model=model,
                executor_base_url=executor_base_url, executor_model=executor_model,
            )
        except ValueError:
            raise InvalidSettingsError("Invalid model settings: use an HTTP or HTTPS URL without credentials, query, or fragment") from None

    async def update(
        self, *, base_url: str, api_key: str | None, model: str,
        executor_base_url: str = "", executor_model: str = "",
        executor_api_key: str | None = None,
    ) -> PublicModelSettings:
        validated = self._validate(base_url, model, executor_base_url, executor_model)
        saved = await self.repository.save(validated, api_key, executor_api_key)
        return self._public(saved)

    async def refresh_models(
        self, *, base_url: str, api_key: str | None,
        role: Literal["planner", "executor"] = "planner",
    ) -> list[str]:
        normalized_url = self._validate(base_url).base_url
        saved = await self.repository.load() if api_key is None else None
        role_settings = (
            saved.executor_settings() if saved is not None and role == "executor" else saved
        )
        token = resolve_api_key(
            base_url=normalized_url, api_key=api_key,
            saved_base_url=role_settings.base_url if role_settings is not None else normalized_url,
            saved_api_key=role_settings.api_key if role_settings is not None else "",
        )
        cached = await self.cache.get(normalized_url, token)
        if cached is not None:
            return cached
        models = await fetch_models(normalized_url, token)
        await self.cache.set(normalized_url, token, models)
        return models


class GitHubSettingsService:
    def __init__(self, repository: GitHubSettingsRepository, client: GitHubClient) -> None:
        self.repository = repository
        self.client = client

    @staticmethod
    def _public(settings: StoredGitHubSettings) -> PublicGitHubSettings:
        return PublicGitHubSettings(
            public_key=settings.public_key,
            private_key_configured=bool(settings.private_key.get_secret_value()),
            api_token_configured=bool(settings.api_token.get_secret_value()),
        )

    async def public(self) -> PublicGitHubSettings:
        return self._public(await self.repository.load())

    async def update(self, payload: GitHubSettingsUpdate) -> PublicGitHubSettings:
        return self._public(await self.repository.save(payload))

    async def authorize(self) -> GitHubAuthorizationResult:
        settings = await self.repository.load()
        token = settings.api_token.get_secret_value()
        if not token:
            raise InvalidGitHubSettingsError('Save a GitHub API token in settings before authorizing the SSH key')
        if not settings.public_key or not settings.private_key.get_secret_value():
            raise InvalidGitHubSettingsError('Save GitHub settings to create an SSH key pair before authorizing it')
        registration = await self.client.register_public_key(
            public_key=settings.public_key, api_token=token,
        )
        return GitHubAuthorizationResult(settings=self._public(settings), registration=registration)
