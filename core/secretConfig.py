"""In-memory environment secret resolution and zero-leak key-name auditing."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

_UNIT1_REQUIRED_LOGICAL = (
    "OPENGATEWAY_API_KEY",
    "GOOGLE_OAUTH_CLIENT_ID",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "GOOGLE_OAUTH_REFRESH_TOKEN",
)

_UNIT2_REQUIRED_LOGICAL = (
    "TELEGRAM_BOT_TOKEN",
    "ALLOWED_TELEGRAM_USER_ID",
)

_OPTIONAL_LOGICAL = (
    "TELEGRAM_BOT_USERNAME",
    "EXAONE_API_KEY",
    "GEMINI_API_KEY",
)


@dataclass(frozen=True)
class SecretConfig:
    """Runtime secret container populated strictly from process environment."""

    openGatewayApiKey: str | None
    openGatewayBaseUrl: str
    telegramBotUsername: str
    telegramBotToken: str | None
    allowedTelegramUserId: str | None
    googleOAuthClientId: str | None
    googleOAuthClientSecret: str | None
    googleOAuthRefreshToken: str | None
    geminiApiKey: str | None


def _firstNonEmpty(env: Mapping[str, str], *keys: str) -> str | None:
    for key in keys:
        val = env.get(key, "").strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1].strip()
        if val:
            return val
    return None


def loadSecretConfigFromEnv(env: Mapping[str, str] | None = None) -> SecretConfig:
    """Load secrets strictly from process env (never reads .env files on disk)."""
    src = os.environ if env is None else env
    return SecretConfig(
        openGatewayApiKey=_firstNonEmpty(src, "OPENGATEWAY_API_KEY"),
        openGatewayBaseUrl=_firstNonEmpty(src, "OPENGATEWAY_BASE_URL")
        or "https://apis.opengateway.ai/v1",
        telegramBotUsername=_firstNonEmpty(src, "TELEGRAM_BOT_USERNAME") or "kiloybot",
        telegramBotToken=_firstNonEmpty(src, "TELEGRAM_BOT_TOKEN"),
        allowedTelegramUserId=_firstNonEmpty(src, "ALLOWED_TELEGRAM_USER_ID"),
        googleOAuthClientId=_firstNonEmpty(
            src, "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_DESKTOP_AI_ID"
        ),
        googleOAuthClientSecret=_firstNonEmpty(
            src, "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_DESKTOP_AI_ID_PASSWRD"
        ),
        googleOAuthRefreshToken=_firstNonEmpty(src, "GOOGLE_OAUTH_REFRESH_TOKEN"),
        geminiApiKey=_firstNonEmpty(src, "GEMINI_API_KEY"),
    )


def _resolvedLogicalMap(env: Mapping[str, str]) -> dict[str, bool]:
    cfg = loadSecretConfigFromEnv(env)
    return {
        "OPENGATEWAY_API_KEY": cfg.openGatewayApiKey is not None,
        "GOOGLE_OAUTH_CLIENT_ID": cfg.googleOAuthClientId is not None,
        "GOOGLE_OAUTH_CLIENT_SECRET": cfg.googleOAuthClientSecret is not None,
        "GOOGLE_OAUTH_REFRESH_TOKEN": cfg.googleOAuthRefreshToken is not None,
        "TELEGRAM_BOT_TOKEN": cfg.telegramBotToken is not None,
        "ALLOWED_TELEGRAM_USER_ID": cfg.allowedTelegramUserId is not None,
        "TELEGRAM_BOT_USERNAME": bool(_firstNonEmpty(env, "TELEGRAM_BOT_USERNAME")),
        "EXAONE_API_KEY": bool(_firstNonEmpty(env, "EXAONE_API_KEY")),
        "GEMINI_API_KEY": cfg.geminiApiKey is not None,
    }


def auditEnvKeys(env: Mapping[str, str] | None = None) -> dict[str, list[str]]:
    """Audit available secret keys returning ONLY key names (never values)."""
    src = os.environ if env is None else env
    status = _resolvedLogicalMap(src)
    present = sorted(k for k, ok in status.items() if ok)
    missingUnit1 = [k for k in _UNIT1_REQUIRED_LOGICAL if not status[k]]
    missingUnit2 = [k for k in _UNIT2_REQUIRED_LOGICAL if not status[k]]
    optionalMissing = [k for k in _OPTIONAL_LOGICAL if not status[k]]
    return {
        "present": present,
        "missingRequiredForUnit1": missingUnit1,
        "missingRequiredForUnit2": missingUnit2,
        "optionalMissing": optionalMissing,
    }
