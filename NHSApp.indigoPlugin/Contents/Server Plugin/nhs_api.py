"""
Client for the private JSON APIs behind the NHS App website.

Hosts (all use the same session cookies + X-CSRF-TOKEN family of headers):
  api.nhsapp.service.nhs.uk                 – session, courses, appointments, record, pharmacy, messages
  epsadapterapi.nhsapp.service.nhs.uk       – Electronic Prescription Service tracking
  secondarycareadapterapi.nhsapp.service.nhs.uk – hospital appointments, referrals, letters

The messaging endpoints (/api/users/…) additionally want a bearer token,
fetched from /v1/patient/authorization/access-token/refresh.

Also holds the cURL parser kept as a fallback way of handing over a session.
"""
import datetime as dt
import shlex
import threading
import time
import uuid

import requests

WEB_BASE = "https://www.nhsapp.service.nhs.uk"
API = "https://api.nhsapp.service.nhs.uk"
EPS = "https://epsadapterapi.nhsapp.service.nhs.uk"
SECONDARY = "https://secondarycareadapterapi.nhsapp.service.nhs.uk"
ALL_ORIGINS = (API, EPS, SECONDARY)

KEEP_HEADERS = (
    "x-csrf-token",
    "nhso-patient-id",
    "nhso-web-version-tag",
    "user-agent",
    "accept-language",
)

PATH_SESSION = "/v1/session"
PATH_EXTEND = "/v1/session/extend"
PATH_GP_SESSION = "/v1/session/gp-session-on-demand"
PATH_TOKEN_REFRESH = "/v1/patient/authorization/access-token/refresh"
PATH_COURSES = "/v1/patient/courses"
PATH_ORDERS = "/v1/patient/prescriptions"
PATH_APPOINTMENTS = "/v1/patient/appointments"
PATH_DEMOGRAPHICS = "/v1/patient/demographics"
PATH_RECORD = "/v1/patient/my-record"
PATH_PHARMACY = "/v1/patient/nominated-pharmacy"
PATH_MESSAGES_META = "/v1/api/users/me/messages/metadata"
PATHS_MESSAGES = ("/v2/api/users/me/messages", "/v1/api/users/me/messages")
PATHS_SENDERS = ("/v2/api/users/me/messages/senders", "/v1/api/users/senders")
PATH_EPS = "/api/v1/prescriptions"
PATH_SECONDARY = "/v1/SecondaryCare/summary/"

GP_SESSION_RETRY_CODES = (400, 403, 409, 412, 424, 428, 503)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class SessionExpired(Exception):
    """The NHS App API rejected the session (HTTP 401)."""


class ApiError(Exception):
    """Any other failure. status 0 means a network or parsing error."""

    def __init__(self, status, path, detail=""):
        msg = f"{detail or 'network error'} ({path})" if status == 0 else f"HTTP {status} from {path}"
        super().__init__(msg)
        self.status = status
        self.path = path


class BearerRejected(ApiError):
    """401 from the messaging API – the access token needs refreshing, not the session."""

    def __init__(self, path):
        super().__init__(401, path)


def is_users_api(path):
    return "/api/users" in path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _parse_cookie_header(value):
    cookies = {}
    for part in (value or "").split(";"):
        if "=" in part:
            name, val = part.split("=", 1)
            name = name.strip()
            if name:
                cookies[name] = val.strip()
    return cookies


def parse_curl(text):
    """Pull headers and cookies out of a Chrome 'Copy as cURL (bash)' string."""
    text = (text or "").strip()
    if not text.lower().startswith("curl"):
        raise ValueError("That doesn't look like a cURL command – it should start with \"curl\"")

    cleaned = text.replace("\\\r\n", " ").replace("\\\n", " ").replace("$'", "'")
    try:
        tokens = shlex.split(cleaned)
    except ValueError as exc:
        raise ValueError(f"Couldn't parse the cURL command ({exc}). Make sure you chose \"Copy as cURL (bash)\".")

    headers, cookies, url = {}, {}, ""
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tok in ("-H", "--header"):
            if ":" in nxt:
                key, val = nxt.split(":", 1)
                headers[key.strip().lower()] = val.strip()
            i += 2
            continue
        if tok in ("-b", "--cookie"):
            cookies.update(_parse_cookie_header(nxt))
            i += 2
            continue
        if tok.startswith("http") and not url:
            url = tok
        i += 1

    if "cookie" in headers:
        cookies.update(_parse_cookie_header(headers.pop("cookie")))
    if url and "api.nhsapp.service.nhs.uk" not in url:
        raise ValueError("Copy the cURL from a request to api.nhsapp.service.nhs.uk, not the web page itself")
    if not cookies:
        raise ValueError("No cookies found in that cURL command")
    if "x-csrf-token" not in headers:
        raise ValueError("No X-CSRF-TOKEN header found – copy a request to /v1/patient/…")

    return {
        "headers": {k: v for k, v in headers.items() if k in KEEP_HEADERS},
        "cookies": {API: cookies},
    }


