#! /usr/bin/env python
# -*- coding: utf-8 -*-
"""
NHS – Indigo plugin (unofficial, read-only)

Logs in to the NHS App website with Playwright Chromium (same pattern as the
AA Instructor / Sky Mobile / FamilyLink plugins), captures the session from
the web app's own traffic, stores it Fernet-encrypted and then talks to the
JSON APIs directly.

Keeping a session, in order of preference:
  1. keep it alive with /v1/session/extend
  2. silent headless re-entry using the persistent Chromium profile
  3. headless login with saved (encrypted) email + password
  4. ask for the NHS login security code, entered from Indigo

Never requests, books or cancels anything. Never stores or logs message
bodies or test result values.
"""
import os

# The Indigo plugin host has no UTF-8 locale, which breaks Playwright's
# driver subprocess (same fix as AA Instructor). Set before anything else.
os.environ.setdefault("LANG", "en_US.UTF-8")
os.environ.setdefault("LC_ALL", "en_US.UTF-8")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

import datetime as dt  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

import indigo  # noqa: E402

from nhs_api import (  # noqa: E402
    NhsClient, SessionExpired, ApiError, parse_curl,
    parse_date, parse_datetime, parse_datetime_local, date_str, flatten_text, humanise, now_str,
)
from auth.session_store import SessionStore  # noqa: E402
import reminders  # noqa: E402

try:
    from auth.browser_login import run_login, LoginFailed
    PLAYWRIGHT_OK = True
    PLAYWRIGHT_ERROR = ""
except ImportError as _exc:
    PLAYWRIGHT_OK = False
    PLAYWRIGHT_ERROR = str(_exc)

    class LoginFailed(Exception):
        pass

try:
    from eventkit_writer import EventKitWriter, EventKitError
    EVENTKIT_OK = True
except ImportError:
    EVENTKIT_OK = False

    class EventKitError(Exception):
        pass

SUMMARY_INTERVAL = 300          # recompute run-out days, pharmacy open/closed, next action
NEVER = float("inf")
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
TASKS = ("messages", "records", "courses", "appointments", "pharmacy", "keepalive")
INTERVAL_PROPS = {
    "messages": ("pollMessagesMinutes", 15),
    "courses": ("pollCoursesMinutes", 60),
    "appointments": ("pollAppointmentsMinutes", 60),
    "records": ("pollRecordsMinutes", 360),
    "pharmacy": ("pollPharmacyMinutes", 1440),
    "keepalive": ("keepaliveMinutes", 4),
}
AREA_NAMES = {
    "pollMessagesMinutes": "messages", "pollCoursesMinutes": "medicines", "pollAppointmentsMinutes": "appointments",
    "pollRecordsMinutes": "test results and documents", "pollPharmacyMinutes": "pharmacy details",
}


