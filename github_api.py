"""
GitHub sign-in + repository helpers for the hosted version of Q-Tomate.

What lives here:
  * the OAuth "web flow" (sign in with GitHub) - stateless, HMAC-signed `state`
  * small GitHub API calls (who is this user, can they push to the repo,
    read a file for the duplicate pre-check)
  * cloning the target repo into a throwaway folder using the signed-in
    user's OWN token, so every branch/commit/push is attributed to them
  * redaction, so a token can never end up in an error message on screen

Nothing here talks to Streamlit, which keeps it easy to test.
"""
import base64
import hashlib
import hmac
import os
import secrets as _secrets
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode

import requests

GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_API = "https://api.github.com"
HTTP_TIMEOUT = 20


class GitHubError(Exception):
    """A GitHub sign-in / API / clone problem with a message safe to show."""


class SettingsError(Exception):
    """Required secrets are missing or malformed."""


# --------------------------------------------------------------------------
# Settings (read from Streamlit secrets by the app, passed in as a dict)
# --------------------------------------------------------------------------

@dataclass
class Settings:
    client_id: str
    client_secret: str
    redirect_uri: str
    repo: str                      # "owner/name" - the repo the YAML files live in
    state_secret: str
    allowed_users: list = field(default_factory=list)  # lowercase logins; empty = anyone with push access
    scope: str = "repo"


def load_settings(github_secrets):
    """Build Settings from the [github] table of the Streamlit secrets."""
    data = dict(github_secrets or {})
    required = ["client_id", "client_secret", "redirect_uri", "repo"]
    missing = [k for k in required if not str(data.get(k, "")).strip()]
    if missing:
        raise SettingsError(
            "Missing required secret(s) in the [github] section: " + ", ".join(missing)
        )
    repo = str(data["repo"]).strip().strip("/")
    if repo.count("/") != 1:
        raise SettingsError('Secret "repo" must look like "owner/name".')
    allowed = data.get("allowed_users") or []
    if isinstance(allowed, str):
        allowed = [a for a in allowed.replace(",", " ").split() if a]
    return Settings(
        client_id=str(data["client_id"]).strip(),
        client_secret=str(data["client_secret"]).strip(),
        redirect_uri=str(data["redirect_uri"]).strip(),
        repo=repo,
        # Falls back to the client secret so the app still works if
        # state_secret was left out - but a dedicated value is better.
        state_secret=str(data.get("state_secret") or data["client_secret"]).strip(),
        allowed_users=[str(a).strip().lower() for a in allowed],
        scope=str(data.get("scope") or "repo").strip(),
    )


# --------------------------------------------------------------------------
# Signed, expiring `state` value (CSRF protection for the OAuth redirect).
# A Streamlit session does NOT survive the round trip to github.com, so the
# state cannot live in session memory - it is signed instead.
# --------------------------------------------------------------------------

def make_state(secret, now=None):
    ts = str(int(now if now is not None else time.time()))
    nonce = _secrets.token_urlsafe(12)
    msg = f"{nonce}.{ts}"
    sig = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{msg}.{sig}"


def verify_state(state, secret, max_age=900, now=None):
    try:
        nonce, ts, sig = str(state).split(".")
        expected = hmac.new(secret.encode(), f"{nonce}.{ts}".encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected):
            return False
        age = (now if now is not None else time.time()) - int(ts)
        return 0 <= age <= max_age
    except (ValueError, TypeError):
        return False


def authorize_url(settings, state):
    query = urlencode({
        "client_id": settings.client_id,
        "redirect_uri": settings.redirect_uri,
        "scope": settings.scope,
        "state": state,
        "allow_signup": "false",
    })
    return f"{GITHUB_AUTHORIZE_URL}?{query}"


# --------------------------------------------------------------------------
# OAuth + API calls
# --------------------------------------------------------------------------

def _api_headers(token, accept="application/vnd.github+json"):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }


def exchange_code_for_token(settings, code):
    try:
        resp = requests.post(
            GITHUB_TOKEN_URL,
            data={
                "client_id": settings.client_id,
                "client_secret": settings.client_secret,
                "code": code,
                "redirect_uri": settings.redirect_uri,
            },
            headers={"Accept": "application/json"},
            timeout=HTTP_TIMEOUT,
        )
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        raise GitHubError(f"Could not reach GitHub to finish signing in: {e}")
    token = data.get("access_token")
    if not token:
        reason = data.get("error_description") or data.get("error") or "unknown error"
        raise GitHubError(f"GitHub did not complete the sign-in: {reason}. Please try again.")
    return token


