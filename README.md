# NHS – Indigo Plugin (unofficial)

[Latest release](https://github.com/durosity/Indigo-NHS/releases/latest) · plugin ID `com.durosity.indigoplugin.nhsapp`

Brings your NHS App messages, repeat prescriptions, appointments, GP record
updates and pharmacy into Indigo – mainly so you never forget to order.

> **Unofficial.** Uses the private JSON APIs behind the NHS App website. Not
> affiliated with or supported by the NHS, may break whenever the NHS App
> changes, and may be contrary to the NHS login terms of use. Personal use.

The plugin is **read-only**: it never orders, books or cancels anything.

## Installing

Download `NHSApp.indigoPlugin.<version>.zip` from the latest release, unzip it and double-click
`NHSApp.indigoPlugin`. Indigo installs Playwright, requests, cryptography and the EventKit
bridge from `requirements.txt` on first start; Playwright's Chromium is downloaded once
(~150 MB) if it isn't already on the Mac. Calendar sync needs Calendar access for Indigo.

## Devices

**NHS Account** (sensor – on while the session is alive)
- Session status, age, last lifetime, login stage, whether login details are saved
- **Next Action** – one line for dashboards: *Log in*, *Enter NHS security code*,
  *Collect from Tesco*, *Order prescriptions – run out Fri 13 Nov*, *GP appointment Tue 10:30*,
  *Waiting for GP*, *Nothing to do* – plus a **Needs Attention** flag
- Messages: unread count, per sender, latest sender/time
- Medicines: repeats, requestable now, next due, pharmacy tracking status
- Appointments: GP and hospital – next appointment, date, type, location, count
- GP record: number and latest date of test results and documents (never the results)
- Pharmacy: name, phone, today's hours, open now

**NHS Repeat Medicine** (sensor – on when it can be requested)
- Status, progress (*Requested → Issued by GP → pharmacy stages*), last issued,
  next issue date, **runs out on / days until run out**, running low

## Triggers

Session Expired · Security Code Needed · New Message · New Appointment ·
New Test Result · New Document or Letter · Medicine Became Requestable ·
Medicine Running Low · Prescription Progress Changed · Prescription Ready to Collect

## Accounts and logging in

Create one **NHS Account** device per person – each has its own login, Chromium
profile, encrypted data, reminders and calendar sync. Everything to do with
logging in is in the device's settings:

- **Email / Password** – optional; the password is saved encrypted on the Mac,
  never in the Indigo database. **Forget Saved Login** removes it.
- **Open Login Window…** – opens Chromium on the Indigo Mac (new devices do this
  automatically when saved). Saved details are filled in.
- **Security code + Send Code** – for when NHS login sends a code during a login.
  The **Enter Security Code** action does the same from a control page or
  Indigo Touch (supports `%%v:ID%%`).

The first login for each person has to be done by them, as the security code goes
to their phone or email.

When a session ends the plugin tries, in order: the saved Chromium profile
(presses Continue – no typing), the saved email and password (submitted at most
once per attempt), then asks for a security code (*Security Code Needed* trigger
plus a reminder). Only if all of that fails does *Session Expired* fire.

## How often it checks

Every medicines, appointments or GP record check goes through to the surgery's
clinical system (SystmOne practices may email you each time), so there are two modes:

**When needed** (default) – no keep-alive, no polling. The plugin logs in, checks
the areas that aren't Off, and goes idle. It only does that:
- when you click **Check Now** on the device (or use the Check Now action), and
- on the day a medicine needs ordering: its run-out date less the warning days
  (e.g. 56 days' supply, 7 days' warning → day 49), or the GP's next request date if
  sooner, at the time you choose (default 09:00). While something is due it checks
  each morning until it's ordered, then every 2 days until it's issued, then plans
  the next cycle.

Run-out countdowns, Next Action and reminders still update daily – they're worked
out locally. *Next Scheduled Check* shows when and why it will next log in.

**Continuously** – keeps the session alive and checks each area on its own
frequency (5 minutes to weekly, or Off). The **Set Check Frequency** action
changes these from automations.

## Reminders and calendar

- Pick a Reminders list on the account device (needs Calendars & Reminders
  v4.2.11+). The plugin adds *Order repeat prescriptions* when medicines run low
  and *Log in* / *Enter security code* reminders, and completes them when sorted.
- Enter a calendar name to have GP and hospital appointments added to it.
  Changed appointments are updated and cancelled ones removed.

## Prescription tracking

"Ready to collect" depends on your pharmacy supporting NHS App tracking. If the
account shows *Pharmacy Tracking: Not supported by pharmacy*, progress stops at
*Issued by GP*.

## Privacy

Everything sensitive is Fernet-encrypted in
`Preferences/Plugins/com.durosity.indigoplugin.nhsapp/sessions/` (session, saved
login, bookkeeping); the Chromium profile is in `chromium-profiles/`. Both are
deleted with the account device. Treat that folder and its backups as access to
your NHS record. Debug logging shows endpoints and status codes only.

## API notes (web app v4.83.2, Nov 2026)

| Host / endpoint | Used for |
|---|---|
| api `/v1/session`, `/v1/session/extend` | session check, keep-alive |
| api `/v1/patient/courses` | repeat medicines |
| api `/v1/patient/appointments` | GP appointments |
| api `/v1/patient/my-record` | test results, documents, GP supplier |
| api `/v1/patient/nominated-pharmacy` | pharmacy and opening hours |
| api `/v1/patient/demographics` | NHS number (memory only) for hospital data |
| api `/v1/api/users/me/messages…` | messages (bearer token) |
| epsadapterapi `/api/v1/prescriptions` | pharmacy tracking (needs `audit-supplier`) |
| secondarycareadapterapi `/v1/SecondaryCare/summary/{nhs}` | hospital appointments, letters |

Ordering (for later): GP Connect `POST v1/prescriptions/task` and
`prescription reorder status by id`.

## Licence

MIT
