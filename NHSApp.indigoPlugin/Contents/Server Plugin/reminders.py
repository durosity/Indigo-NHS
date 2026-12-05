"""
Apple Reminders through the Calendars & Reminders plugin, using the same
cross-plugin calls as BatteryWatch (createReminder / completeReminderById /
getReminderLists, which need Calendars & Reminders v4.2.11 or later).
"""
import indigo  # noqa

CALENDAR_PLUGIN_ID = "com.durosity.indigo.calendar"


def _plugin():
    try:
        plugin = indigo.server.getPlugin(CALENDAR_PLUGIN_ID)
    except Exception:  # noqa
        return None
    if plugin is None or not plugin.isEnabled():
        return None
    return plugin


def _get(result, key, default=None):
    try:
        return result.get(key, default)
    except Exception:  # noqa
        return default


def available():
    return _plugin() is not None


def reminder_lists():
    plugin = _plugin()
    if plugin is None:
        return None
    result = plugin.executeAction("getReminderLists", waitUntilDone=True)
    return [str(t) for t in result] if result else []


def create(list_name, title, notes="", due="+0", priority="1"):
    """Returns the reminder ID ('' if Calendars & Reminders can't report one). Raises on failure."""
    plugin = _plugin()
    if plugin is None:
        raise RuntimeError("the Calendars & Reminders plugin isn't installed or enabled")
    result = plugin.executeAction("createReminder", props={
        "targetList": list_name,
        "reminderName": title,
        "hasDueDate": bool(due),
        "dueDate": due or "",
        "dueTime": "",
        "priority": str(priority),
        "notes": notes,
    }, waitUntilDone=True)
    if result is None:
        return ""
    if not _get(result, "success", False):
        raise RuntimeError(_get(result, "error", "unknown error"))
    return str(_get(result, "reminderId", "") or "")


def complete(reminder_id):
    plugin = _plugin()
    if plugin is None or not reminder_id:
        return False
    result = plugin.executeAction("completeReminderById", props={"reminderId": reminder_id}, waitUntilDone=True)
    return bool(_get(result, "success", True))
