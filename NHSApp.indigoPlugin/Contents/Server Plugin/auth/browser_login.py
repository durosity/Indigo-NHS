"""
Chromium login for the NHS App website, following the AA Instructor, Sky
Mobile and FamilyLink pattern: Playwright opens Chromium, the NHS App loads,
and once it is signed in we copy the headers the web app sends with its own
API calls and take the cookies from the browser context.

Each account device has its own *persistent* Chromium profile, so NHS
login's own sign-in (which outlives the NHS App session) is kept. That lets
a headless run get back in by pressing "Continue" alone.

If credentials are supplied (the person saved them, encrypted), the email
and password are filled in for them. The password is submitted at most once
per run so a wrong saved password can't lock the account. If NHS login then
asks for a security code, `on_code_needed()` is called and the browser waits
for `code_provider()` to return the code the person typed into Indigo.
"""
import os
import re
import subprocess
import time

from playwright.sync_api import sync_playwright, Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

WEB_BASE = "https://www.nhsapp.service.nhs.uk"
ORIGINS = (
    "https://api.nhsapp.service.nhs.uk",
    "https://epsadapterapi.nhsapp.service.nhs.uk",
    "https://secondarycareadapterapi.nhsapp.service.nhs.uk",
)
LOGIN_URL = WEB_BASE + "/login"
NUDGE_URL = WEB_BASE + "/patient/messages"

MANUAL_TIMEOUT_SECONDS = 600      # visible window: 10 minutes to log in
SILENT_TIMEOUT_SECONDS = 90       # headless, nothing to type
CODE_TIMEOUT_SECONDS = 600        # waiting for the person to enter a security code

KEEP_HEADERS = ("x-csrf-token", "nhso-patient-id", "nhso-web-version-tag", "user-agent", "accept-language")

EMAIL_SELECTOR = 'input[type="email"], input[name="email" i], input[autocomplete="username"]'
PASSWORD_SELECTOR = 'input[type="password"]'
CODE_SELECTOR = ('input[autocomplete="one-time-code"], input[name*="otp" i], input[id*="otp" i], '
                 'input[name*="code" i], input[inputmode="numeric"]')
SUBMIT_NAMES = re.compile(r"^\s*(continue|log in|sign in|submit)\s*$", re.I)


class LoginFailed(Exception):
    pass


def _ensure_chromium(logger=None):
    try:
        from playwright._impl._driver import compute_driver_executable, get_driver_env
        driver = compute_driver_executable()
        cmd = list(driver) if isinstance(driver, (tuple, list)) else [driver]
        if logger:
            logger.info("Installing Playwright's Chromium (one-off download, ~150 MB)…")
        subprocess.run(cmd + ["install", "chromium"], env=get_driver_env(), check=True,
                       capture_output=True, timeout=900)
        return True
    except Exception as exc:  # noqa
        if logger:
            logger.error(f"Couldn't install Chromium for Playwright automatically: {exc}")
        return False


def _launch(playwright, profile_dir, headless, logger):
    kwargs = dict(user_data_dir=profile_dir, headless=headless, viewport={"width": 1100, "height": 900})
    try:
        return playwright.chromium.launch_persistent_context(**kwargs)
    except PlaywrightError as exc:
        if "Executable doesn't exist" not in str(exc) or not _ensure_chromium(logger):
            raise
        return playwright.chromium.launch_persistent_context(**kwargs)


def _visible(page, selector):
    try:
        loc = page.locator(selector).first
        return loc.count() > 0 and loc.is_visible()
    except PlaywrightError:
        return False


def _submit(page):
    try:
        page.get_by_role("button", name=SUBMIT_NAMES).first.click(timeout=5000)
    except PlaywrightError:
        page.keyboard.press("Enter")


def _click_continue(page):
    target = page.get_by_role("button", name="Continue").or_(page.get_by_role("link", name="Continue"))
    target.first.click(timeout=5000)


