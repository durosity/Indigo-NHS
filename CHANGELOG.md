# Changelog

## 1.00.1

- Info.plist: CFBundleVersion is now 1.0.0 – the Indigo Plugin Store requires the X.Y.Z form. No functional changes.

## 1.00.0

First public release. Unofficial and read-only: it never orders, books or cancels anything.

- Logs in to the NHS App website with Playwright Chromium; one NHS Account device per person, each with its own browser profile and encrypted data
- Optional saved NHS login (password encrypted on the Mac, never in the Indigo database), with security codes entered from the device, an action, a control page or Indigo Touch
- **When needed** check mode (default): no keep-alive or polling. Checks only when asked and on the day a medicine needs ordering, then each morning until it's ordered and every 2 days until it's issued, keeping the logins seen by the surgery's system to a handful per prescription
- **Continuously** mode with a separate frequency (or Off) for each area, changeable live and from the Set Check Frequency action
- Repeat medicines: requestable flag, next issue date, last issued/requested, run-out date from the supply length, running-low warnings, prescription progress (Requested → Issued by GP → pharmacy stages where the pharmacy supports tracking)
- GP and hospital appointments, with optional sync to a macOS calendar (changes and cancellations included)
- New test results and documents/letters flagged by date only; results themselves are never stored or logged
- Messages: unread count, per sender, latest sender and time
- Nominated pharmacy, today's hours and open-now
- Next Action summary state for dashboards, and Apple Reminders for ordering and logins via the Calendars & Reminders plugin
- Triggers: Session Expired, Security Code Needed, New Message, New Appointment, New Test Result, New Document or Letter, Medicine Became Requestable, Medicine Running Low, Prescription Progress Changed, Prescription Ready to Collect

Earlier private builds were numbered 1.0.0 to 1.1.4.
