"""CLI for DB initialization, profile checks, schedule ops, OAuth bootstrap, and daemons."""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import shutil
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from adapters.agyCliAdapter import AgyCliAdapter
from adapters.googleScheduleAdapter import GoogleOAuthTokenManager, GoogleScheduleAdapter
from adapters.icsFeedAdapter import CompositeScheduleService
from adapters.modelRouter import ModelRouter
from adapters.oauthBootstrap import runLoopbackOAuthBootstrap
from adapters.openGatewayAdapter import OpenGatewayAdapter
from adapters.spokePolicy import SpokePolicyEngine
from adapters.tailscaleMcpSpoke import (
    TailscaleMcpSpoke,
    createSpokeHttpServer,
    resolveTailscaleBindIp,
)
from adapters.telegramAdapter import SecretaryBotHandler, TelegramAdapter
from core.budgetGuard import BudgetGuard
from core.memoryStore import MemoryStore
from core.profileLoader import loadProfileByName, validateAllProfiles
from core.promptLoader import loadAgentsMd, resolveAgentsMdPaths
from core.secretConfig import auditEnvKeys, loadSecretConfigFromEnv
from ports.schedulePort import ScheduleEvent, TaskItem


def _cmdInitDb(dbPath: Path) -> int:
    with MemoryStore(dbPath) as store:
        store.initSchema()
        print(
            f"Initialized SQLite WAL at {dbPath} "
            f"(journal_mode={store.journalMode()}, tables={len(store.listTables())})"
        )
    return 0


def _cmdValidateProfiles(profilesDir: Path) -> int:
    profiles = validateAllProfiles(profilesDir)
    for prof in profiles:
        print(
            f"OK profile={prof.name} ceiling={prof.policyTierCeiling.name} "
            f"l1={prof.l1Model} l2={prof.l2Provider}:{prof.l2Model}"
        )
    return 0


def _cmdDoctor(profilesDir: Path) -> int:
    tools = ("python3", "uv", "agy", "tailscale", "gpg", "just")
    for tool in tools:
        found = shutil.which(tool)
        state = found if found else "MISSING"
        print(f"tool {tool}: {state}")

    profiles = validateAllProfiles(profilesDir)
    print(f"profiles valid: {len(profiles)}")

    agentsPaths = resolveAgentsMdPaths()
    agentsText = loadAgentsMd()
    print(f"agents.md loaded: {len(agentsPaths)} file(s), {len(agentsText)} chars")

    audit = auditEnvKeys()
    print(f"env present keys: {', '.join(audit['present']) or 'none'}")
    print(f"env missing (Unit 1): {', '.join(audit['missingRequiredForUnit1']) or 'none'}")
    print(f"env missing (Unit 2): {', '.join(audit['missingRequiredForUnit2']) or 'none'}")
    print(f"env optional missing: {', '.join(audit['optionalMissing']) or 'none'}")
    return 0


def _buildGoogleSchedule() -> GoogleScheduleAdapter:
    cfg = loadSecretConfigFromEnv()
    if not cfg.googleOAuthClientId or not cfg.googleOAuthClientSecret or not cfg.googleOAuthRefreshToken:
        raise RuntimeError(
            "Missing Google OAuth env keys; run via `envrun` or execute `oauth-bootstrap` first."
        )
    mgr = GoogleOAuthTokenManager(
        clientId=cfg.googleOAuthClientId,
        clientSecret=cfg.googleOAuthClientSecret,
        refreshToken=cfg.googleOAuthRefreshToken,
    )
    return GoogleScheduleAdapter(mgr)


def _cmdOAuthBootstrap(envGpgPath: Path, port: int) -> int:
    cfg = loadSecretConfigFromEnv()
    if not cfg.googleOAuthClientId or not cfg.googleOAuthClientSecret:
        raise RuntimeError("Run under `envrun` with GOOGLE_OAUTH_DESKTOP_AI_ID/PASSWRD loaded.")
    runLoopbackOAuthBootstrap(
        clientId=cfg.googleOAuthClientId,
        clientSecret=cfg.googleOAuthClientSecret,
        envGpgPath=envGpgPath,
        port=port,
    )
    return 0


