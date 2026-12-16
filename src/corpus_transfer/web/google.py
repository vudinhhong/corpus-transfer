"""Sign in with Google (OpenID Connect, authorization code flow).

The administrator creates an OAuth client ("Web application") in the Google Cloud console, adds
``<public address>/auth/google/callback`` as an authorised redirect URI, and enters the client id and
secret in Administration → Server settings. The account is found by its verified email.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.send"


class GoogleError(Exception):
    """Google did not confirm who the user is."""


def auth_url(client_id: str, redirect_uri: str, state: str, login_hint: str = "", fresh: bool = False,
             gmail: bool = False) -> str:
    """``fresh`` asks Google to check the user again, even with a live Google session (max_age=0).
    ``gmail`` asks for permission to send mail as the account, with a refresh token kept by the server."""
    q = {"client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
         "scope": "openid email profile", "state": state, "prompt": "select_account"}
    if gmail:
        q.update(scope=f"openid email {GMAIL_SCOPE}", access_type="offline", prompt="consent select_account")
    if login_hint:
        q["login_hint"] = login_hint
    if fresh:
        q["max_age"] = "0"
    return AUTH_URL + "?" + urllib.parse.urlencode(q)


def _json(req: urllib.request.Request) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310 (fixed https URLs)
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8"))
            msg = detail.get("error_description") or detail.get("error") or str(e)
        except ValueError:
            msg = str(e)
        raise GoogleError(f"Google answered: {msg}") from e
    except (OSError, ValueError) as e:
        raise GoogleError(f"Google could not be reached: {e}") from e


def _token(fields: dict[str, str]) -> dict[str, Any]:
    tok = _json(urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(fields).encode(), method="POST",
                                       headers={"Content-Type": "application/x-www-form-urlencoded"}))
    if "access_token" not in tok:
        raise GoogleError("Google returned no access token")
    return tok


def _exchange(client_id: str, secret: str, code: str, redirect_uri: str) -> dict[str, Any]:
    return _token({"code": code, "client_id": client_id, "client_secret": secret, "redirect_uri": redirect_uri,
                   "grant_type": "authorization_code"})


def fetch_mail_grant(client_id: str, secret: str, code: str, redirect_uri: str) -> dict[str, str]:
    """After the administrator allowed sending mail: the account's email and the refresh token."""
    tok = _exchange(client_id, secret, code, redirect_uri)
    if GMAIL_SCOPE not in str(tok.get("scope", "")).split():
        raise GoogleError("permission to send mail was not given (tick it on Google's consent screen)")
    if not tok.get("refresh_token"):
        raise GoogleError("Google returned no refresh token; remove this app's access in your Google account "
                          "and connect again")
    info = _json(urllib.request.Request(USERINFO_URL, headers={"Authorization": f"Bearer {tok['access_token']}"}))
    if not info.get("email"):
        raise GoogleError("Google returned no email for this account")
    return {"email": str(info["email"]), "refresh_token": str(tok["refresh_token"])}


def gmail_send(client_id: str, secret: str, refresh_token: str, raw: bytes) -> None:
    """Send one RFC 822 message through the Gmail API as the connected account."""
    import base64

    try:
        tok = _token({"client_id": client_id, "client_secret": secret, "refresh_token": refresh_token,
                      "grant_type": "refresh_token"})
    except GoogleError as e:
        raise GoogleError(f"{e} (the connection may have been revoked or expired: connect the account again)") from e
    body = json.dumps({"raw": base64.urlsafe_b64encode(raw).decode()}).encode()
    _json(urllib.request.Request(GMAIL_SEND_URL, data=body, method="POST",
                                 headers={"Authorization": f"Bearer {tok['access_token']}",
                                          "Content-Type": "application/json"}))


def fetch_profile(client_id: str, secret: str, code: str, redirect_uri: str) -> dict[str, Any]:
    """Trade the code for a token, then read the user's email and name."""
    tok = _exchange(client_id, secret, code, redirect_uri)
    info = _json(urllib.request.Request(USERINFO_URL, headers={"Authorization": f"Bearer {tok['access_token']}"}))
    if not info.get("email") or not info.get("email_verified"):
        raise GoogleError("this Google account has no verified email")
    return {"email": str(info["email"]), "name": str(info.get("name") or "").strip(), "sub": str(info.get("sub", ""))}
