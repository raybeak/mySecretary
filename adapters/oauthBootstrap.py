"""Zero-disk OAuth 2.0 Desktop loopback bootstrap (PKCE + /dev/shm envlock)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import os
import secrets
import shutil
import subprocess
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
DEFAULT_SCOPES = (
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/tasks",
)

TokenExchangeFn = Callable[[dict[str, str]], dict[str, Any]]


def generatePkcePair() -> tuple[str, str]:
    """Return (codeVerifier, S256 codeChallenge) for OAuth 2.0 PKCE."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def buildAuthorizationUrl(
    *,
    clientId: str,
    redirectUri: str,
    state: str,
    codeChallenge: str,
    scopes: tuple[str, ...] = DEFAULT_SCOPES,
) -> str:
    """Build Google OAuth 2.0 authorization URL requesting offline refresh_token."""
    params = urllib.parse.urlencode(
        {
            "client_id": clientId,
            "redirect_uri": redirectUri,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": codeChallenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{_AUTH_ENDPOINT}?{params}"


def verifyOAuthCallbackParams(
    query: str, *, expectedState: str
) -> str:
    """Validate callback query string using constant-time state check and return code."""
    parsed = urllib.parse.parse_qs(query, keep_blank_values=False)
    if "error" in parsed:
        err = parsed["error"][0]
        raise RuntimeError(f"OAuth authorization denied: {err}")
    gotState = parsed.get("state", [""])[0]
    if not gotState or not hmac.compare_digest(gotState, expectedState):
        raise ValueError("OAuth state mismatch (possible CSRF attempt)")
    code = parsed.get("code", [""])[0]
    if not code:
        raise ValueError("OAuth callback missing authorization code")
    return code


def _defaultExchangeCode(payload: dict[str, str]) -> dict[str, Any]:
    form = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        _TOKEN_ENDPOINT,
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def saveEnvKeyToGpgInMemory(
    *,
    envGpgPath: Path,
    keyName: str,
    keyValue: str,
    recipientsFile: Path | None = None,
) -> None:
    """Merge keyName=keyValue into envGpgPath using RAM /dev/shm only and shred temp file."""
    if not keyValue.strip():
        raise ValueError(f"Refusing to store empty value for {keyName}")
    if "\n" in keyValue or "\r" in keyValue:
        raise ValueError("Secret value must not contain newline characters")

    recipsPath = recipientsFile or (Path.home() / ".config/myos/gpg-recipients")
    if not recipsPath.is_file():
        raise FileNotFoundError(f"GPG recipients file not found: {recipsPath}")

    recipients: list[str] = []
    for rawLine in recipsPath.read_text(encoding="utf-8").splitlines():
        cleaned = rawLine.split("#", 1)[0].strip().replace(" ", "")
        if cleaned:
            recipients.append(cleaned)
    if not recipients:
        raise ValueError(f"No GPG recipients found in {recipsPath}")

    shmDir = Path("/dev/shm")
    if not shmDir.is_dir():
        raise RuntimeError("/dev/shm is unavailable; refusing disk fallback for secrets")

    tmpPath = shmDir / f".mysec_env_{os.getpid()}_{secrets.token_hex(6)}"
    try:
        dec = subprocess.run(
            ["gpg", "--quiet", "--decrypt", str(envGpgPath)],
            check=True,
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        lines = [ln for ln in dec.stdout.splitlines() if ln.strip()]
        updated = False
        newLines: list[str] = []
        prefix = f"{keyName}="
        for ln in lines:
            if ln.startswith(prefix):
                newLines.append(f"{keyName}={keyValue}")
                updated = True
            else:
                newLines.append(ln)
        if not updated:
            newLines.append(f"{keyName}={keyValue}")

        fd = os.open(tmpPath, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, ("\n".join(newLines) + "\n").encode("utf-8"))
        finally:
            os.close(fd)

        cmd = ["gpg", "--yes", "--encrypt", "--armor"]
        for r in recipients:
            cmd.extend(["-r", r])
        cmd.extend(["-o", str(envGpgPath), str(tmpPath)])
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30.0)
        os.chmod(envGpgPath, 0o600)
    finally:
        if tmpPath.exists():
            if shutil.which("shred"):
                subprocess.run(["shred", "-u", str(tmpPath)], check=False)
            else:
                tmpPath.unlink(missing_ok=True)


@dataclass
class _CallbackResult:
    code: str | None = None
    error: str | None = None


def runLoopbackOAuthBootstrap(
    *,
    clientId: str,
    clientSecret: str,
    envGpgPath: Path,
    port: int = 0,
    timeoutSec: float = 180.0,
    exchangeCode: TokenExchangeFn | None = None,
) -> None:
    """Run local 127.0.0.1 loopback OAuth flow and encrypt GOOGLE_OAUTH_REFRESH_TOKEN."""
    verifier, challenge = generatePkcePair()
    state = secrets.token_urlsafe(32)
    result = _CallbackResult()
    done = threading.Event()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            try:
                result.code = verifyOAuthCallbackParams(parsed.query, expectedState=state)
                body = b"Authorization received. You may close this tab."
                self.send_response(200)
            except Exception as exc:
                result.error = str(exc)
                body = b"Authorization failed. Check CLI output."
                self.send_response(400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            done.set()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", port), _Handler)
    actualPort = server.server_address[1]
    redirectUri = f"http://127.0.0.1:{actualPort}/callback"
    authUrl = buildAuthorizationUrl(
        clientId=clientId,
        redirectUri=redirectUri,
        state=state,
        codeChallenge=challenge,
    )

    print("Open this URL in your browser to authorize Google Calendar + Tasks:")
    print(authUrl)

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        if not done.wait(timeout=timeoutSec):
            raise TimeoutError(f"OAuth callback timed out after {timeoutSec}s")
    finally:
        server.shutdown()
        server.server_close()

    if result.error:
        raise RuntimeError(result.error)
    assert result.code is not None

    exchanger = exchangeCode or _defaultExchangeCode
    tokenResp = exchanger(
        {
            "code": result.code,
            "client_id": clientId,
            "client_secret": clientSecret,
            "redirect_uri": redirectUri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        }
    )
    refreshToken = str(tokenResp.get("refresh_token", "")).strip()
    if not refreshToken:
        raise RuntimeError(
            "Google did not return a refresh_token; revoke prior app access and retry with prompt=consent."
        )

    saveEnvKeyToGpgInMemory(
        envGpgPath=envGpgPath,
        keyName="GOOGLE_OAUTH_REFRESH_TOKEN",
        keyValue=refreshToken,
    )
    print(f"Encrypted GOOGLE_OAUTH_REFRESH_TOKEN into {envGpgPath} (zero disk plaintext).")