def _cmdAgenda(tzName: str) -> int:
    sched = _buildGoogleSchedule()
    svc = CompositeScheduleService(sched)
    today = datetime.now(ZoneInfo(tzName)).date()
    events, tasks = asyncio.run(svc.getDailyAgenda(today, tzName))
    print(f"Agenda for {today.isoformat()} ({tzName}):")
    for ev in events:
        tStr = ev.startAt.astimezone(ZoneInfo(tzName)).strftime("%H:%M")
        print(f"- {tStr} {ev.title}")
    print("Tasks:")
    for t in tasks:
        print(f"- [{t.externalId}] {t.title}")
    return 0


def _cmdTasks() -> int:
    sched = _buildGoogleSchedule()
    tasks = asyncio.run(sched.listTasks(includeCompleted=False))
    for t in tasks:
        print(f"- [{t.externalId}] {t.title}")
    return 0


def _cmdAddEvent(title: str, startIso: str, endIso: str, location: str) -> int:
    sched = _buildGoogleSchedule()
    ev = ScheduleEvent(
        externalId="",
        source="google_calendar:primary",
        title=title,
        startAt=datetime.fromisoformat(startIso),
        endAt=datetime.fromisoformat(endIso),
        domainTag="personal",
        location=location,
    )
    created = asyncio.run(sched.createEvent(ev))
    print(f"Created event [{created.externalId}]: {created.title}")
    return 0


def _cmdAddTask(title: str, notes: str) -> int:
    sched = _buildGoogleSchedule()
    created = asyncio.run(sched.createTask(TaskItem(externalId="", title=title, notes=notes)))
    print(f"Created task [{created.externalId}]: {created.title}")
    return 0


