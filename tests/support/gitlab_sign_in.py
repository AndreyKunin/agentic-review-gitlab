"""A person signs in to GitLab in a browser and consents, and the agent's app exchanges the code with PKCE
S256 (design §5.9): the OAuth round trip a coding agent's app makes, scripted against a real GitLab. Used by
the Tier 3 recorder and by the integration suite (test plan §5.1). Nothing it handles is printed: the password
and the tokens stay with the caller.
"""

import base64
import hashlib
import html
import re
import secrets
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

SCOPE = "read_user"


class SignInFailed(Exception):
    """What went wrong, without a password or a token."""


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def sign_in(url: str, username: str, password: str, client_id: str, redirect_uri: str) -> dict[str, Any]:
    """GitLab's token answer (``access_token``, ``refresh_token``, ``scope``, ``expires_in``) for
    ``username``, signed in with the form, consenting to the application ``client_id``."""
    with httpx.Client(base_url=url, timeout=None) as browser:  # no time limit: the answer decides
        page = browser.get("/users/sign_in").text
        found = re.search(r'name="authenticity_token" value="([^"]+)"', page)
        if found is None:
            raise SignInFailed("GitLab's sign-in page has no form token")
        signed = browser.post(
            "/users/sign_in",
            data={
                "authenticity_token": html.unescape(found.group(1)),
                "user[login]": username,
                "user[password]": password,
                "user[remember_me]": "0",
            },
        )
        if signed.status_code != 302 or "sign_in" in signed.headers.get("location", ""):
            raise SignInFailed(f"{username} could not sign in: check the password")
        verifier, challenge = pkce()
        query = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "state": secrets.token_urlsafe(8),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        answer = browser.get("/oauth/authorize?" + urlencode(query))
        if answer.status_code == 200:  # the consent page: submit the form that is not the deny (DELETE) form
            for form in re.findall(
                r'<form[^>]*action="/oauth/authorize"[^>]*>(.*?)</form>', answer.text, re.S
            ):
                fields: dict[str, str] = {}
                for tag in re.findall(r"<input[^>]*>", form):
                    named = re.search(r'name="([^"]+)"', tag)
                    valued = re.search(r'value="([^"]*)"', tag)
                    if named:
                        fields[html.unescape(named.group(1))] = (
                            html.unescape(valued.group(1)) if valued else ""
                        )
                if fields.get("_method") != "delete":
                    answer = browser.post("/oauth/authorize", data=fields)
                    break
        code = parse_qs(urlsplit(answer.headers.get("location", "")).query).get("code", [""])[0]
        if not code:
            raise SignInFailed(f"no authorization code for {username} (HTTP {answer.status_code})")
        exchanged = browser.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": verifier,
            },
        )
        if exchanged.status_code != 200:
            raise SignInFailed(f"the code exchange for {username} failed: HTTP {exchanged.status_code}")
        tokens: dict[str, Any] = exchanged.json()
        return tokens
