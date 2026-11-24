"""Unit tests for Unit 3 Tailscale MCP Spoke, fixed T2 actions, O_NOFOLLOW, and RPC errors."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from adapters.deviceSpokeClient import DeviceSpokeClient
from adapters.spokePolicy import (
    SpokePolicyEngine,
    SpokePolicyError,
    isSensitivePath,
    validateBindAddress,
)
from adapters.tailscaleMcpSpoke import TailscaleMcpSpoke, createSpokeHttpServer
from core.memoryStore import MemoryStore
from core.models import PolicyTier
from core.profileLoader import loadProfileByName

PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"


def testBindAddressValidationRejectsWildcardAndPublicIps() -> None:
    assert validateBindAddress("100.100.42.10") == "100.100.42.10"
    assert validateBindAddress("fd7a:115c:a1e0::1") == "fd7a:115c:a1e0::1"
    assert validateBindAddress("127.0.0.1", allowLoopbackForTest=True) == "127.0.0.1"

    for bad in ("0.0.0.0", "::", "8.8.8.8", "192.168.1.50", "127.0.0.1"):
        with pytest.raises(ValueError):
            validateBindAddress(bad)


def testPolicyDeniesArbitraryCommandsSchoolT1T2AndSensitivePaths(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "notes.txt").write_text("hello", encoding="utf-8")

    # Symlink escape pointing to ~/.gnupg must be blocked
    gnupgEscape = root / "leak_link"
    gnupgEscape.symlink_to(Path.home() / ".gnupg")
    assert isSensitivePath(str(gnupgEscape)) is True

    school = loadProfileByName(PROFILES_DIR, "schoolExample")
    schoolEngine = SpokePolicyEngine(profile=school, allowedRoots=(root,))
    assert schoolEngine.authorize("getSystemHealth", {}) == PolicyTier.T0_READONLY
    with pytest.raises(SpokePolicyError):
        schoolEngine.authorize("sendDesktopNotification", {"body": "hi"})
    with pytest.raises(SpokePolicyError):
        schoolEngine.authorize("runFixedAction", {"action": "git_diff_stat"})

    personal = loadProfileByName(PROFILES_DIR, "personal")
    noHandler = SpokePolicyEngine(profile=personal, allowedRoots=(root,), approvalHandler=None)
    with pytest.raises(SpokePolicyError, match="requires an approvalHandler"):
        noHandler.authorize("runFixedAction", {"action": "git_diff_stat"})

    deniedHandler = SpokePolicyEngine(
        profile=personal, allowedRoots=(root,), approvalHandler=lambda *_: False
    )
    with pytest.raises(SpokePolicyError, match="User denied"):
        deniedHandler.authorize("runFixedAction", {"action": "git_diff_stat"})

    approvedHandler = SpokePolicyEngine(
        profile=personal, allowedRoots=(root,), approvalHandler=lambda *_: True
    )
    # Arbitrary command tool no longer exists; unknown actions & non-allowlisted units rejected
    with pytest.raises(SpokePolicyError):
        approvedHandler.authorize("runGatedCommand", {"argv": ["git", "-c", "core.pager=id", "status"]})
    with pytest.raises(SpokePolicyError):
        approvedHandler.authorize("runFixedAction", {"action": "bash_exec"})
    with pytest.raises(SpokePolicyError):
        approvedHandler.authorize(
            "runFixedAction", {"action": "systemctl_status_user", "unit": "sshd.service"}
        )
    with pytest.raises(SpokePolicyError):
        approvedHandler.authorize("runFixedAction", {"action": "git_log_recent", "limit": 999})
    with pytest.raises(SpokePolicyError):
        approvedHandler.authorize("searchWorkspace", {"query": "x", "root": "/etc"})

    assert (
        approvedHandler.authorize(
            "runFixedAction", {"action": "git_diff_stat", "cwd": str(root)}
        )
        == PolicyTier.T2_ASK
    )
    assert (
        approvedHandler.authorize(
            "runFixedAction",
            {"action": "systemctl_status_user", "unit": "mySecretaryHub.service"},
        )
        == PolicyTier.T2_ASK
    )


def testLiveLoopbackSpokeAuthBodyLimitSymlinkSkipAndGenericErrors(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "readme.md").write_text("robotics schedule ok\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=should_never_appear\n", encoding="utf-8")
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("robotics SECRET_OUTSIDE_SYMLINK\n", encoding="utf-8")
    (ws / "evil_symlink.txt").symlink_to(outside)

    personal = loadProfileByName(PROFILES_DIR, "personal")
    engine = SpokePolicyEngine(profile=personal, allowedRoots=(ws,), approvalHandler=lambda *_: False)
    spoke = TailscaleMcpSpoke(policyEngine=engine, authToken="test-bearer-token-123")
    server = createSpokeHttpServer(
        host="127.0.0.1",
        port=0,
        spoke=spoke,
        allowLoopbackForTest=True,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        baseUrl = f"http://127.0.0.1:{port}"
        # 1. Missing Bearer token -> 401
        reqUnauth = urllib.request.Request(
            f"{baseUrl}/mcp",
            data=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc401:
            urllib.request.urlopen(reqUnauth, timeout=5.0)
        assert exc401.value.code == 401

        # 2. Oversized body -> 413
        reqBig = urllib.request.Request(
            f"{baseUrl}/mcp",
            data=b"x" * (70 * 1024),
            headers={"Authorization": "Bearer test-bearer-token-123", "Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc413:
            urllib.request.urlopen(reqBig, timeout=5.0)
        assert exc413.value.code == 413

        # 3. Policy denial returns generic message without leaking internals
        deniedResp = spoke.handleRpcPayload(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "searchWorkspace", "arguments": {"query": "x", "root": "/etc/shadow"}},
            }
        )
        assert deniedResp["error"]["message"] == "Policy denied"

        # 4. Authorized searchWorkspace returns readme.md and skips .env AND symlinks
        with MemoryStore(tmp_path / "client.db") as store:
            store.initSchema()
            client = DeviceSpokeClient(
                endpoints={"laptop": baseUrl},
                authToken="test-bearer-token-123",
                memoryStore=store,
            )
            res = asyncio.run(
                client.invokeTool(
                    "laptop",
                    "searchWorkspace",
                    PolicyTier.T0_READONLY,
                    {"query": "robotics"},
                )
            )
            assert res.status == "COMPLETED"
            matches = res.output["matches"]
            assert len(matches) == 1
            assert matches[0]["file"].endswith("readme.md")

            # 5. Offline desktop endpoint queues into SQLite deviceQueue
            queued = asyncio.run(
                client.invokeTool(
                    "desktop",
                    "getSystemHealth",
                    PolicyTier.T0_READONLY,
                    {},
                )
            )
            assert queued.status == "PENDING_DEVICE_ONLINE"
            assert len(store.drainPendingJobs("desktop")) == 1
    finally:
        server.shutdown()
        server.server_close()
