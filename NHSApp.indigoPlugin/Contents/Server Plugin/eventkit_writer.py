"""
Direct EventKit calendar writer – a trimmed copy of the one in the AA
Instructor plugin (create / update-only-if-changed / delete by event UID,
plus the osascript permission poke copied from Calendars & Reminders).
"""
import calendar as _calendar
import subprocess


class EventKitError(Exception):
    pass


class EventKitWriter:
    def __init__(self, logger=None):
        self.logger = logger
        self._store = None
        self._access_confirmed = False

    def _poke_calendar_app(self):
        try:
            result = subprocess.run(
                ["osascript", "-e", 'tell application "Calendar" to count calendars'],
                capture_output=True, encoding="utf-8", errors="replace", timeout=15,
            )
            stderr = (result.stderr or "").strip()
            if result.returncode != 0 and ("1743" in stderr or "not allowed" in stderr.lower()):
                raise EventKitError(
                    "Calendar access not granted. Open System Settings > Privacy & Security > Automation "
                    "(and > Calendars) and allow access for osascript / IndigoServer, then try again."
                )
        except subprocess.TimeoutExpired:
            raise EventKitError("Calendar.app permission check timed out – a permission dialog may be waiting")

    def _get_store(self):
        if self._store is None:
            from EventKit import EKEventStore
            self._store = EKEventStore.new()
        return self._store

    def _ensure_access(self):
        if self._access_confirmed:
            return
        self._poke_calendar_app()
        from EventKit import EKEntityTypeEvent
        try:
            self._get_store().calendarsForEntityType_(EKEntityTypeEvent)
        except Exception as exc:  # noqa
            raise EventKitError(f"EventKit access not granted (Privacy & Security > Calendars): {exc}")
        self._access_confirmed = True

    def _find_calendar(self, name):
        from EventKit import EKEntityTypeEvent
        for cal in self._get_store().calendarsForEntityType_(EKEntityTypeEvent):
            if cal.title() == name:
                return cal
        raise EventKitError(f"Could not find a macOS calendar named '{name}'")

    @staticmethod
    def _to_nsdate(dt_utc):
        from Foundation import NSDate
        return NSDate.dateWithTimeIntervalSince1970_(_calendar.timegm(dt_utc.timetuple()))

    def create_event(self, calendar_name, title, location, notes, start_utc, end_utc):
        self._ensure_access()
        from EventKit import EKEvent
        store = self._get_store()
        event = EKEvent.eventWithEventStore_(store)
        event.setTitle_(title)
        event.setCalendar_(self._find_calendar(calendar_name))
        event.setStartDate_(self._to_nsdate(start_utc))
        event.setEndDate_(self._to_nsdate(end_utc))
        event.setAllDay_(False)
        if location:
            event.setLocation_(location)
        if notes:
            event.setNotes_(notes)
        ok, error = store.saveEvent_span_error_(event, 0, None)
        if not ok:
            raise EventKitError(f"Failed to create event '{title}': {error}")
        return event.eventIdentifier()

    def update_event(self, event_uid, title, location, start_utc, end_utc):
        """Returns 'not_found', 'updated' or 'unchanged' (only saves real changes)."""
        self._ensure_access()
        store = self._get_store()
        event = store.eventWithIdentifier_(event_uid)
        if event is None:
            return "not_found"
        new_start, new_end = self._to_nsdate(start_utc), self._to_nsdate(end_utc)
        changed = False
        if event.title() != title:
            event.setTitle_(title)
            changed = True
        if not event.startDate().isEqualToDate_(new_start):
            event.setStartDate_(new_start)
            changed = True
        if not event.endDate().isEqualToDate_(new_end):
            event.setEndDate_(new_end)
            changed = True
        if location and (event.location() or "") != location:
            event.setLocation_(location)
            changed = True
        if not changed:
            return "unchanged"
        ok, error = store.saveEvent_span_error_(event, 0, None)
        if not ok:
            raise EventKitError(f"Failed to update event '{title}': {error}")
        return "updated"

    def delete_event(self, event_uid):
        self._ensure_access()
        store = self._get_store()
        event = store.eventWithIdentifier_(event_uid)
        if event is None:
            return False
        ok, error = store.removeEvent_span_error_(event, 0, None)
        if not ok:
            raise EventKitError(f"Failed to delete event {event_uid}: {error}")
        return True
