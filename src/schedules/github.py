"""A read-only GitHub REST client, and the snapshot the gate reads through it.

The client can only ``GET`` paths under ``/repos/<repository>/`` and follows ``Link: rel="next"``
pages on ``api.github.com``. It never follows an HTTP redirect: urllib would send the
``Authorization`` header to whatever ``Location`` names, so a 3xx answer is an error, and the
header is also added as one that urllib keeps off any redirect. Its token comes from a provider called once per client; the default
provider reads the fine-grained token from the macOS keychain item ``agents-autodev-github``
(account ``WonderMr``), never the ``gh`` token. The token is kept in memory only: it is never
printed, logged, put into an exception or written to a record.

``read`` is for a caller that asks for the same path again and again: it sends the validators of
the last answer, and GitHub says 304, "not modified", instead of sending the same data. The client
keeps no validators itself. Only a request that carried one may be answered with a 304.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from functools import partial
from http.client import HTTPException
import json
import re
import subprocess
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .gate import CLAIM_LABEL, issue_of, is_self_development

API = "https://api.github.com"
KEYCHAIN_ACCOUNT = "WonderMr"
KEYCHAIN_SERVICE = "agents-autodev-github"
SECURITY = "/usr/bin/security"
TIMEOUT = 30
POLL_TIMEOUT = 10  # for a client that polls: one slow answer must not hold up the others
MAX_PAGES = 20
CLOSED_PULLS_PAGE = 50

TokenProvider = Callable[[], str]
# (url, headers) -> (HTTP status, response headers, body)
Transport = Callable[[str, Mapping[str, str]], tuple[int, Mapping[str, str], bytes]]
_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


def _header(headers: Mapping[str, str], name: str) -> str | None:
    return next((value for key, value in headers.items() if key.lower() == name), None)


@dataclass(frozen=True)
class Validators:
    """What GitHub gave with an answer to ask "has it changed since?" the next time."""

    etag: str | None = None
    last_modified: str | None = None

    def __bool__(self) -> bool:
        return bool(self.etag or self.last_modified)

    def headers(self) -> dict[str, str]:
        """The stronger of the two: a server ignores ``If-Modified-Since`` beside ``If-None-Match``."""
        if self.etag:
            return {"If-None-Match": self.etag}
        return {"If-Modified-Since": self.last_modified} if self.last_modified else {}


@dataclass(frozen=True)
class Limits:
    """What an answer, a refusal included, says about when to ask again; ``None`` where it says nothing."""

    remaining: int | None = None  # requests left until ``reset``
    reset: int | None = None  # Unix time
    retry_after: int | None = None  # seconds
    poll_interval: int | None = None  # seconds

    @classmethod
    def of(cls, headers: Mapping[str, str]) -> "Limits":
        def number(name: str) -> int | None:
            value = (_header(headers, name) or "").strip()
            return int(value) if value.isascii() and value.isdigit() else None
        return cls(number("x-ratelimit-remaining"), number("x-ratelimit-reset"), number("retry-after"),
                   number("x-poll-interval"))


@dataclass(frozen=True)
class Reading:
    """One answer of ``GitHubClient.read``; ``data`` is ``None`` when nothing was modified."""

    modified: bool
    data: Any
    validators: Validators  # for the next read
    limits: Limits


class TokenUnavailable(RuntimeError):
    """The token could not be read; the message never contains it."""


class GitHubError(RuntimeError):
    """GitHub answered with an error status; ``limits`` may say when to ask again."""

    def __init__(self, message: str, status: int, limits: Limits = Limits()):
        super().__init__(message)
        self.status = status
        self.limits = limits


class NetworkError(RuntimeError):
    """GitHub could not be reached."""


def keychain_token(service: str = KEYCHAIN_SERVICE, account: str = KEYCHAIN_ACCOUNT, *,
                   runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """The password of the keychain item; ``TokenUnavailable`` without echoing any output."""
    try:
        result = runner([SECURITY, "find-generic-password", "-s", service, "-a", account, "-w"],
                        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise TokenUnavailable(f"the keychain item {service} (account {account}) could not be read: "
                               f"{type(error).__name__}") from None
    token = (result.stdout or "").strip()
    if result.returncode != 0 or not token:
        raise TokenUnavailable(f"the keychain item {service} (account {account}) could not be read "
                               f"(security exit code {result.returncode})")
    return token


def token_provider(config: Mapping) -> TokenProvider:
    """The provider named by ``github.token`` (``keychain:<service>``) in ``autodev.json``."""
    service = str(config["github"]["token"]).removeprefix("keychain:")
    return lambda: keychain_token(service)


class _NoRedirect(HTTPRedirectHandler):
    """Refuse every redirect: the 3xx answer reaches the client as it is."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001 (urllib's signature)
        return None


