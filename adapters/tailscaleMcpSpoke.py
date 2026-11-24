"""Tailscale-only lightweight Streamable HTTP MCP Spoke with O_NOFOLLOW & fixed T2 actions."""

from __future__ import annotations

import hmac
import http.server
import json
import logging
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

from adapters.spokePolicy import (
    TOOL_TIERS,
    SpokePolicyEngine,
    SpokePolicyError,
    buildFixedT2Argv,
    confineToRoots,
    isSensitivePath,
    validateBindAddress,
)
from adapters.telegramAdapter import redactSecrets

logger = logging.getLogger(__name__)
MAX_REQUEST_BYTES = 64 * 1024


def resolveTailscaleBindIp() -> str:
    """Resolve local tailscale0 IPv4 address via `tailscale ip -4`."""
    proc = subprocess.run(
        ["tailscale", "ip", "-4"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=True,
        shell=False,
    )
    ip = proc.stdout.strip().splitlines()[0].strip()
    return validateBindAddress(ip, allowLoopbackForTest=False)


def _safeReadWorkspaceFile(fpath: Path, *, maxBytes: int = 256 * 1024) -> str | None:
    """Read a regular non-symlink file safely using O_NOFOLLOW + fstat."""
    if fpath.is_symlink() or isSensitivePath(str(fpath)):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(fpath, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > maxBytes:
            return None
        with os.fdopen(fd, "r", encoding="utf-8", errors="ignore") as fh:
            fd = -1  # Ownership transferred to fdopen
            return fh.read()
    finally:
        if fd >= 0:
            os.close(fd)


class TailscaleMcpSpoke:
    """Executes policy-gated local tools over Tailscale HTTP JSON-RPC 2.0."""

    def __init__(
        self,
        *,
        policyEngine: SpokePolicyEngine,
        authToken: str,
    ) -> None:
        if not authToken.strip():
            raise ValueError("Spoke authToken must be non-empty")
        self.policy = policyEngine
        self._authToken = authToken.strip()

    def verifyAuthHeader(self, headerValue: str | None) -> bool:
        """Constant-time Bearer token check."""
        if not headerValue or not headerValue.startswith("Bearer "):
            return False
        candidate = headerValue[len("Bearer ") :].strip()
        return hmac.compare_digest(candidate, self._authToken)

    def listTools(self) -> list[dict[str, Any]]:
        """Expose tools permitted by the active profile ceiling."""
        tools: list[dict[str, Any]] = []
        for name, tier in TOOL_TIERS.items():
            if int(tier) <= int(self.policy.profile.policyTierCeiling):
                tools.append({"name": name, "tier": tier.name})
        return tools

    def callTool(self, toolName: str, args: dict[str, Any]) -> dict[str, Any]:
        """Authorize and execute a spoke tool safely."""
        self.policy.authorize(toolName, args)

        if toolName == "getSystemHealth":
            load1, load5, load15 = os.getloadavg()
            memTotalKb = 0
            memAvailKb = 0
            meminfo = Path("/proc/meminfo")
            if meminfo.is_file():
                for line in meminfo.read_text(encoding="utf-8").splitlines():
                    if line.startswith("MemTotal:"):
                        memTotalKb = int(line.split()[1])
                    elif line.startswith("MemAvailable:"):
                        memAvailKb = int(line.split()[1])
            return {
                "loadAvg": [round(load1, 2), round(load5, 2), round(load15, 2)],
                "memTotalMiB": round(memTotalKb / 1024, 1),
                "memAvailableMiB": round(memAvailKb / 1024, 1),
            }

        if toolName == "getSwayContext":
            if not shutil.which("swaymsg"):
                return {"available": False, "workspaces": []}
            proc = subprocess.run(
                ["swaymsg", "-t", "get_workspaces"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5.0,
                shell=False,
            )
            if proc.returncode != 0:
                return {"available": False}
            ws = json.loads(proc.stdout)
            focused = [w.get("name") for w in ws if w.get("focused")]
            return {"available": True, "focused": focused, "count": len(ws)}

        if toolName == "getRepoStatus":
            repoPath = confineToRoots(
                str(args.get("repoPath") or self.policy.allowedRoots[0]),
                self.policy.allowedRoots,
            )
            proc = subprocess.run(
                ["git", "-C", str(repoPath), "status", "--short", "--branch"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
            )
            return {
                "repoPath": str(repoPath),
                "returncode": proc.returncode,
                "status": redactSecrets(proc.stdout[:2000]),
            }

        if toolName == "searchWorkspace":
            query = str(args.get("query", "")).strip()
            if not query:
                raise ValueError("searchWorkspace requires non-empty query")
            root = confineToRoots(
                str(args.get("root") or self.policy.allowedRoots[0]),
                self.policy.allowedRoots,
            )
            matches: list[dict[str, Any]] = []
            maxMatches = min(int(args.get("limit", 20)), 50)
            qLower = query.lower()
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in {".git", ".venv", "__pycache__", "node_modules"}
                    and not Path(dirpath, d).is_symlink()
                    and not isSensitivePath(os.path.join(dirpath, d))
                ]
                for fname in filenames:
                    fpath = Path(dirpath) / fname
                    content = _safeReadWorkspaceFile(fpath)
                    if content is None:
                        continue
                    for idx, line in enumerate(content.splitlines(), start=1):
                        if qLower in line.lower():
                            matches.append(
                                {
                                    "file": str(fpath),
                                    "line": idx,
                                    "snippet": redactSecrets(line[:160]),
                                }
                            )
                            if len(matches) >= maxMatches:
                                return {"matches": matches}
            return {"matches": matches}

        if toolName == "sendDesktopNotification":
            title = str(args.get("title", "mySecretary"))[:120]
            body = redactSecrets(str(args.get("body", ""))[:400])
            if not shutil.which("notify-send"):
                return {"sent": False}
            proc = subprocess.run(
                ["notify-send", "--", title, body],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5.0,
                shell=False,
            )
            return {"sent": proc.returncode == 0}

        if toolName == "clipboardSync":
            if shutil.which("wl-paste"):
                proc = subprocess.run(
                    ["wl-paste", "--no-newline"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    shell=False,
                )
                return {"clipboard": redactSecrets(proc.stdout[:1000])}
            return {"clipboard": "", "available": False}

        if toolName == "runFixedAction":
            action = str(args.get("action", "")).strip()
            argv, cwd = buildFixedT2Argv(action, args, self.policy.allowedRoots)
            proc = subprocess.run(
                argv,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15.0,
                shell=False,
            )
            return {
                "action": action,
                "returncode": proc.returncode,
                "stdout": redactSecrets(proc.stdout[:4000]),
                "stderr": redactSecrets(proc.stderr[:1000]),
            }

        raise SpokePolicyError("Unhandled tool")

    def handleRpcPayload(self, req: dict[str, Any]) -> dict[str, Any]:
        """Handle a parsed JSON-RPC 2.0 request without leaking raw exception strings."""
        reqId = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": reqId, "result": {"tools": self.listTools()}}

        if method == "tools/call":
            toolName = str(params.get("name", ""))
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": reqId,
                    "error": {"code": -32602, "message": "Invalid arguments"},
                }
            try:
                result = self.callTool(toolName, args)
                return {"jsonrpc": "2.0", "id": reqId, "result": result}
            except SpokePolicyError as exc:
                logger.warning("Spoke policy denied %s: %s", toolName, redactSecrets(str(exc)))
                return {
                    "jsonrpc": "2.0",
                    "id": reqId,
                    "error": {"code": -32003, "message": "Policy denied"},
                }
            except Exception as exc:
                logger.warning("Spoke tool error %s: %s", toolName, redactSecrets(str(exc)))
                return {
                    "jsonrpc": "2.0",
                    "id": reqId,
                    "error": {"code": -32000, "message": "Internal spoke error"},
                }

        return {
            "jsonrpc": "2.0",
            "id": reqId,
            "error": {"code": -32601, "message": "Method not found"},
        }


def createSpokeHttpServer(
    *,
    host: str,
    port: int,
    spoke: TailscaleMcpSpoke,
    allowLoopbackForTest: bool = False,
) -> http.server.ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound strictly to a validated Tailscale IP."""
    safeHost = validateBindAddress(host, allowLoopbackForTest=allowLoopbackForTest)

    class _SpokeHandler(http.server.BaseHTTPRequestHandler):
        def _writeJson(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._writeJson(200, {"status": "ok"})
                return
            self._writeJson(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/mcp":
                self._writeJson(404, {"error": "not found"})
                return
            if not spoke.verifyAuthHeader(self.headers.get("Authorization")):
                self._writeJson(401, {"error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._writeJson(400, {"error": "invalid content-length"})
                return
            if length <= 0 or length > MAX_REQUEST_BYTES:
                status = 413 if length > MAX_REQUEST_BYTES else 400
                self._writeJson(status, {"error": "invalid or oversized payload"})
                return

            body = self.rfile.read(length)
            try:
                req = json.loads(body.decode("utf-8"))
            except json.JSONDecodeError:
                self._writeJson(400, {"error": "invalid json"})
                return

            resp = spoke.handleRpcPayload(req)
            self._writeJson(200, resp)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    return http.server.ThreadingHTTPServer((safeHost, port), _SpokeHandler)