def _cmdRunSpoke(
    profilesDir: Path,
    profileName: str,
    port: int,
    allowLoopback: bool,
    enableTelegramT2: bool = False,
) -> int:
    profile = loadProfileByName(profilesDir, profileName)
    host = "127.0.0.1" if allowLoopback else resolveTailscaleBindIp()
    token = os.environ.get("SPOKE_AUTH_TOKEN", "").strip() or secrets.token_urlsafe(32)
    approvalHandler = None
    if enableTelegramT2:
        cfg = loadSecretConfigFromEnv()
        if not cfg.telegramBotToken or not cfg.allowedTelegramUserId:
            raise RuntimeError("Telegram T2 approval requires TELEGRAM_BOT_TOKEN and ALLOWED_TELEGRAM_USER_ID")
        tg = TelegramAdapter(
            botToken=cfg.telegramBotToken,
            allowedUserId=cfg.allowedTelegramUserId,
        )
        approvalHandler = tg.createApprovalHandler(
            chatId=cfg.allowedTelegramUserId,
            pollCallbacks=True,
        )

    engine = SpokePolicyEngine(
        profile=profile,
        allowedRoots=(Path.cwd(),),
        approvalHandler=approvalHandler,
    )
    spoke = TailscaleMcpSpoke(policyEngine=engine, authToken=token)
    server = createSpokeHttpServer(
        host=host,
        port=port,
        spoke=spoke,
        allowLoopbackForTest=allowLoopback,
    )
    print(f"Listening on http://{host}:{server.server_address[1]}/mcp (profile={profile.name})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


def _cmdRunBot(profilesDir: Path, profileName: str, dbPath: Path, disableAgyCli: bool = False) -> int:
    cfg = loadSecretConfigFromEnv()
    if not cfg.telegramBotToken or not cfg.allowedTelegramUserId or not cfg.openGatewayApiKey:
        raise RuntimeError("Missing Telegram or OpenGateway secrets; launch via `envrun`.")
    profile = loadProfileByName(profilesDir, profileName)
    sched = _buildGoogleSchedule()
    agyDisabled = disableAgyCli or os.environ.get("MYSECRETARY_DISABLE_AGY_CLI", "").strip() in {
        "1",
        "true",
        "yes",
    }
    with MemoryStore(dbPath) as store:
        store.initSchema()
        guard = BudgetGuard(store)
        ogw = OpenGatewayAdapter(
            apiKey=cfg.openGatewayApiKey,
            budgetGuard=guard,
            baseUrl=cfg.openGatewayBaseUrl,
        )
        agy = None if agyDisabled else AgyCliAdapter(budgetGuard=guard)
        router = ModelRouter(budgetGuard=guard, openGateway=ogw, agyCli=agy)
        chat = TelegramAdapter(
            botToken=cfg.telegramBotToken,
            allowedUserId=cfg.allowedTelegramUserId,
            memoryStore=store,
        )
        handler = SecretaryBotHandler(
            chatPort=chat,
            schedulePort=sched,
            memoryStore=store,
            budgetGuard=guard,
            modelPort=router,
            profile=profile,
        )
        asyncio.run(chat.startPolling(handler.handleMessage))
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(prog="mySecretary")
    sub = parser.add_subparsers(dest="command", required=True)

    initParser = sub.add_parser("init-db", help="Initialize SQLite WAL schema")
    initParser.add_argument("--db", type=Path, default=Path("data/secretary.db"))

    profParser = sub.add_parser("validate-profiles", help="Validate TOML environment profiles")
    profParser.add_argument("--dir", type=Path, default=Path("profiles"))

    docParser = sub.add_parser("doctor", help="Check runtime tools, profiles, and env key names")
    docParser.add_argument("--dir", type=Path, default=Path("profiles"))

    bootParser = sub.add_parser("oauth-bootstrap", help="Mint GOOGLE_OAUTH_REFRESH_TOKEN into .env.gpg")
    bootParser.add_argument("--env-gpg", type=Path, default=Path.home() / "workspace/.env.gpg")
    bootParser.add_argument("--port", type=int, default=0)

    agendaParser = sub.add_parser("agenda", help="Print today's agenda from SchedulePort")
    agendaParser.add_argument("--tz", default="Asia/Seoul")

    sub.add_parser("tasks", help="List open Google Tasks")

    evParser = sub.add_parser("add-event", help="Create a Google Calendar event")
    evParser.add_argument("--title", required=True)
    evParser.add_argument("--start", required=True, help="ISO-8601 timestamp")
    evParser.add_argument("--end", required=True, help="ISO-8601 timestamp")
    evParser.add_argument("--location", default="")

    tskParser = sub.add_parser("add-task", help="Create a Google Task")
    tskParser.add_argument("--title", required=True)
    tskParser.add_argument("--notes", default="")

    spokeParser = sub.add_parser("run-spoke", help="Run Tailscale-only MCP Spoke")
    spokeParser.add_argument("--dir", type=Path, default=Path("profiles"))
    spokeParser.add_argument("--profile", default="personal")
    spokeParser.add_argument("--port", type=int, default=8765)
    spokeParser.add_argument("--allow-loopback-test", action="store_true")
    spokeParser.add_argument("--enable-telegram-t2", action="store_true")

    botParser = sub.add_parser("run-bot", help="Run @kiloybot Telegram Long-Polling Hub")
    botParser.add_argument("--dir", type=Path, default=Path("profiles"))
    botParser.add_argument("--profile", default="personal")
    botParser.add_argument("--db", type=Path, default=Path("data/secretary.db"))
    botParser.add_argument("--no-agy-cli", action="store_true", help="Disable local agy CLI (Split-Plane Cloud Hub)")

    args = parser.parse_args(argv)
    if args.command == "init-db":
        return _cmdInitDb(args.db)
    if args.command == "validate-profiles":
        return _cmdValidateProfiles(args.dir)
    if args.command == "doctor":
        return _cmdDoctor(args.dir)
    if args.command == "oauth-bootstrap":
        return _cmdOAuthBootstrap(args.env_gpg, args.port)
    if args.command == "agenda":
        return _cmdAgenda(args.tz)
    if args.command == "tasks":
        return _cmdTasks()
    if args.command == "add-event":
        return _cmdAddEvent(args.title, args.start, args.end, args.location)
    if args.command == "add-task":
        return _cmdAddTask(args.title, args.notes)
    if args.command == "run-spoke":
        return _cmdRunSpoke(
            args.dir, args.profile, args.port, args.allow_loopback_test, args.enable_telegram_t2
        )
    if args.command == "run-bot":
        return _cmdRunBot(args.dir, args.profile, args.db, args.no_agy_cli)
    return 2


if __name__ == "__main__":
    sys.exit(main())