_OPENER = build_opener(_NoRedirect)


def urlopen(request: Request, *, timeout: float):
    return _OPENER.open(request, timeout=timeout)


def urllib_transport(url: str, headers: Mapping[str, str], *,
                     timeout: float = TIMEOUT) -> tuple[int, Mapping[str, str], bytes]:
    plain = {name: value for name, value in headers.items() if name.lower() != "authorization"}
    request = Request(url, headers=plain, method="GET")
    for name, value in headers.items():
        if name.lower() == "authorization":
            request.add_unredirected_header(name.capitalize(), value)
    try:
        try:
            response = urlopen(request, timeout=timeout)  # noqa: S310 (the URL is checked by the client)
        except HTTPError as error:  # an answer too, and its body can break off like any other
            response = error
        with response:
            return response.status, dict(response.headers or {}), response.read() or b""
    except (URLError, OSError, HTTPException) as error:  # the last one: the answer broke off halfway
        raise NetworkError(f"GitHub is unreachable: {type(error).__name__}") from None


class GitHubClient:
    """``GET`` only, only under ``/repos/<repository>/``."""

    def __init__(self, repository: str, token: TokenProvider, *, transport: Transport | None = None,
                 max_pages: int = MAX_PAGES, timeout: float = TIMEOUT):
        self.repository = repository
        self._token_provider = token
        self._token: str | None = None
        self._transport = transport or partial(urllib_transport, timeout=timeout)
        self.max_pages = max_pages
        self.requests: list[str] = []  # paths and queries only, for the run record

    def __repr__(self) -> str:
        return f"GitHubClient({self.repository!r})"

    def _check(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != urlsplit(API).netloc or ".." in parts.path or \
                not parts.path.lower().startswith(f"/repos/{self.repository}/".lower()):
            raise ValueError(f"refusing a GitHub request outside {self.repository}: {parts.path}")
        return url

    def _headers(self) -> dict[str, str]:
        if self._token is None:
            self._token = self._token_provider()
        return {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "agents-core-autodev"}

    def _fetch(self, url: str, validators: Validators = Validators()) -> tuple[int, Any, Mapping[str, str]]:
        self._check(url)
        parts = urlsplit(url)
        self.requests.append(parts.path + (f"?{parts.query}" if parts.query else ""))
        status, headers, body = self._transport(url, self._headers() | validators.headers())
        if status == 304 and validators:
            return status, None, headers
        if status == 304:
            raise GitHubError(f"GET {parts.path}: HTTP 304, but the request asked for the data itself", status,
                              Limits.of(headers))
        if 300 <= status < 400:
            raise GitHubError(f"GET {parts.path}: HTTP {status}, a redirect, which the client does not follow",
                              status, Limits.of(headers))
        if status >= 400 or status < 200:
            raise GitHubError(f"GET {parts.path}: HTTP {status}", status, Limits.of(headers))
        try:
            return status, json.loads(body or b"null"), headers
        except ValueError:
            raise GitHubError(f"GET {parts.path}: the answer is not JSON", status, Limits.of(headers)) from None

    def url(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        if not path.startswith("/"):
            raise ValueError("a GitHub path starts with /")
        return API + path + (f"?{urlencode(params)}" if params else "")

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        return self._fetch(self.url(path, params))[1]

    def read(self, path: str, params: Mapping[str, Any] | None = None, *,
             validators: Validators = Validators()) -> Reading:
        """``get`` for a poller: pass the ``validators`` of the last reading of the same path and params."""
        status, data, headers = self._fetch(self.url(path, params), validators)
        fresh = Validators(_header(headers, "etag"), _header(headers, "last-modified"))
        modified = status != 304
        # A 304 may leave the validators out: then the ones that were sent are still good.
        return Reading(modified, data, fresh if modified or fresh else validators, Limits.of(headers))

    def get_all(self, path: str, params: Mapping[str, Any] | None = None) -> list:
        """Every page of a list endpoint, up to ``max_pages``.

        Only the query of a ``rel="next"`` link is used, on ``path`` itself: GitHub may name the
        next page by repository ID (``/repositories/<id>/…``), and the path stays the one checked.
        """
        url: str | None = self.url(path, params)
        items: list = []
        for _ in range(self.max_pages):
            _, data, headers = self._fetch(url)
            limits = Limits.of(headers)
            if not isinstance(data, list):
                raise GitHubError(f"GET {path}: expected a list", 200, limits)
            items.extend(data)
            match = _NEXT.search(_header(headers, "link") or "")
            if not match:
                return items
            url = API + path + "?" + urlsplit(match[1]).query
        raise GitHubError(f"GET {path}: more than {self.max_pages} pages", 200, limits)


def fetch_snapshot(client: GitHubClient, now: datetime) -> dict:
    """What the gate reads (`src.schedules.gate`), from read-only requests."""
    base = f"/repos/{client.repository}"
    claimed = [issue for issue in client.get_all(f"{base}/issues", {"labels": CLAIM_LABEL, "state": "open",
                                                                     "per_page": 100})
               if "pull_request" not in issue]
    events = {str(issue["number"]): client.get_all(f"{base}/issues/{issue['number']}/events", {"per_page": 100})
              for issue in claimed}
    pulls = client.get_all(f"{base}/pulls", {"state": "open", "per_page": 100})
    pulls += client.get(f"{base}/pulls", {"state": "closed", "sort": "updated", "direction": "desc",
                                          "per_page": CLOSED_PULLS_PAGE}) or []
    snapshot = {"repository": client.repository, "fetched_at": now.isoformat(timespec="seconds"),
                "claimed_issues": claimed, "issue_events": events, "pulls": pulls, "linked_issues": {},
                "pull_details": {}, "issue_comments": {}, "reviews": {}, "review_comments": {}}
    # A merge that closes its issue takes it out of the open claimed issues; read those issues
    # one by one so the gate can still remove their claim.
    open_claims = {issue["number"] for issue in claimed}
    linked = sorted({issue_of(pull) for pull in pulls
                     if pull.get("state") == "closed" and is_self_development(pull, client.repository)}
                    - open_claims - {None})
    for number in linked:
        snapshot["linked_issues"][str(number)] = client.get(f"{base}/issues/{number}")
    for pull in pulls:
        if pull.get("state") != "open" or not is_self_development(pull, client.repository):
            continue
        number = str(pull["number"])
        snapshot["pull_details"][number] = client.get(f"{base}/pulls/{number}")
        snapshot["issue_comments"][number] = client.get_all(f"{base}/issues/{number}/comments", {"per_page": 100})
        snapshot["reviews"][number] = client.get_all(f"{base}/pulls/{number}/reviews", {"per_page": 100})
        snapshot["review_comments"][number] = client.get_all(f"{base}/pulls/{number}/comments", {"per_page": 100})
    return snapshot