def parse_date(value):
    """Best-effort date parser (ISO, dd/mm/yyyy, '04-Nov-2026 10:00:00', epoch)."""
    stamp = parse_datetime(value)
    return stamp.date() if stamp else None


def parse_datetime(value):
    """Best-effort datetime parser. Returns local naive datetime or None."""
    if value in (None, ""):
        return None
    if isinstance(value, dict):
        value = value.get("value")
        if not value:
            return None
    if isinstance(value, (int, float)):
        secs = value / 1000.0 if value > 1e11 else value
        return dt.datetime.fromtimestamp(secs)
    text = str(value).strip().replace("Z", "+00:00")
    try:
        stamp = dt.datetime.fromisoformat(text)
        if stamp.tzinfo:
            stamp = stamp.astimezone().replace(tzinfo=None)
        return stamp
    except ValueError:
        pass
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d %B %Y", "%d %b %Y"):
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        return dt.datetime.fromisoformat(text[:10])
    except ValueError:
        return None


def parse_datetime_local(value):
    stamp = parse_datetime(value)
    return stamp.strftime("%Y-%m-%d %H:%M") if stamp else (str(value) if value else "")


def date_str(value):
    parsed = parse_date(value)
    return parsed.isoformat() if parsed else ""


def flatten_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, list):
        return "; ".join(t for t in (flatten_text(v) for v in value) if t)
    if isinstance(value, dict):
        return " ".join(t for t in (flatten_text(v) for v in value.values()) if t)
    return str(value)


def humanise(code):
    """'ReadyToCollect' -> 'Ready to collect'."""
    if not code:
        return ""
    out = []
    for i, ch in enumerate(str(code)):
        if ch.isupper() and i and not str(code)[i - 1].isupper():
            out.append(" ")
        out.append(ch)
    text = "".join(out).replace("_", " ").strip()
    return text[:1].upper() + text[1:].lower()


def now_str():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _find_token(obj, depth=0):
    """Find something that looks like an access token in a JSON response."""
    if depth > 4 or obj is None:
        return None
    if isinstance(obj, str):
        return obj if obj.count(".") == 2 and len(obj) > 40 else None
    if isinstance(obj, dict):
        for key, val in obj.items():
            if isinstance(val, str) and any(t in key.lower() for t in ("accesstoken", "access_token", "token", "jwt")):
                if len(val) > 20:
                    return val
        for val in obj.values():
            found = _find_token(val, depth + 1)
            if found:
                return found
    if isinstance(obj, list):
        for val in obj:
            found = _find_token(val, depth + 1)
            if found:
                return found
    return None