def run_login(profile_dir, headless=False, credentials=None, code_provider=None, on_code_needed=None,
              logger=None):
    """
    headless=False: visible window; the person can type, saved credentials are pre-filled.
    headless=True:  no window. Continues on the strength of the saved profile and, if given,
                    the saved credentials and security code callbacks. Fails as soon as it
                    needs something it hasn't got.

    Returns {"headers", "cookies", "bearer", "auditSupplier"} or raises LoginFailed.
    """
    os.makedirs(profile_dir, exist_ok=True)
    try:
        os.chmod(profile_dir, 0o700)
    except OSError:
        pass

    creds = credentials or {}
    captured, extra = {}, {"bearer": "", "audit": ""}
    seen = {}
    deadline = time.time() + (SILENT_TIMEOUT_SECONDS if headless else MANUAL_TIMEOUT_SECONDS)

    with sync_playwright() as p:
        context = _launch(p, profile_dir, headless=headless, logger=logger)
        try:
            page = context.pages[0] if context.pages else context.new_page()

            def on_request(request):
                if not any(request.url.startswith(o) for o in ORIGINS):
                    return
                try:
                    headers = request.headers
                except Exception:  # noqa
                    return
                kind = "users" if "/api/users" in request.url else request.url.split("//")[1].split(".")[0]
                seen.setdefault(kind, sorted(headers.keys()))
                if "x-csrf-token" in headers:
                    captured.update({k: v for k, v in headers.items() if k in KEEP_HEADERS})
                auth = headers.get("authorization", "")
                if auth:
                    extra["bearer"] = auth[7:] if auth.lower().startswith("bearer ") else auth
                if headers.get("audit-supplier"):
                    extra["audit"] = headers["audit-supplier"]

            context.on("request", on_request)
            page.goto(LOGIN_URL, wait_until="domcontentloaded")

            clicked_continue = email_done = password_done = code_done = False
            code_requested_at = None
            nudged_at = None

            while time.time() < deadline:
                url = page.url

                # ---- signed in to the NHS App --------------------------------
                if url.startswith(WEB_BASE) and "/patient" in url:
                    if nudged_at is None:
                        page.goto(NUDGE_URL, wait_until="domcontentloaded")
                        nudged_at = time.time()
                    elif "x-csrf-token" in captured and time.time() - nudged_at > 4:
                        break

                # ---- NHS App landing page ------------------------------------
                elif url.startswith(LOGIN_URL):
                    if not clicked_continue:
                        try:
                            _click_continue(page)
                            clicked_continue = True
                        except PlaywrightTimeoutError:
                            pass

                # ---- NHS login -----------------------------------------------
                elif "login.nhs.uk" in url:
                    if _visible(page, CODE_SELECTOR) and not _visible(page, PASSWORD_SELECTOR):
                        if code_done:
                            raise LoginFailed("NHS login didn't accept the security code")
                        if not code_provider:
                            if headless:
                                raise LoginFailed("NHS login wants a security code")
                        else:
                            if code_requested_at is None:
                                code_requested_at = time.time()
                                deadline = max(deadline, time.time() + CODE_TIMEOUT_SECONDS)
                                if on_code_needed:
                                    on_code_needed()
                            code = code_provider()
                            if code:
                                page.locator(CODE_SELECTOR).first.fill(str(code).strip())
                                _submit(page)
                                code_done = True
                                page.wait_for_timeout(3000)
                                continue
                    else:
                        email_visible = _visible(page, EMAIL_SELECTOR)
                        password_visible = _visible(page, PASSWORD_SELECTOR)
                        if (email_visible or password_visible) and not creds:
                            if headless:
                                raise LoginFailed("NHS login wants your email and password")
                        elif password_visible and password_done:
                            raise LoginFailed("NHS login didn't accept the saved password – "
                                              "check it with Save NHS Login Details")
                        elif email_visible or password_visible:
                            if email_visible and not email_done and creds.get("email"):
                                page.locator(EMAIL_SELECTOR).first.fill(creds["email"])
                                email_done = True
                            if password_visible and creds.get("password"):
                                page.locator(PASSWORD_SELECTOR).first.fill(creds["password"])
                                password_done = True
                            if email_done or password_done:
                                _submit(page)
                                page.wait_for_timeout(3000)
                                continue

                page.wait_for_timeout(1500)
            else:
                if code_requested_at:
                    raise LoginFailed("Timed out waiting for the security code")
                raise LoginFailed("Timed out waiting for the login to finish" if not headless
                                  else "Silent re-login timed out")

            cookies = {}
            for origin in ORIGINS:
                jar = {c["name"]: c["value"] for c in context.cookies(origin)}
                if jar:
                    cookies[origin] = jar
        finally:
            try:
                context.close()
            except Exception:  # noqa
                pass

    if not cookies:
        raise LoginFailed("Logged in, but the browser had no NHS App API cookies")
    if logger:
        for kind, names in seen.items():
            logger.debug(f"{kind} request header names: {', '.join(names)}")
        logger.debug(f"messaging bearer token {'captured' if extra['bearer'] else 'not seen'} during login")
    return {"headers": captured, "cookies": cookies, "bearer": extra["bearer"], "auditSupplier": extra["audit"]}