class Plugin(indigo.PluginBase):

    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs, **kwargs):
        super().__init__(pluginId, pluginDisplayName, pluginVersion, pluginPrefs, **kwargs)
        self._set_debug(bool(pluginPrefs.get("showDebugInfo", False)))

        self.data_dir = os.path.join(indigo.server.getInstallFolderPath(), "Preferences", "Plugins", pluginId)
        self.store = SessionStore(os.path.join(self.data_dir, "sessions"), logger=self.logger)
        self.calendar = EventKitWriter(self.logger) if EVENTKIT_OK else None

        self.clients = {}         # account id -> NhsClient
        self.sessions = {}        # account id -> {"session", "startedAt", "expired"}
        self.state = {}           # account id -> bookkeeping (encrypted on disk)
        self.schedule = {}        # account id -> {task: next epoch}
        self.expired = set()
        self.logins = set()
        self.code_waiting = set()
        self.codes = {}           # account id -> security code typed into Indigo
        self.pending_logins = {}  # login details entered before a new device had an ID
        self.check_pending = set()  # "when needed" accounts logging in to run a check
        self.login_needed = set()   # "when needed" accounts whose last login attempt failed
        self.nhs_numbers = {}     # account id -> NHS number (memory only)
        self.eps_cache = {}       # account id -> [tracked medication dicts]
        self.triggers = {}
        self.warned = {}
        self.last_summary = 0
        try:
            raw = json.loads(pluginPrefs.get("courseCache", "{}"))
            self.course_cache = {int(k): v for k, v in raw.items()}
        except (ValueError, TypeError):
            self.course_cache = {}

    # =========================================================================
    # Lifecycle
    # =========================================================================
    def startup(self):
        self.logger.info(f"NHS plugin {self.pluginVersion} started (unofficial – read-only)")
        if not PLAYWRIGHT_OK:
            self.logger.error(f"Playwright isn't available ({PLAYWRIGHT_ERROR}) – browser login won't work. "
                              f"The cURL action still works.")

    def shutdown(self):
        self._save_course_cache()
        for dev_id in list(self.state):
            self._save_state(dev_id)

    def _set_debug(self, enabled):
        self.debug = enabled
        self.indigo_log_handler.setLevel(logging.DEBUG if enabled else logging.INFO)

    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        if not userCancelled:
            self._set_debug(bool(valuesDict.get("showDebugInfo", False)))

    def _save_course_cache(self):
        self.pluginPrefs["courseCache"] = json.dumps({str(k): v for k, v in self.course_cache.items()})

    def _profile_dir(self, dev_id):
        return os.path.join(self.data_dir, "chromium-profiles", str(dev_id))

    def _save_state(self, dev_id):
        if dev_id in self.state:
            self.store.save_blob("state", dev_id, self.state[dev_id])

    def _warn_once(self, key, message, hours=12):
        if time.time() - self.warned.get(key, 0) > hours * 3600:
            self.warned[key] = time.time()
            self.logger.warning(message)

    # =========================================================================
    # Devices
    # =========================================================================
    def deviceStartComm(self, dev):
        dev.stateListOrDisplayStateIdChanged()
        if dev.deviceTypeId == "nhsAccount":
            self._start_account(dev)
        elif dev.deviceTypeId == "nhsMedicine":
            account_id = self._int(dev.pluginProps.get("accountId"))
            if account_id in self.course_cache:
                self._update_medicine(dev, account_id, self.course_cache[account_id], allow_trigger=False)

    def deviceStopComm(self, dev):
        if dev.deviceTypeId == "nhsAccount":
            self._save_state(dev.id)
        for table in (self.clients, self.schedule, self.sessions, self.state):
            table.pop(dev.id, None)
        self.expired.discard(dev.id)

    def deviceDeleted(self, dev):
        super().deviceDeleted(dev)
        if dev.deviceTypeId == "nhsAccount":
            self.store.clear(dev.id)
            shutil.rmtree(self._profile_dir(dev.id), ignore_errors=True)
            self.course_cache.pop(dev.id, None)
            self._save_course_cache()

    def didDeviceCommPropertyChange(self, origDev, newDev):
        if newDev.deviceTypeId == "nhsAccount":
            # frequencies are picked up live; login details live in the encrypted store
            return origDev.pluginProps.get("checkMode") != newDev.pluginProps.get("checkMode")
        watched = ("accountId", "courseId", "supplyDays", "lowSupplyDays")
        return any(origDev.pluginProps.get(k) != newDev.pluginProps.get(k) for k in watched)

    def _start_account(self, dev):
        self._migrate_v100_session(dev)
        pending = self.pending_logins.pop(0, None)
        if pending and not self.store.load_blob("login", dev.id):
            self.store.save_blob("login", dev.id, pending)      # entered while the device was being created
        self.state[dev.id] = self.store.load_blob("state", dev.id) or {}
        self._set_states(dev, {"savedLogin": bool(self.store.load_blob("login", dev.id)), "loginStage": ""})
        payload = self.store.load(dev.id)

        if not payload:
            self._set_states(dev, {"onOffState": False, "sessionStatus": "Needs login"})
            self.expired.add(dev.id)
            self._start_login(dev.id, headless=False)
            return

        self.sessions[dev.id] = payload
        if self._when_needed(dev):
            # don't contact the NHS just because Indigo or the plugin restarted
            if not payload.get("expired"):
                self.clients[dev.id] = NhsClient(payload["session"], self.logger)
            else:
                self.expired.add(dev.id)
            self.schedule[dev.id] = self._idle_schedule(dev)
            self._set_states(dev, {"onOffState": False, "sessionStatus": "Idle"})
            self._plan_next_check(dev.id, log=True)
            return
        if payload.get("expired"):
            self.expired.add(dev.id)
            self._set_states(dev, {"onOffState": False, "sessionStatus": "Expired"})
            if self._prop_bool(dev, "autoRelogin", True):
                self._start_login(dev.id, headless=True, fire_on_fail=False)
            return
        self._activate(dev.id, payload)

    def _migrate_v100_session(self, dev):
        props = dev.pluginProps
        raw = props.get("sessionData")
        if not raw:
            return
        try:
            session = json.loads(raw)
            started = float(props.get("sessionStartedAt") or time.time())
            self.store.save(dev.id, {"session": session, "startedAt": started, "expired": False})
        except (ValueError, TypeError):
            pass
        for key in ("sessionData", "sessionGeneration", "sessionStartedAt", "expiredGeneration", "curlText"):
            props.pop(key, None)
        dev.replacePluginPropsOnServer(props)

    def _activate(self, dev_id, payload):
        self.sessions[dev_id] = payload
        self.clients[dev_id] = NhsClient(payload["session"], self.logger)
        self.expired.discard(dev_id)
        dev = indigo.devices[dev_id]
        if self._when_needed(dev):
            self._begin_check(dev_id)
            return
        now = time.time()
        first = {"messages": 0, "records": 3, "courses": 8, "appointments": 12, "pharmacy": 16}
        intervals = self._intervals(dev)
        sched = {"_intervals": intervals, "keepalive": now + intervals["keepalive"]}
        for task, offset in first.items():
            sched[task] = now + offset if intervals[task] else NEVER
        # tracking needs the GP supplier from the record; fetch it once even if record checks are off
        if not intervals["records"] and intervals["courses"]:
            sched["records"] = now + 3
            sched["_recordsOnce"] = True
        self.schedule[dev_id] = sched
        self._set_states(dev, {"sessionStatus": "Connecting"})

    # --- "when needed" mode ---------------------------------------------------
    def _when_needed(self, dev):
        return (dev.pluginProps.get("checkMode") or "whenNeeded") == "whenNeeded"

    def _idle_schedule(self, dev):
        sched = {task: NEVER for task in TASKS}
        sched["_intervals"] = self._intervals(dev)
        return sched

    def _checking(self, dev_id):
        return bool((self.schedule.get(dev_id) or {}).get("_oneShot"))

    def _begin_check(self, dev_id):
        """Run every area that isn't switched off, once, then go idle."""
        dev = indigo.devices[dev_id]
        client = self.clients[dev_id]
        now = time.time()
        intervals = self._intervals(dev)
        sched = self._idle_schedule(dev)
        for offset, task in enumerate(("messages", "records", "courses", "appointments", "pharmacy")):
            if intervals[task]:
                sched[task] = now + offset * 2
        if intervals["courses"] and not intervals["records"] and not client.audit_supplier:
            sched["records"] = now + 1      # prescription tracking needs the GP supplier from the record
        sched["_oneShot"] = True
        self.schedule[dev_id] = sched
        self._set_states(dev, {"sessionStatus": "Checking"})

    def _start_check(self, dev_id, reason):
        dev = indigo.devices.get(dev_id)
        if dev is None:
            return
        if dev_id in self.logins or self._checking(dev_id):
            self.logger.info(f"\"{dev.name}\": a check is already running")
            return
        self.logger.info(f"\"{dev.name}\": checking the NHS App ({reason})")
        st = self.state.setdefault(dev_id, {})
        st["nextCheck"] = None
        recent = self._session_age(dev_id) < 15     # older sessions will have timed out – don't waste a call
        if dev_id in self.clients and dev_id not in self.expired and recent:
            self._begin_check(dev_id)               # if the session has gone, this falls through to a login
        else:
            self.check_pending.add(dev_id)
            self._start_login(dev_id, headless=True, fire_on_fail=True)

    def _finish_check(self, dev_id):
        sched = self.schedule.get(dev_id) or {}
        sched["_oneShot"] = False
        st = self.state.setdefault(dev_id, {})
        st["lastCheckDate"] = dt.date.today().isoformat()
        dev = indigo.devices[dev_id]
        self._set_states(dev, {"sessionStatus": "Idle", "onOffState": False, "lastCheck": now_str()})
        self._plan_next_check(dev_id, log=True)
        self._update_summary(dev_id)

    def _check_time(self, dev):
        match = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", dev.pluginProps.get("checkTime") or "09:00")
        hour, minute = (int(match.group(1)), int(match.group(2))) if match else (9, 0)
        return dt.time(min(hour, 23), min(minute, 59))

    def _plan_next_check(self, dev_id, log=False):
        """Work out when medicines next need looking at; schedule a check then."""
        dev = indigo.devices.get(dev_id)
        if dev is None or not self._when_needed(dev):
            return
        st = self.state.setdefault(dev_id, {})
        today = dt.date.today()
        checked_today = st.get("lastCheckDate") == today.isoformat()
        targets = []
        for med in indigo.devices.iter("self.nhsMedicine"):
            if not med.enabled or self._int(med.pluginProps.get("accountId")) != dev_id:
                continue
            s = med.states
            name = s.get("medicineName") or med.name
            if s.get("status") == "Requested":
                targets.append((today + dt.timedelta(days=2), f"see if {name} has been issued"))
                continue
            dates = []
            if parse_date(s.get("nextIssueDate")):
                dates.append(parse_date(s.get("nextIssueDate")))
            if parse_date(s.get("runOutDate")):
                lead = max(0, self._int(med.pluginProps.get("lowSupplyDays"), 7))
                dates.append(parse_date(s.get("runOutDate")) - dt.timedelta(days=lead))
            if dates:
                targets.append((min(dates), f"{name} due"))
        if not targets:
            st["nextCheck"] = None
            self._set_states(dev, {"nextScheduledCheck": "Only when asked", "nextCheckReason": ""})
            return

        day, why = min(targets, key=lambda t: t[0])
        at = self._check_time(dev)
        when = dt.datetime.combine(max(day, today), at)
        if when <= dt.datetime.now() or (day <= today and checked_today):
            when = dt.datetime.combine(today + dt.timedelta(days=1), at)
        epoch = time.mktime(when.timetuple())
        changed = st.get("nextCheck") != epoch
        st["nextCheck"] = epoch
        self._set_states(dev, {"nextScheduledCheck": when.strftime("%a %d %b %Y %H:%M"), "nextCheckReason": why})
        if log and changed:
            self.logger.info(f"\"{dev.name}\": next check {when.strftime('%a %d %b at %H:%M')} ({why})")
        self._save_state(dev_id)

    def _install_new_session(self, dev_id, session):
        payload = {"session": session, "startedAt": time.time(), "expired": False}
        self.store.save(dev_id, payload)
        self._activate(dev_id, payload)

    # =========================================================================
    # Config UI
    # =========================================================================
    def validateDeviceConfigUi(self, valuesDict, typeId, devId):
        errors = indigo.Dict()
        if typeId == "nhsAccount":
            email = (valuesDict.get("loginEmail") or "").strip()
            password = valuesDict.get("loginPassword") or ""
            valuesDict["loginEmail"] = email
            valuesDict["loginPassword"] = ""          # never kept in the Indigo database
            valuesDict["securityCode"] = ""
            if password and "@" not in email:
                errors["loginEmail"] = "Enter the email address you use for NHS login"
                valuesDict["loginPassword"] = password
                return False, valuesDict, errors
            saved = self.store.load_blob("login", devId) if devId else None
            if password:
                details = {"email": email, "password": password}
                if devId in indigo.devices:
                    self.store.save_blob("login", devId, details)
                    self._set_states(indigo.devices[devId], {"savedLogin": True})
                else:
                    self.pending_logins[0] = details
                self.logger.info("NHS login details saved (encrypted)")
            elif saved and email and saved.get("email") != email:
                saved["email"] = email
                self.store.save_blob("login", devId, saved)
        if typeId == "nhsMedicine":
            account_id = self._int(valuesDict.get("accountId"))
            course_id = valuesDict.get("courseId", "")
            if not account_id:
                errors["accountId"] = "Choose an NHS account device"
            if not course_id or course_id == "_none":
                errors["courseId"] = "Choose a medicine (the account must have refreshed at least once)"
            for key, low, high in (("supplyDays", 1, 365), ("lowSupplyDays", 0, 60)):
                if not low <= self._int(valuesDict.get(key), -1) <= high:
                    errors[key] = f"Enter a number of days between {low} and {high}"
            if errors:
                return False, valuesDict, errors
            course = next((c for c in self.course_cache.get(account_id, []) if c["id"] == course_id), None)
            if course:
                valuesDict["courseName"] = course["name"]
        return True, valuesDict

    def buttonLogin(self, valuesDict, typeId, devId):
        if devId in indigo.devices:
            self._start_login(devId, headless=False)
        else:
            self.logger.info("Save the device first – the login window opens automatically")
        return valuesDict

    def menuChanged(self, valuesDict, typeId=None, devId=None):
        return valuesDict

    def courseList(self, filter="", valuesDict=None, typeId="", targetId=0):
        account_id = self._int((valuesDict or {}).get("accountId"))
        courses = self.course_cache.get(account_id, [])
        if not courses:
            return [("_none", "No medicines loaded yet – wait for the account to refresh")]
        return [(c["id"], c["name"]) for c in courses]

    def reminderListMenu(self, filter="", valuesDict=None, typeId="", targetId=0):
        items = [("_none", "- No reminders -")]
        try:
            lists = reminders.reminder_lists()
        except Exception as exc:  # noqa
            return items + [("_err", f"Couldn't read the lists ({exc})")]
        if lists is None:
            return items + [("_err", "Calendars & Reminders isn't installed or enabled")]
        return items + [(name, name) for name in lists]

    def eventDeviceList(self, filter="", valuesDict=None, typeId="", targetId=0):
        return [("any", "- Any -")] + [(str(d.id), d.name) for d in indigo.devices.iter(f"self.{filter}")]

    # =========================================================================
    # Login
    # =========================================================================
    def _start_login(self, dev_id, headless, fire_on_fail=True):
        if not PLAYWRIGHT_OK:
            self.logger.error("Can't open the login browser – Playwright isn't installed")
            return False
        if dev_id in self.logins:
            self.logger.info("A login is already in progress for that account")
            return False
        self.logins.add(dev_id)
        threading.Thread(target=self._login_worker, args=(dev_id, headless, fire_on_fail),
                         name=f"nhs-login-{dev_id}", daemon=True).start()
        return True

    def _login_worker(self, dev_id, headless, fire_on_fail):
        dev = indigo.devices.get(dev_id)
        if dev is None:
            self.logins.discard(dev_id)
            return
        creds = self.store.load_blob("login", dev_id)
        self.codes.pop(dev_id, None)
        try:
            if headless:
                how = "with your saved login" if creds else "using the saved browser profile"
                self.logger.info(f"\"{dev.name}\": trying to log back in automatically {how}…")
                self._set_states(dev, {"sessionStatus": "Renewing", "loginStage": "Logging in"})
            else:
                self.logger.info(f"\"{dev.name}\": opening Chromium – log in with NHS login in the window "
                                 f"that just opened (you have 10 minutes)"
                                 + (". Your saved email and password will be filled in." if creds else ""))
                self._set_states(dev, {"sessionStatus": "Waiting for login", "loginStage": "Browser open"})

            session = run_login(
                self._profile_dir(dev_id),
                headless=headless,
                credentials=creds,
                code_provider=(lambda: self.codes.pop(dev_id, None)),
                on_code_needed=(lambda: self._code_needed(dev_id)),
                logger=self.logger,
            )
            client = NhsClient(session, self.logger)
            client.verify()
            self._install_new_session(dev_id, client.export())
            self._reminder_close(dev_id, "login")
            self._reminder_close(dev_id, "code")
            self.login_needed.discard(dev_id)
            self.check_pending.discard(dev_id)
            self.logger.info(f"\"{dev.name}\": logged in to the NHS App" + (" automatically" if headless else ""))

        except (LoginFailed, SessionExpired, ApiError) as exc:
            self._login_failed(dev_id, headless, fire_on_fail, str(exc) or exc.__class__.__name__)
        except Exception as exc:  # noqa
            self.logger.exception(exc)
            self._login_failed(dev_id, headless, fire_on_fail, str(exc))
        finally:
            self.logins.discard(dev_id)
            self.code_waiting.discard(dev_id)
            self.codes.pop(dev_id, None)
            if dev_id in indigo.devices:
                self._set_states(indigo.devices[dev_id], {"loginStage": ""})
                self._update_summary(dev_id)

    def _code_needed(self, dev_id):
        dev = indigo.devices[dev_id]
        self.code_waiting.add(dev_id)
        self._set_states(dev, {"loginStage": "Waiting for security code"})
        self.logger.warning(f"\"{dev.name}\": NHS login has sent you a security code. Enter it with the "
                            f"Enter Security Code action, or Send Code in the device settings (10 minutes)")
        if self._prop_bool(dev, "remindLogin", True):
            self._reminder_open(dev_id, "code", "Enter your NHS security code in Indigo",
                                "NHS login sent a security code so the Indigo NHS plugin can log back in.")
        self._fire("securityCodeNeeded", dev)
        self._update_summary(dev_id)

    def _login_failed(self, dev_id, headless, fire_on_fail, reason):
        dev = indigo.devices.get(dev_id)
        if dev is None:
            return
        self._set_states(dev, {"onOffState": False, "sessionStatus": "Expired" if headless else "Login failed",
                               "lastError": reason[:200]})
        self._reminder_close(dev_id, "code")
        if self._when_needed(dev):
            self.check_pending.discard(dev_id)
            self.login_needed.add(dev_id)
            self._set_states(dev, {"sessionStatus": "Login needed"})
            st = self.state.setdefault(dev_id, {})
            retry = dt.datetime.combine(dt.date.today() + dt.timedelta(days=1), self._check_time(dev))
            st["nextCheck"] = time.mktime(retry.timetuple())
            self._set_states(dev, {"nextScheduledCheck": retry.strftime("%a %d %b %Y %H:%M"),
                                   "nextCheckReason": "retry after failed login"})
        if headless:
            self.logger.warning(f"\"{dev.name}\": automatic re-login didn't work ({reason}). "
                                f"Use Open Login Window… on the device or the Log In action.")
            if self._prop_bool(dev, "remindLogin", True):
                self._reminder_open(dev_id, "login", "Log in to the NHS App for Indigo",
                                    "The Indigo NHS plugin couldn't log back in by itself. "
                                    "Open the NHS Account device on the Indigo Mac and use Open Login Window….")
            if fire_on_fail:
                self._fire("sessionExpired", dev)
        else:
            self.logger.error(f"\"{dev.name}\": login failed – {reason}")

    # =========================================================================
    # Polling
    # =========================================================================
    def runConcurrentThread(self):
        try:
            while True:
                for dev_id in list(self.clients):
                    if dev_id in self.expired or dev_id in self.logins:
                        continue
                    sched = self.schedule.get(dev_id)
                    if not sched:
                        continue
                    self._reschedule_if_changed(dev_id)
                    for task in TASKS:
                        if dev_id in self.expired or dev_id not in self.clients:
                            break
                        if time.time() >= sched.get(task, 0):
                            self._run_task(dev_id, task)
                    if sched.get("_oneShot") and all(sched.get(t) == NEVER for t in TASKS) \
                            and dev_id not in self.expired:
                        self._finish_check(dev_id)
                for acct in indigo.devices.iter("self.nhsAccount"):
                    if not acct.enabled or not self._when_needed(acct) or acct.id not in self.state:
                        continue
                    due = self.state[acct.id].get("nextCheck")
                    if due and time.time() >= due and acct.id not in self.logins and not self._checking(acct.id):
                        self._start_check(acct.id, "scheduled")
                if time.time() - self.last_summary > SUMMARY_INTERVAL:
                    self.last_summary = time.time()
                    for acct in indigo.devices.iter("self.nhsAccount"):
                        if acct.enabled:
                            self._refresh_medicines_from_cache(acct.id)
                            self._update_summary(acct.id)
                            if acct.id not in self.logins and not self._checking(acct.id) \
                                    and acct.id not in self.login_needed:
                                self._plan_next_check(acct.id)
                self.sleep(10)
        except self.StopThread:
            pass

    def _interval(self, dev, task):
        """Seconds between checks for an area, or 0 if that area is switched off."""
        key, default = INTERVAL_PROPS[task]
        props = dev.pluginProps
        if task == "records" and key not in props and props.get("pollRecordsHours"):
            default = self._int(props.get("pollRecordsHours"), 6) * 60      # v1.1.2 setting
        minutes = self._int(props.get(key), default)
        if task == "keepalive":
            minutes = max(1, minutes)
        return max(0, minutes) * 60

    def _intervals(self, dev):
        return {task: self._interval(dev, task) for task in TASKS}

    def _reschedule_if_changed(self, dev_id):
        """Pick up new check frequencies straight away, without restarting the device."""
        dev = indigo.devices.get(dev_id)
        sched = self.schedule.get(dev_id)
        if dev is None or sched is None:
            return
        current = self._intervals(dev)
        previous = sched.get("_intervals")
        if previous == current:
            return
        if self._when_needed(dev):
            sched["_intervals"] = current          # only on/off matters; used at the next check
            return
        sched["_intervals"] = current
        if previous is None:
            return
        now = time.time()
        for task, secs in current.items():
            if secs == previous.get(task):
                continue
            if secs == 0:
                sched[task] = NEVER
            elif previous.get(task) == 0:
                sched[task] = now + 2               # just switched on: check now
            else:
                sched[task] = min(sched.get(task, now), now + secs)
            if task != "keepalive":
                key = INTERVAL_PROPS[task][0]
                self.logger.info(f"\"{dev.name}\": {AREA_NAMES.get(key, task)} "
                                 + ("checks switched off" if secs == 0 else f"now checked every {self._fmt_minutes(secs // 60)}"))

    @staticmethod
    def _fmt_minutes(minutes):
        if minutes % 1440 == 0:
            days = minutes // 1440
            return "day" if days == 1 else ("week" if days == 7 else f"{days} days")
        if minutes % 60 == 0:
            hours = minutes // 60
            return "hour" if hours == 1 else f"{hours} hours"
        return f"{minutes} minutes"

    def _run_task(self, dev_id, task):
        dev = indigo.devices.get(dev_id)
        client = self.clients.get(dev_id)
        sched = self.schedule.get(dev_id)
        if dev is None or client is None or sched is None:
            return
        secs = self._interval(dev, task)
        if (task == "records" and sched.pop("_recordsOnce", False)) or sched.get("_oneShot"):
            secs = 0
        sched[task] = time.time() + secs if secs else NEVER
        handlers = {
            "keepalive": lambda: client.extend(),
            "messages": lambda: self._poll_messages(dev, client),
            "courses": lambda: self._poll_courses(dev, client),
            "appointments": lambda: self._poll_appointments(dev, client),
            "records": lambda: self._poll_records(dev, client),
            "pharmacy": lambda: self._poll_pharmacy(dev, client),
        }
        try:
            handlers[task]()
            if not sched.get("_oneShot") and not self._when_needed(dev):
                sched["keepalive"] = time.time() + self._interval(dev, "keepalive")
            self._mark_ok(dev_id, clear_error=(task in ("keepalive", "courses")))
        except SessionExpired:
            self._handle_expired(dev_id)
        except ApiError as exc:
            self._mark_error(dev_id, f"{task}: {exc}")
        except Exception as exc:  # noqa
            self.logger.exception(exc)
            self._mark_error(dev_id, f"{task}: {exc}")
        finally:
            self._persist_session(dev_id, client)
            self._save_state(dev_id)
            if task != "keepalive":
                self._update_summary(dev_id)

    # --- messages ------------------------------------------------------------
    def _poll_messages(self, dev, client):
        try:
            meta = client.message_meta() or {}
        except ApiError as exc:
            self._warn_once(f"msg:{dev.id}", f"\"{dev.name}\": couldn't check messages – {exc}", hours=6)
            return
        unread = self._int(meta.get("unreadMessageCount"))

        latest = None
        try:
            msgs = [m for m in (client.messages() or {}).get("messages", []) if not m.get("removed")]
            msgs.sort(key=lambda m: str(m.get("sentTime") or ""), reverse=True)
            latest = msgs[0] if msgs else None
        except ApiError as exc:
            self.logger.debug(f"message list unavailable: {exc}")

        by_sender = ""
        try:
            senders = (client.senders() or {}).get("senders", [])
            by_sender = ", ".join(f"{s.get('name', '?')}: {s.get('unreadCount')}"
                                  for s in senders if self._int(s.get("unreadCount")))
        except ApiError as exc:
            self.logger.debug(f"sender list unavailable: {exc}")

        prev_id = dev.states.get("latestMessageId", "")
        states = {"unreadMessages": unread, "unreadBySender": by_sender, "messagesUpdated": now_str()}
        if latest:
            states.update({
                "latestMessageId": str(latest.get("id", "")),
                "latestMessageSender": str(latest.get("sender") or ""),
                "latestMessageTime": parse_datetime_local(latest.get("sentTime")),
                "latestMessageRead": bool(latest.get("read")),
            })
        self._set_states(dev, states)
        if latest and prev_id and str(latest.get("id")) != prev_id:
            self.logger.info(f"\"{dev.name}\": new NHS App message from {latest.get('sender') or 'unknown sender'}")
            self._fire("newMessage", dev)

    # --- record: test results and documents ----------------------------------
    @staticmethod
    def _new_ids(st, key, current):
        """IDs not seen before. The very first check only records what's already there."""
        seen = st.get(key)
        st[key] = sorted(set(seen or []) | set(current))
        return set() if seen is None else set(current) - set(seen)

    def _poll_records(self, dev, client):
        rec = client.my_record() or {}
        supplier = str(rec.get("supplier") or "")
        if supplier:
            audit = supplier.title() if supplier.isupper() else supplier
            if audit != client.audit_supplier:
                client.audit_supplier = audit
                client.dirty = True

        st = self.state.setdefault(dev.id, {})
        tests = (rec.get("testResults") or {}).get("data") or []
        docs = (rec.get("documents") or {}).get("data") or []

        test_dates = [d for d in (parse_datetime(t.get("date")) for t in tests) if d]
        doc_dated = [(parse_datetime(d.get("effectiveDate")), d) for d in docs]
        doc_dated = [x for x in doc_dated if x[0]]
        latest_doc = max(doc_dated, key=lambda x: x[0])[1] if doc_dated else {}

        self._set_states(dev, {
            "testResultCount": len(tests),
            "latestTestResultDate": max(test_dates).strftime("%Y-%m-%d") if test_dates else "",
            "documentCount": len(docs),
            "latestDocumentDate": date_str(latest_doc.get("effectiveDate")),
            "latestDocumentType": str(latest_doc.get("type") or ""),
            "recordsUpdated": now_str(),
        })

        new_tests = self._new_ids(st, "seenTests", {str(t["id"]) for t in tests if t.get("id")})
        if new_tests:
            n = len(new_tests)
            self.logger.info(f"\"{dev.name}\": {n} new test result{'s' if n != 1 else ''} in your GP record")
            self._fire("newTestResult", dev)
        new_docs = self._new_ids(st, "seenDocs",
                                 {str(d["documentIdentifier"]) for d in docs if d.get("documentIdentifier")})
        if new_docs:
            n = len(new_docs)
            self.logger.info(f"\"{dev.name}\": {n} new document{'s' if n != 1 else ''} in your GP record")
            self._fire("newDocument", dev)

    # --- appointments --------------------------------------------------------
    def _poll_appointments(self, dev, client):
        now = dt.datetime.now()
        st = self.state.setdefault(dev.id, {})
        items = []

        gp = client.appointments() or {}
        for a in gp.get("upcomingAppointments") or []:
            start = parse_datetime(a.get("startTime"))
            if not start or start < now - dt.timedelta(hours=1):
                continue
            end = parse_datetime(a.get("endTime")) or start + dt.timedelta(minutes=15)
            label = next((b for b in (a.get("type"), a.get("sessionName")) if b), "")
            items.append({
                "key": f"gp:{a.get('id')}", "kind": "GP", "start": start, "end": end,
                "title": "GP appointment" + (f" – {label}" if label else ""),
                "location": str(a.get("location") or ""),
            })

        try:
            if dev.id not in self.nhs_numbers:
                demo = client.demographics() or {}
                self.nhs_numbers[dev.id] = re.sub(r"\D", "", str(demo.get("nhsNumber") or ""))
            nhs = self.nhs_numbers.get(dev.id)
            if nhs:
                sc = client.secondary_summary(nhs) or {}
                for a in sc.get("upcomingAppointments") or []:
                    if str(a.get("status") or "").lower() == "cancelled":
                        continue
                    start = parse_datetime(a.get("dateTime"))
                    if not start or start < now - dt.timedelta(hours=1):
                        continue
                    specialty = str(a.get("specialty") or "").strip()
                    items.append({
                        "key": f"sc:{a.get('id')}", "kind": "Hospital", "start": start,
                        "end": start + dt.timedelta(minutes=30),
                        "title": "Hospital appointment" + (f" – {specialty}" if specialty else ""),
                        "location": ", ".join(x for x in (a.get("location"), a.get("provider")) if x),
                    })
                letters = self._new_ids(st, "seenLetters",
                                        {str(x["id"]) for x in (sc.get("attachments") or []) if x.get("id")})
                if letters:
                    n = len(letters)
                    self.logger.info(f"\"{dev.name}\": {n} new hospital letter{'s' if n != 1 else ''} or document")
                    self._fire("newDocument", dev)
        except ApiError as exc:
            self._warn_once(f"sc:{dev.id}", f"\"{dev.name}\": couldn't check hospital appointments – {exc}", hours=24)

        items.sort(key=lambda i: i["start"])
        nxt = items[0] if items else None
        self._set_states(dev, {
            "upcomingAppointments": len(items),
            "nextAppointment": f"{nxt['kind']} · {nxt['start'].strftime('%a %d %b %H:%M')}" if nxt else "",
            "nextAppointmentDate": nxt["start"].strftime("%Y-%m-%d %H:%M") if nxt else "",
            "nextAppointmentKind": nxt["kind"] if nxt else "",
            "nextAppointmentLocation": nxt["location"] if nxt else "",
            "appointmentsUpdated": now_str(),
        })

        new = self._new_ids(st, "seenAppts", {i["key"] for i in items})
        st["seenAppts"] = st["seenAppts"][-300:]
        for item in items:
            if item["key"] in new:
                self.logger.info(f"\"{dev.name}\": new {item['kind']} appointment on "
                                 f"{item['start'].strftime('%a %d %b at %H:%M')}")
        if new:
            self._fire("newAppointment", dev)

        self._sync_calendar(dev, items)

    def _sync_calendar(self, dev, items):
        cal_name = (dev.pluginProps.get("calendarName") or "").strip()
        if not cal_name:
            return
        if not self.calendar:
            self._warn_once("noek", "Calendar sync needs pyobjc-framework-EventKit, which isn't installed")
            return
        cal_map = self.state.setdefault(dev.id, {}).setdefault("calendar", {})
        to_utc = (lambda d: d.astimezone(dt.timezone.utc).replace(tzinfo=None))
        try:
            current = set()
            for item in items:
                current.add(item["key"])
                entry = cal_map.get(item["key"])
                status = "not_found"
                if entry:
                    status = self.calendar.update_event(entry["uid"], item["title"], item["location"],
                                                        to_utc(item["start"]), to_utc(item["end"]))
                if status == "not_found":
                    uid = self.calendar.create_event(cal_name, item["title"], item["location"],
                                                     "Added by the Indigo NHS plugin",
                                                     to_utc(item["start"]), to_utc(item["end"]))
                    self.logger.info(f"\"{dev.name}\": added {item['title']} to calendar '{cal_name}'")
                    entry = {"uid": uid}
                entry["start"] = item["start"].isoformat()
                cal_map[item["key"]] = entry
            for key in list(cal_map):
                if key in current:
                    continue
                start = parse_datetime(cal_map[key].get("start"))
                if start and start > dt.datetime.now():
                    self.calendar.delete_event(cal_map[key]["uid"])
                    self.logger.info(f"\"{dev.name}\": removed a cancelled appointment from calendar '{cal_name}'")
                cal_map.pop(key, None)
        except EventKitError as exc:
            self._warn_once(f"ek:{dev.id}", f"\"{dev.name}\": calendar sync – {exc}")

    # --- pharmacy ------------------------------------------------------------
    def _poll_pharmacy(self, dev, client):
        ph = (client.pharmacy() or {}).get("pharmacyDetails") or {}
        self.state.setdefault(dev.id, {})["pharmacyHours"] = ph.get("openingTimes") or []
        self._set_states(dev, {
            "pharmacyName": str(ph.get("pharmacyName") or "").title(),
            "pharmacyPhone": str(ph.get("telephoneNumber") or ""),
        })

    def _pharmacy_today(self, dev_id):
        hours = (self.state.get(dev_id) or {}).get("pharmacyHours") or []
        today = DAYS[dt.date.today().weekday()].lower()
        text = next((str(h.get("time") or "") for h in hours if str(h.get("day", "")).lower() == today), "")
        now = dt.datetime.now().strftime("%H:%M")
        spans = re.findall(r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})", text)
        open_now = any(a.zfill(5) <= now < b.zfill(5) for a, b in spans)
        return (text or ("Closed" if hours else "")), open_now

    # --- repeat medicines and prescription tracking --------------------------
    def _poll_courses(self, dev, client):
        data = client.courses() or {}
        courses = []
        for c in data.get("courses", []) or []:
            courses.append({
                "id": str(c.get("id", "")),
                "name": str(c.get("name") or "Unnamed medicine"),
                "details": flatten_text(c.get("details"))[:500],
                "lastIssueDate": date_str(c.get("lastIssueDate")),
                "nextIssueDate": date_str(c.get("nextIssueDate")),
                "lastRequested": date_str(c.get("lastRequested")),
                "requestable": bool(c.get("requestable")),
            })
        self.course_cache[dev.id] = courses
        self._save_course_cache()

        # Electronic Prescription Service tracking (pharmacy progress)
        tracked = []
        try:
            eps = client.eps_prescriptions() or {}
            current = [p for p in (eps.get("prescriptions") or []) if not p.get("isHistoric")]
            latest = max(current, key=lambda p: parse_date(p.get("date")) or dt.date.min, default=None)
            for p in current:
                for m in p.get("medications") or []:
                    tracked.append({"name": str(m.get("name") or ""), "status": str(m.get("status") or ""),
                                    "statusDate": parse_datetime_local(m.get("statusDate")),
                                    "date": date_str(p.get("date"))})
            self._set_states(dev, {
                "prescriptionTracking": "Supported" if eps.get("trackingEnabled") else "Not supported by pharmacy",
                "latestPrescriptionStatus": humanise((latest or {}).get("status")),
                "latestPrescriptionDate": date_str((latest or {}).get("date")),
            })
        except ApiError as exc:
            self._warn_once(f"eps:{dev.id}", f"\"{dev.name}\": couldn't check prescription tracking – {exc}", hours=24)
        self.eps_cache[dev.id] = tracked

        today = dt.date.today()
        upcoming = sorted(
            (c for c in courses if not c["requestable"] and c["nextIssueDate"]
             and parse_date(c["nextIssueDate"]) >= today),
            key=lambda c: c["nextIssueDate"],
        )
        self._set_states(dev, {
            "repeatCount": len(courses),
            "requestableCount": sum(1 for c in courses if c["requestable"]),
            "nextIssueName": upcoming[0]["name"] if upcoming else "",
            "nextIssueDate": upcoming[0]["nextIssueDate"] if upcoming else "",
            "coursesUpdated": now_str(),
        })
        self._refresh_medicines_from_cache(dev.id, allow_trigger=True)

    def _refresh_medicines_from_cache(self, account_id, allow_trigger=False):
        courses = self.course_cache.get(account_id)
        if courses is None:
            return
        for med in indigo.devices.iter("self.nhsMedicine"):
            if med.enabled and self._int(med.pluginProps.get("accountId")) == account_id:
                self._update_medicine(med, account_id, courses, allow_trigger=allow_trigger)
        self._order_reminder(account_id)

    @staticmethod
    def _match_tracked(course_name, tracked, since):
        key = (course_name.split() or [""])[0].lower()
        if not key:
            return None
        hits = [t for t in tracked
                if (t["name"].split() or [""])[0].lower() == key and (t["date"] or "") >= since]
        return max(hits, key=lambda t: t["date"] or "", default=None)

    def _update_medicine(self, med, account_id, courses, allow_trigger):
        course_id = med.pluginProps.get("courseId", "")
        course_name = med.pluginProps.get("courseName", "")
        course = next((c for c in courses if c["id"] == course_id), None)
        if course is None and course_name:
            course = next((c for c in courses if c["name"] == course_name), None)
            if course:
                props = med.pluginProps
                props["courseId"] = course["id"]
                med.replacePluginPropsOnServer(props)
        if course is None:
            self._set_states(med, {"onOffState": False, "requestable": False, "status": "Not found",
                                   "lastUpdated": now_str()})
            return

        today = dt.date.today()
        issued = parse_date(course["lastIssueDate"])
        requested = parse_date(course["lastRequested"])
        supply_days = max(1, self._int(med.pluginProps.get("supplyDays"), 28))
        low_days = max(0, self._int(med.pluginProps.get("lowSupplyDays"), 7))
        pending = bool(requested and (not issued or requested > issued))

        # where has the latest prescription got to?
        since = max([d for d in (issued, requested) if d], default=None)
        tracked = self._match_tracked(course["name"], self.eps_cache.get(account_id, []),
                                      since.isoformat() if since else "")
        if tracked and tracked["status"] not in ("", "NotTracked", "TrackingNotSupported"):
            progress, progress_date = humanise(tracked["status"]), tracked["statusDate"] or tracked["date"]
        elif pending:
            progress, progress_date = "Requested", requested.isoformat()
        elif issued and (today - issued).days <= supply_days:
            progress, progress_date = "Issued by GP", issued.isoformat()
        else:
            progress, progress_date = "Not requested", ""
        ready = any(w in progress.lower() for w in ("ready", "collect"))

        # when does the current supply run out?
        run_out = issued + dt.timedelta(days=supply_days) if issued else None
        days_left = (run_out - today).days if run_out else -1
        low = bool(run_out) and days_left <= low_days and not pending

        next_date = parse_date(course["nextIssueDate"])
        days = (next_date - today).days if next_date else -1
        requestable = course["requestable"]
        if ready:
            status = "Ready to collect"
        elif pending:
            status = "Requested"
        elif requestable:
            status = "Can request" + (f" – {days_left}d left" if run_out and days_left >= 0 else "")
        elif days > 0:
            status = f"Due in {days} day{'s' if days != 1 else ''}"
        else:
            status = "Not yet requestable"

        was_requestable = bool(med.states.get("requestable"))
        prev_progress = med.states.get("progress", "")
        previously_populated = bool(med.states.get("lastUpdated"))

        self._set_states(med, {
            "onOffState": requestable,
            "requestable": requestable,
            "status": status,
            "medicineName": course["name"],
            "medicineDetails": course["details"],
            "lastIssueDate": course["lastIssueDate"],
            "nextIssueDate": course["nextIssueDate"],
            "daysUntilNextIssue": days,
            "lastRequested": course["lastRequested"],
            "progress": progress,
            "progressDate": progress_date,
            "runOutDate": run_out.isoformat() if run_out else "",
            "daysUntilRunOut": days_left,
            "lowSupply": low,
            "lastUpdated": now_str(),
        })
        if not (allow_trigger and previously_populated):
            return

        if requestable and not was_requestable:
            self.logger.info(f"\"{med.name}\": {course['name']} can now be requested")
            self._fire("medicineRequestable", med)
        if prev_progress and progress != prev_progress:
            self.logger.info(f"\"{med.name}\": prescription is now {progress.lower()}")
            self._fire("progressChanged", med)
            if ready:
                self._fire("readyToCollect", med)
        notified = self.state.setdefault(account_id, {}).setdefault("lowNotified", {})
        if low and notified.get(str(med.id)) != course["lastIssueDate"]:
            notified[str(med.id)] = course["lastIssueDate"]
            when = "today" if days_left == 0 else f"in {days_left} days" if days_left > 0 else "now"
            self.logger.info(f"\"{med.name}\": {course['name']} runs out {when} – time to order")
            self._fire("lowSupply", med)

    def _order_reminder(self, account_id):
        acct = indigo.devices.get(account_id)
        if acct is None or not self._prop_bool(acct, "remindOrder", True):
            return
        low = [m.states.get("medicineName") or m.name for m in indigo.devices.iter("self.nhsMedicine")
               if self._int(m.pluginProps.get("accountId")) == account_id and m.states.get("lowSupply")]
        if low:
            self._reminder_open(account_id, "order", "Order repeat prescriptions", "Running low: " + ", ".join(low))
        else:
            self._reminder_close(account_id, "order")

    # =========================================================================
    # Reminders (Apple Reminders via Calendars & Reminders)
    # =========================================================================
    def _reminder_list(self, dev_id):
        dev = indigo.devices.get(dev_id)
        name = (dev.pluginProps.get("reminderList") or "") if dev else ""
        return "" if name in ("", "_none", "_err") else name

    def _reminder_open(self, dev_id, key, title, notes):
        list_name = self._reminder_list(dev_id)
        if not list_name:
            return
        open_ = self.state.setdefault(dev_id, {}).setdefault("reminders", {})
        if key in open_:
            return
        try:
            open_[key] = reminders.create(list_name, title, notes)
            self.logger.info(f"Created reminder '{title}' in '{list_name}'")
            self._save_state(dev_id)
        except Exception as exc:  # noqa
            self._warn_once(f"rem:{key}", f"Couldn't create the reminder '{title}' ({exc}). Will try again.", hours=6)

    def _reminder_close(self, dev_id, key):
        open_ = (self.state.get(dev_id) or {}).get("reminders") or {}
        if key not in open_:
            return
        reminder_id = open_.pop(key)
        try:
            if reminder_id:
                reminders.complete(reminder_id)
        except Exception as exc:  # noqa
            self.logger.debug(f"couldn't complete reminder: {exc}")
        self._save_state(dev_id)

    # =========================================================================
    # Summary: next action, pharmacy open now
    # =========================================================================
    def _update_summary(self, dev_id):
        dev = indigo.devices.get(dev_id)
        if dev is None:
            return
        meds = [m for m in indigo.devices.iter("self.nhsMedicine")
                if m.enabled and self._int(m.pluginProps.get("accountId")) == dev_id]
        hours_today, open_now = self._pharmacy_today(dev_id)
        pharmacy = dev.states.get("pharmacyName") or "the pharmacy"

        ready = [m for m in meds if m.states.get("status") == "Ready to collect"]
        low = [m for m in meds if m.states.get("lowSupply")]
        waiting = [m for m in meds if m.states.get("status") == "Requested"]
        appt_when = parse_datetime(dev.states.get("nextAppointmentDate"))

        if dev_id in self.code_waiting:
            action, attention = "Enter NHS security code", True
        elif dev_id in self.login_needed or (not self._when_needed(dev) and dev_id in self.expired
                                              and dev_id not in self.logins):
            action, attention = "Log in to the NHS App", True
        elif ready:
            action, attention = f"Collect from {pharmacy}" + ("" if open_now else " (closed now)"), True
        elif low:
            day = parse_date(min(m.states.get("runOutDate") or "9999-12-31" for m in low))
            action, attention = f"Order prescriptions – run out {day.strftime('%a %d %b') if day else 'soon'}", True
        elif appt_when and dt.timedelta(0) < appt_when - dt.datetime.now() < dt.timedelta(hours=48):
            action, attention = f"{dev.states.get('nextAppointmentKind')} appointment {appt_when.strftime('%a %H:%M')}", True
        elif waiting:
            action, attention = "Waiting for GP to issue prescription", False
        else:
            action, attention = "Nothing to do", False

        self._set_states(dev, {"nextAction": action, "needsAttention": attention,
                               "pharmacyHoursToday": hours_today, "pharmacyOpenNow": open_now})

    # =========================================================================
    # Session state
    # =========================================================================
    def _session_age(self, dev_id):
        started = (self.sessions.get(dev_id) or {}).get("startedAt")
        return int((time.time() - float(started)) / 60) if started else 0

    def _mark_ok(self, dev_id, clear_error=True):
        states = {"onOffState": True, "sessionStatus": "Active",
                  "sessionAgeMinutes": self._session_age(dev_id), "lastSuccess": now_str()}
        if clear_error:
            states["lastError"] = ""
        self._set_states(indigo.devices[dev_id], states)

    def _mark_error(self, dev_id, message):
        dev = indigo.devices[dev_id]
        self._warn_once(f"err:{dev_id}:{message[:40]}", f"\"{dev.name}\": {message}", hours=3)
        self._set_states(dev, {"lastError": message[:200]})

    def _handle_expired(self, dev_id):
        dev = indigo.devices[dev_id]
        age = self._session_age(dev_id)
        self.expired.add(dev_id)
        payload = self.sessions.get(dev_id) or {}
        payload["expired"] = True
        self.store.save(dev_id, payload)
        if self._when_needed(dev):
            # expected between checks – log in again only if a check was running
            was_checking = self._checking(dev_id)
            self.schedule[dev_id] = self._idle_schedule(dev)
            self._set_states(dev, {"onOffState": False, "sessionStatus": "Idle"})
            if was_checking:
                self.logger.debug("session had ended – logging in to finish the check")
                self.check_pending.add(dev_id)
                self._start_login(dev_id, headless=True, fire_on_fail=True)
            return
        self._set_states(dev, {"onOffState": False, "sessionStatus": "Expired", "sessionExpiredAt": now_str(),
                               "sessionLifetimeMinutes": age, "sessionAgeMinutes": age})
        if self._prop_bool(dev, "autoRelogin", True):
            self.logger.info(f"\"{dev.name}\": NHS App session ended after {age} minutes")
            self._start_login(dev_id, headless=True, fire_on_fail=True)
        else:
            self.logger.warning(f"\"{dev.name}\": NHS App session ended after {age} minutes. "
                                f"Use Open Login Window… on the device or the Log In action.")
            if self._prop_bool(dev, "remindLogin", True):
                self._reminder_open(dev_id, "login", "Log in to the NHS App for Indigo",
                                    "Open the NHS Account device on the Indigo Mac and use Open Login Window….")
            self._fire("sessionExpired", dev)

    def _persist_session(self, dev_id, client):
        if not client.dirty:
            return
        payload = self.sessions.get(dev_id)
        if payload is None:
            return
        payload["session"] = client.export()
        self.store.save(dev_id, payload)
        client.dirty = False

    # =========================================================================
    # Actions & menus
    # =========================================================================
    def actionLogin(self, action, dev):
        self._start_login(dev.id, headless=False)

    def _accept_code(self, dev_id, code):
        code = re.sub(r"\s", "", code or "")
        dev = indigo.devices[dev_id]
        if not code:
            self.logger.error(f"\"{dev.name}\": no security code entered")
            return False
        if dev_id not in self.code_waiting:
            self.logger.warning(f"\"{dev.name}\": no login is waiting for a security code right now")
            return False
        self.codes[dev_id] = code
        self.logger.info(f"\"{dev.name}\": security code passed to the login")
        return True

    def actionEnterCode(self, action, dev):
        self._accept_code(dev.id, self.substitute(action.props.get("code", "")))

    def buttonSendCode(self, valuesDict, typeId, devId):
        if devId in indigo.devices:
            if self._accept_code(devId, valuesDict.get("securityCode", "")):
                valuesDict["securityCode"] = ""
        return valuesDict

    def buttonForgetLogin(self, valuesDict, typeId, devId):
        if devId in indigo.devices:
            self.store.clear_blob("login", devId)
            self._set_states(indigo.devices[devId], {"savedLogin": False})
            self.logger.info(f"\"{indigo.devices[devId].name}\": saved NHS login details removed")
        self.pending_logins.pop(0, None)
        valuesDict["loginPassword"] = ""
        return valuesDict

    def actionSetFrequency(self, action, dev):
        area = action.props.get("area", "")
        if area not in AREA_NAMES:
            self.logger.error(f"\"{dev.name}\": unknown area for Set Check Frequency")
            return
        props = dev.pluginProps
        props[area] = str(self._int(action.props.get("minutes"), 60))
        dev.replacePluginPropsOnServer(props)
        self._reschedule_if_changed(dev.id)

    def validateActionConfigUi(self, valuesDict, typeId, devId):
        if typeId == "updateSession":
            try:
                parse_curl(valuesDict.get("curlText", ""))
            except ValueError as exc:
                errors = indigo.Dict()
                errors["curlText"] = str(exc)
                return False, valuesDict, errors
        return True, valuesDict

    def actionUpdateSession(self, action, dev):
        try:
            client = NhsClient(parse_curl(action.props.get("curlText", "")), self.logger)
            client.verify()
        except ValueError as exc:
            self.logger.error(f"\"{dev.name}\": {exc}")
            return
        except SessionExpired:
            self.logger.error(f"\"{dev.name}\": the NHS App rejected that session (401)")
            return
        except ApiError as exc:
            self.logger.error(f"\"{dev.name}\": test request failed – {exc}")
            return
        self._install_new_session(dev.id, client.export())
        self.logger.info(f"\"{dev.name}\": NHS App session updated from cURL")

    def actionRefreshNow(self, action, dev):
        self._check_now(dev.id)

    def buttonCheckNow(self, valuesDict, typeId, devId):
        if devId in indigo.devices:
            self._check_now(devId)
        return valuesDict

    def menuRefreshAll(self):
        for acct in indigo.devices.iter("self.nhsAccount"):
            if acct.enabled:
                self._check_now(acct.id)

    def _check_now(self, dev_id):
        dev = indigo.devices.get(dev_id)
        if dev is not None and self._when_needed(dev):
            self._start_check(dev_id, "asked")
        else:
            self._refresh(dev_id)

    def menuToggleDebug(self):
        self._set_debug(not self.debug)
        self.pluginPrefs["showDebugInfo"] = self.debug
        self.logger.info(f"Debug logging {'on' if self.debug else 'off'}")

    def menuShowStatus(self):
        accounts = list(indigo.devices.iter("self.nhsAccount"))
        if not accounts:
            self.logger.info("No NHS account devices yet")
        for acct in accounts:
            s = acct.states
            self.logger.info(f"── {acct.name} ──")
            self.logger.info(f"  Session: {s.get('sessionStatus')} (age {s.get('sessionAgeMinutes')} min, "
                             f"last lifetime {s.get('sessionLifetimeMinutes')} min, "
                             f"saved login: {'yes' if s.get('savedLogin') else 'no'})")
            self.logger.info(f"  Next action: {s.get('nextAction')}")
            if self._when_needed(acct):
                self.logger.info(f"  Checks: when needed – last {s.get('lastCheck') or 'never'}, next "
                                 f"{s.get('nextScheduledCheck') or '?'} ({s.get('nextCheckReason') or '-'})")
            self.logger.info(f"  Messages: {s.get('unreadMessages')} unread")
            self.logger.info(f"  Medicines: {s.get('repeatCount')} repeats, {s.get('requestableCount')} requestable "
                             f"now; pharmacy tracking {s.get('prescriptionTracking') or 'unknown'}")
            for med in indigo.devices.iter("self.nhsMedicine"):
                if self._int(med.pluginProps.get("accountId")) == acct.id:
                    m = med.states
                    self.logger.info(f"    • {m.get('medicineName') or med.name}: {m.get('status')} – "
                                     f"{m.get('progress')}, runs out {m.get('runOutDate') or '?'}")
            self.logger.info(f"  Next appointment: {s.get('nextAppointment') or 'none'}")
            self.logger.info(f"  Record: {s.get('testResultCount')} test results "
                             f"(latest {s.get('latestTestResultDate') or '-'}), {s.get('documentCount')} documents "
                             f"(latest {s.get('latestDocumentDate') or '-'})")
            self.logger.info(f"  Pharmacy: {s.get('pharmacyName') or '?'} – today {s.get('pharmacyHoursToday') or '?'}, "
                             f"{'open' if s.get('pharmacyOpenNow') else 'closed'} now")
            if s.get("lastError"):
                self.logger.info(f"  Last error: {s.get('lastError')}")

    def _refresh(self, dev_id):
        if dev_id in self.expired:
            self.logger.warning(f"\"{indigo.devices[dev_id].name}\": not logged in – use Open Login Window… first")
        elif dev_id in self.schedule:
            for task in TASKS:
                if task != "keepalive":
                    self.schedule[dev_id][task] = 0

    def _menu_device(self, valuesDict):
        dev_id = self._int(valuesDict.get("deviceId"))
        return dev_id if dev_id in indigo.devices else None

    @staticmethod
    def _menu_error(valuesDict, field, message):
        errors = indigo.Dict()
        errors[field] = message
        return False, valuesDict, errors

    # =========================================================================
    # Triggers
    # =========================================================================
    def triggerStartProcessing(self, trigger):
        self.triggers[trigger.id] = trigger

    def triggerStopProcessing(self, trigger):
        self.triggers.pop(trigger.id, None)

    def _fire(self, event_id, dev):
        for trigger in list(self.triggers.values()):
            if trigger.pluginTypeId != event_id:
                continue
            target = trigger.pluginProps.get("deviceId", "any")
            if target in ("any", "", None) or self._int(target) == dev.id:
                indigo.trigger.execute(trigger)

    # =========================================================================
    # Utils
    # =========================================================================
    @staticmethod
    def _int(value, default=0):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _prop_bool(dev, key, default):
        value = dev.pluginProps.get(key, default)
        if isinstance(value, str):
            return value.lower() in ("true", "1", "yes")
        return bool(value)

    def _minutes(self, dev, key, default):
        return max(1, self._int(dev.pluginProps.get(key), default))

    @staticmethod
    def _set_states(dev, values):
        dev.updateStatesOnServer([{"key": k, "value": v} for k, v in values.items()])