def unwrap(data):
    """Several endpoints wrap their payload in {"response": …}."""
    if isinstance(data, dict) and isinstance(data.get("response"), dict) and len(data) <= 3:
        return data["response"]
    return data or {}


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------
class NhsClient:
    def __init__(self, session_data, logger):
        self.headers = dict(session_data.get("headers", {}))
        cookies = session_data.get("cookies", {}) or {}
        # v1.1.x stored a flat cookie dict for the API host only
        if cookies and not any(k.startswith("https://") for k in cookies):
            cookies = {API: cookies}
        self.cookies = {origin: dict(cookies.get(origin) or {}) for origin in ALL_ORIGINS}
        self.bearer = session_data.get("bearer") or ""
        self.audit_supplier = session_data.get("auditSupplier") or ""
        self.logger = logger
        self.lock = threading.Lock()
        self.dirty = False
        self.method_cache = {}

    def export(self):
        return {"headers": self.headers, "cookies": self.cookies, "bearer": self.bearer,
                "auditSupplier": self.audit_supplier}

    def _cookies_for(self, origin):
        jar = dict(self.cookies.get(API, {}))   # most cookies are shared across the hosts
        jar.update(self.cookies.get(origin, {}))
        return jar

    def _build_headers(self, method, origin, path):
        hdrs = {
            "Accept": "application/json, text/plain, */*",
            "Origin": WEB_BASE,
            "Referer": WEB_BASE + "/",
            "NHSO-Request-ID": str(uuid.uuid4()),
        }
        hdrs.update(self.headers)
        if origin != API:
            hdrs["X-Correlation-ID"] = str(uuid.uuid4())
        if origin == EPS and self.audit_supplier:
            hdrs["audit-supplier"] = self.audit_supplier
        if method in ("POST", "PUT"):
            hdrs["Content-Type"] = "application/json"
        if self.bearer and is_users_api(path):
            hdrs["Authorization"] = f"Bearer {self.bearer}"
        jar = self._cookies_for(origin)
        if jar:
            hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        return hdrs

    def _absorb(self, origin, resp):
        now = time.time()
        jar = self.cookies.setdefault(origin, {})
        for cookie in resp.cookies:
            if cookie.value in (None, "") or (cookie.expires is not None and cookie.expires < now):
                if jar.pop(cookie.name, None) is not None:
                    self.dirty = True
            elif jar.get(cookie.name) != cookie.value:
                jar[cookie.name] = cookie.value
                self.dirty = True
        token = resp.headers.get("X-CSRF-TOKEN")
        if token and token != self.headers.get("x-csrf-token"):
            self.headers["x-csrf-token"] = token
            self.dirty = True

    def request(self, method, path, origin=API):
        with self.lock:
            try:
                resp = requests.request(
                    method,
                    origin + path,
                    headers=self._build_headers(method, origin, path),
                    data=b"" if method == "POST" else None,
                    timeout=45,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                raise ApiError(0, path, exc.__class__.__name__)
            self._absorb(origin, resp)

        label = path if origin == API else f"{origin.split('//')[1].split('.')[0]}{path}"
        self.logger.debug(f"{method} {label} → {resp.status_code}")
        if resp.status_code == 401:
            if is_users_api(path):
                raise BearerRejected(path)
            if origin != API:
                raise ApiError(401, label)    # adapters may 401 for their own reasons
            raise SessionExpired(path)
        if resp.status_code >= 300:
            raise ApiError(resp.status_code, label)
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    def _flexible(self, path, methods=("POST", "GET")):
        order = (self.method_cache[path],) if path in self.method_cache else methods
        last = None
        for method in order:
            try:
                result = self.request(method, path)
                if path not in self.method_cache:
                    self.logger.debug(f"{path} works with {method}")
                self.method_cache[path] = method
                return result
            except ApiError as exc:
                last = exc
                if exc.status not in (404, 405):
                    raise
        raise last

    def _first_ok(self, paths):
        last = None
        for path in paths:
            try:
                return self.request("GET", path)
            except ApiError as exc:
                last = exc
                if exc.status != 404 or isinstance(exc, BearerRejected):
                    raise
        raise last

    def _with_gp_session(self, path, origin=API):
        try:
            return self.request("GET", path, origin)
        except ApiError as exc:
            if exc.status not in GP_SESSION_RETRY_CODES:
                raise
            self.logger.debug(f"{path} returned {exc.status} – opening GP session and retrying")
            self._flexible(PATH_GP_SESSION)
            return self.request("GET", path, origin)

    # --- session ------------------------------------------------------------
    def verify(self):
        return self.request("GET", PATH_SESSION)

    def extend(self):
        return self._flexible(PATH_EXTEND)

    def refresh_bearer(self):
        result = self._flexible(PATH_TOKEN_REFRESH)
        token = _find_token(result)
        if not token:
            keys = sorted(result.keys()) if isinstance(result, dict) else type(result).__name__
            raise ApiError(0, PATH_TOKEN_REFRESH, f"no token in response (keys: {keys})")
        self.bearer = token[7:] if token.lower().startswith("bearer ") else token
        self.dirty = True
        self.logger.debug("messaging access token refreshed")

    def _users_get(self, path_or_paths):
        paths = (path_or_paths,) if isinstance(path_or_paths, str) else path_or_paths
        try:
            return self._first_ok(paths)
        except BearerRejected:
            self.refresh_bearer()
            return self._first_ok(paths)

    # --- data ---------------------------------------------------------------
    def courses(self):
        return unwrap(self._with_gp_session(PATH_COURSES))

    def orders(self):
        return unwrap(self._with_gp_session(PATH_ORDERS))

    def appointments(self):
        return unwrap(self._with_gp_session(PATH_APPOINTMENTS))

    def demographics(self):
        return unwrap(self.request("GET", PATH_DEMOGRAPHICS))

    def my_record(self):
        return unwrap(self._with_gp_session(PATH_RECORD))

    def pharmacy(self):
        return unwrap(self.request("GET", PATH_PHARMACY))

    def eps_prescriptions(self):
        return unwrap(self.request("GET", PATH_EPS, origin=EPS))

    def secondary_summary(self, nhs_number):
        return unwrap(self.request("GET", PATH_SECONDARY + nhs_number, origin=SECONDARY))

    def message_meta(self):
        return self._users_get(PATH_MESSAGES_META)

    def messages(self):
        return self._users_get(PATHS_MESSAGES)

    def senders(self):
        return self._users_get(PATHS_SENDERS)
