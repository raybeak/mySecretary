"""Unit tests for SecretConfig env alias mapping and zero-leak auditing."""

from core.secretConfig import auditEnvKeys, loadSecretConfigFromEnv


def testDesktopOAuthAliasMappingAndZeroValueAudit() -> None:
    sentinelToken = "SECRET_BOT_TOKEN_DO_NOT_LEAK"
    sentinelClientSecret = "SECRET_OAUTH_PASS_DO_NOT_LEAK"
    fakeEnv = {
        "OPENGATEWAY_API_KEY": "sk-ogw-secret",
        "GOOGLE_OAUTH_DESKTOP_AI_ID": "12345.apps.googleusercontent.com",
        "GOOGLE_OAUTH_DESKTOP_AI_ID_PASSWRD": sentinelClientSecret,
        "TELEGRAM_BOT_USERNAME": "kiloybot",
        "TELEGRAM_BOT_TOKEN": sentinelToken,
    }

    cfg = loadSecretConfigFromEnv(fakeEnv)
    assert cfg.googleOAuthClientId == "12345.apps.googleusercontent.com"
    assert cfg.googleOAuthClientSecret == sentinelClientSecret
    assert cfg.telegramBotUsername == "kiloybot"

    audit = auditEnvKeys(fakeEnv)
    assert "OPENGATEWAY_API_KEY" in audit["present"]
    assert "GOOGLE_OAUTH_CLIENT_ID" in audit["present"]
    assert "GOOGLE_OAUTH_CLIENT_SECRET" in audit["present"]
    assert "TELEGRAM_BOT_TOKEN" in audit["present"]
    assert audit["missingRequiredForUnit1"] == ["GOOGLE_OAUTH_REFRESH_TOKEN"]
    assert audit["missingRequiredForUnit2"] == ["ALLOWED_TELEGRAM_USER_ID"]

    serialized = repr(audit)
    assert sentinelToken not in serialized
    assert sentinelClientSecret not in serialized
    assert "sk-ogw-secret" not in serialized


def testPodmanEnvFileQuotedValuesAreStripped() -> None:
    quotedEnv = {
        "OPENGATEWAY_API_KEY": '"sk-quoted-ogw-key"',
        "GOOGLE_OAUTH_DESKTOP_AI_ID": "'quoted-client-id'",
        "GOOGLE_OAUTH_DESKTOP_AI_ID_PASSWRD": '"quoted-client-secret"',
    }
    cfg = loadSecretConfigFromEnv(quotedEnv)
    assert cfg.openGatewayApiKey == "sk-quoted-ogw-key"
    assert cfg.googleOAuthClientId == "quoted-client-id"
    assert cfg.googleOAuthClientSecret == "quoted-client-secret"