def fetch_user(token):
    try:
        resp = requests.get(f"{GITHUB_API}/user", headers=_api_headers(token), timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        raise GitHubError(f"Could not reach GitHub: {e}")
    if resp.status_code != 200:
        raise GitHubError(f"GitHub rejected the sign-in (HTTP {resp.status_code}).")
    return resp.json()


def check_repo_access(token, slug):
    """
    Returns (ok, reason). ok is True only if this user can PUSH to the repo -
    that is the gate for using the tool. reason is one of: "ok", "no_access",
    "sso", "read_only".
    """
    try:
        resp = requests.get(f"{GITHUB_API}/repos/{slug}", headers=_api_headers(token), timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        raise GitHubError(f"Could not reach GitHub: {e}")
    if resp.status_code == 200:
        perms = resp.json().get("permissions") or {}
        return (True, "ok") if perms.get("push") else (False, "read_only")
    if resp.status_code == 403 and resp.headers.get("X-GitHub-SSO"):
        return False, "sso"
    if resp.status_code in (403, 404):
        return False, "no_access"
    if resp.status_code == 401:
        raise GitHubError("GitHub rejected your sign-in token. Please sign out and sign in again.")
    raise GitHubError(f"Unexpected response from GitHub while checking repo access (HTTP {resp.status_code}).")


def fetch_repo_file(slug, path, ref, token):
    """Raw bytes of one file at a branch, or None if it can't be read.
    Used only for the 'already exists' pre-check; failures are not fatal."""
    try:
        resp = requests.get(
            f"{GITHUB_API}/repos/{slug}/contents/{quote(path)}",
            params={"ref": ref},
            headers=_api_headers(token, accept="application/vnd.github.raw+json"),
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException:
        return None
    return resp.content if resp.status_code == 200 else None


def sign_in_with_code(settings, code):
    """
    Whole sign-in step after GitHub redirects back: code -> token -> user,
    then the authorization checks. Returns (token, user). Raises GitHubError
    with a friendly message if the person may not use the tool.
    """
    token = exchange_code_for_token(settings, code)
    user = fetch_user(token)
    login = str(user.get("login", ""))

    if settings.allowed_users and login.lower() not in settings.allowed_users:
        raise GitHubError(f"@{login} is not on this app's allow-list. Ask the app owner to add you.")

    ok, reason = check_repo_access(token, settings.repo)
    if not ok:
        messages = {
            "read_only": f"@{login} can read `{settings.repo}` but cannot push to it. Write access is required.",
            "sso": (
                f"`{settings.repo}` is behind SAML single sign-on. On the GitHub authorization page, "
                "click 'Authorize' next to your organization, then sign in again."
            ),
            "no_access": (
                f"@{login} has no access to `{settings.repo}`. If you are in the organization, make sure "
                "the organization has approved this OAuth app, then sign in again."
            ),
        }
        raise GitHubError(messages.get(reason, "Access check failed."))
    return token, user


# --------------------------------------------------------------------------
# Git over HTTPS with the user's own token
# --------------------------------------------------------------------------

def git_auth_env(token):
    """
    Environment that makes git send the token on every HTTPS request, without
    putting it on the command line (where other processes could see it) and
    without ever prompting.
    """
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraheader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
    }


def redact(text, secrets_to_hide):
    """Remove tokens (and their base64 form) from any text before showing it."""
    out = str(text)
    for secret in secrets_to_hide:
        if not secret:
            continue
        out = out.replace(secret, "***")
        out = out.replace(base64.b64encode(f"x-access-token:{secret}".encode()).decode(), "***")
    return out


def commit_identity(user):
    """Name/email used for the commit: the signed-in person, via GitHub's
    private noreply address so no real email is exposed."""
    login = str(user.get("login", "unknown"))
    name = user.get("name") or login
    email = f"{user.get('id')}+{login}@users.noreply.github.com"
    return name, email


def clone_repo(slug, branch, dest, token, identity, clone_url=None):
    """Shallow-clone the repo into `dest` and set the commit identity.
    clone_url exists only so tests can clone from a local folder."""
    url = clone_url or f"https://github.com/{slug}.git"
    env = {**os.environ, **git_auth_env(token)}
    try:
        result = subprocess.run(
            ["git", "clone", "--depth", "1", "--branch", branch, url, str(dest)],
            capture_output=True, text=True, env=env,
        )
    except FileNotFoundError:
        raise GitHubError(
            "git is not installed on the server. Add a file named packages.txt "
            "containing the single word 'git' to the app's repository and reboot."
        )
    if result.returncode != 0:
        detail = redact((result.stderr or result.stdout).strip(), [token])
        hint = ""
        low = detail.lower()
        if any(k in low for k in ("could not read username", "authentication failed", "invalid credentials", "repository not found", "403", "401")):
            hint = ("\n\nYour GitHub session may have expired, or you may not have access to this "
                    "repository. Try signing out and signing in again.")
        elif "remote branch" in low and "not found" in low:
            hint = f"\n\nThe branch '{branch}' doesn't exist in {slug}. Check BASE_BRANCH in config.py."
        raise GitHubError(f"Could not clone {slug} (branch '{branch}'):\n{detail}{hint}")

    name, email = identity
    for key, value in (("user.name", name), ("user.email", email)):
        subprocess.run(["git", "config", key, value], cwd=str(dest), check=True, capture_output=True)
    return Path(dest)
