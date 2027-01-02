# Incident response runbook

What to do when ASTRAPHE's data may have been exposed: who to tell, by when, and what to
say. The service is for US residents only, so this covers US law. GDPR is out of scope
(see the last section).

> **Not legal advice.** The deadlines and duties below are summaries, current to the best of
> our knowledge in December 2026. Laws change; check each one when an incident happens, and
> get a lawyer if you can. Where this document says "verify", we haven't confirmed the
> detail.

Placeholders: **[OPERATOR LEGAL NAME / LLC]**, **[CONTACT EMAIL]**, **[POSTAL ADDRESS]**,
**[PHONE]**. Fill them in once and keep them current.

---

## 1. What counts as an incident

Treat any of these as an incident until you have ruled it out:

- Someone who shouldn't have seen user data could have: a leaked service-role key, Supabase
  JWT secret or database password; a stolen laptop with a kubeconfig or `.env`; a public
  bucket; an RLS policy that let one user read another's rows.
- **Data went somewhere users didn't authorize.** Under the FTC Health Breach Notification
  Rule this is a "breach of security" even with no hacker involved, for example health data
  sent to an AI provider, analytics SDK or advertiser the privacy policy doesn't allow.
- An admin action you didn't make (the **Admin route used** alert, or `admin.*` rows in
  `security_events` with an `actor_user_id` you don't recognise).
- An unknown MCP client, or one named like a trusted app (**MCP client registered** alert).
- A spike in refused requests (**API 401/403 spike** alert) followed by successful ones from
  the same source.
- A report sent to the security address in `SECURITY.md`.

### Where the evidence is

| Source | What it holds | Kept for |
|---|---|---|
| `public.security_events` (Postgres) | Admin actions, admin access refused, provider token link/unlink, account deletions, `is_admin` changes, MCP client registrations and consents, MFA factor changes. Append-only. | 365 days |
| Loki `{namespace="astraphe", logger="app.security"}` | The same backend events as log lines. | 365 days |
| Loki `{namespace="supabase", container=~".*auth.*"}` | Supabase Auth (GoTrue): sign-ins, token refreshes, MFA, OAuth client registration. | 365 days |
| Loki `{namespace="astraphe", logger="app.access"}` | Every API request: route, status, client IP, request id. | **30 days** |
| Prometheus `astraphe_http_requests_total` | Request counts by route and status. | Prometheus retention |
| Grafana Tempo | Traces. | 7 days (`infrastructure/observability/tempo-config.yaml`) |

**Access logs expire after 30 days.** In an incident, export the relevant window from Loki
(Grafana Explore, then Inspect, then Data, then Download) on the first day.

Useful queries:

```sql
-- Everything in the last 7 days, newest first
select occurred_at, event_type, actor_user_id, subject_user_id, source, details
from public.security_events
where occurred_at > now() - interval '7 days'
order by occurred_at desc;

-- Who did admin work
select * from public.security_events where event_type like 'admin.%' order by occurred_at desc;

-- MCP clients and consents
select * from public.security_events where event_type like 'mcp.%' order by occurred_at desc;
```

The service role can read and insert `security_events` but can't change or delete rows; a
trigger refuses `UPDATE`, `DELETE` and `TRUNCATE` for every role. Only
`public.purge_expired_security_events()` deletes, and only rows older than 365 days. It runs
daily from pg_cron when that extension is installed; otherwise run
`select public.purge_expired_security_events();` once a day (or at least monthly) so rows
aren't kept longer than the stated year.

---

## 2. Timeline

Day 0 is **discovery**: the first day you knew, or with reasonable diligence would have
known, that a breach happened. Most deadlines run from discovery, not from when you finish
investigating.

| When | Do this |
|---|---|
| **Hour 0** | Start the incident log (template in section 5). Write down the time and how you found out. |
| **Hours 0–24: contain** | Rotate whatever leaked (Supabase service-role key and JWT secret, database password, provider client secrets, `OAUTH_TOKEN_ENCRYPTION_KEY` (move the old key to `OAUTH_TOKEN_ENCRYPTION_KEYS_OLD` so stored tokens still decrypt, and revoke provider grants if the database leaked too), Redis credentials if set). Revoke sessions (`auth.sessions`) if user tokens may have leaked. Delete unknown MCP clients (`DELETE /auth/v1/admin/oauth/clients/{id}`). Turn off a leaking feature with its flag or by scaling the deployment down. Export logs (see above). Don't delete evidence. |
| **Within 24 hours: Garmin** | If the incident touches Garmin data, Garmin API credentials or systems that connect to Garmin, email security@garmin.com **and** call +1 913.440.3500 within 24 hours of confirming it (section 3.4). The same 24 hours applies to a security weakness that could expose Garmin data, even before anything is exploited. |
| **Days 1–3: scope** | Work out what data, which users, which states they live in (state from the profile; otherwise treat users as residents of every state you can't rule out), the date range, and who got the data. Decide whether it is a notifiable breach under each law in section 3. Record the reasoning, including a decision *not* to notify. |
| **Days 1–5: other partners** | Tell WHOOP and (if Strava data was involved) Strava, as their agreements require (section 3.4). Their deadlines can be shorter than the legal ones. |
| **By day 30** | Send individual notices and the state notices. Thirty days meets the strictest state deadlines we know of (for example Colorado, Florida and Washington). Massachusetts wants notice "as soon as practicable and without unreasonable delay". |
| **By day 60, at the latest** | FTC Health Breach Notification Rule deadline for individuals, the FTC (500 or more people) and the media (500 or more residents of one state). Don't wait for day 60: the rule says *without unreasonable delay*. |
| **After** | Fix the cause, write a short post-incident review, update this runbook. Breaches of fewer than 500 people go to the FTC within 60 days after the end of the calendar year. |

A law-enforcement request to delay notice must be documented (who asked, when, for how long).
Most of these laws allow the delay; resume notice as soon as it ends.

---

## 3. Who to notify

### 3.1 FTC Health Breach Notification Rule (16 CFR Part 318)

ASTRAPHE is very likely a **vendor of personal health records**: it pulls health data from
several sources (Garmin, WHOOP, user entries) into one account the user controls. The 2024
amendments made it explicit that health and fitness apps are covered and that an
unauthorized *disclosure* (not only a hack) is a breach.

- **Trigger:** acquisition of unsecured PHR identifiable health information of an individual
  without that individual's authorization. Data encrypted to the HHS standard, with the key
  not exposed, is "secured" and doesn't trigger the rule.
- **Individuals:** without unreasonable delay, **no later than 60 calendar days** after
  discovery. By email if the person has agreed to email notice (ASTRAPHE accounts are email
  accounts), plus at least one of in-app message, text or first-class mail. If contact
  details are out of date for 10 or more people, substitute notice: a conspicuous notice
  on the website home page for 90 days, or major print or broadcast media where they likely
  live, plus a toll-free number working for at least 90 days.
- **FTC:** 500 or more individuals: at the same time as the individual notices, and no
  later than 60 calendar days after discovery, using the FTC's Health Breach Notification
  form (on ftc.gov). Fewer than 500: keep a log, and report all of the year's breaches
  within 60 days after the end of the calendar year.
- **Media:** 500 or more residents of one state (or DC or a territory): prominent media
  outlets serving that state, within 60 calendar days of discovery.
- **Content of the individual notice:** what happened, including the date of the breach and
  the date of discovery; the kinds of data involved (for example health or fitness data,
  name, email); the full name or identity, if known, of any third party that acquired the
  data; steps people should take to protect themselves; what you are doing to investigate,
  limit the harm and prevent a repeat; and at least two ways to contact you (for example
  email, toll-free number, website, in-app, postal address).
- **Penalties:** civil penalties of more than $50,000 per violation (inflation-adjusted
  every year).

### 3.2 Massachusetts (M.G.L. c. 93H; 201 CMR 17.00)

The operator is in Massachusetts and Massachusetts residents use the service.

- **What it covers:** "personal information" is a resident's first name (or initial) and
  last name together with a Social Security number, driver's license or state ID number, or
  a financial account or credit/debit card number (with or without a code). ASTRAPHE doesn't
  store any of those (Stripe Checkout and Apple handle payment cards), so a breach of
  health data alone may not trigger 93H. **Notify anyway** if you're unsure; it costs little.
- **Timing:** as soon as practicable and without unreasonable delay once you know or have
  reason to know of a breach or of unauthorized use of personal information.
- **Attorney General and OCABR:** notify **both** the Massachusetts Attorney General and the
  Office of Consumer Affairs and Business Regulation (OCABR has an online breach form).
  Include: what happened, how many Massachusetts residents are affected, what you've done
  and plan to do, whether you maintain a written information security program (WISP; 201
  CMR 17.00 requires one), and the name of your business.
- **Resident notice:** must say the person can get a police report, how to request a free
  security freeze, and what information is needed to request one; if Social Security numbers
  were involved, offer at least 18 months of free credit monitoring. It **must not** say how
  the breach happened or how many residents are affected. You may not wait to send it until
  you know the total number affected; notify on a rolling basis.
- **WISP:** 201 CMR 17.00 requires a written information security program for anyone who
  holds Massachusetts residents' personal information. This runbook is one part of it.

### 3.3 Other states

Every state has a breach-notification law. Definitions and deadlines differ; the ones that
matter most for a health and fitness app:

- **Many states cover health or medical information, or an email or username plus password**,
  not only SSNs and card numbers. California (Cal. Civ. Code 1798.82; sample notice to the
  Attorney General if more than 500 Californians), Washington (RCW 19.255.010; notice within
  30 days, Attorney General if 500 or more Washingtonians), Colorado (30 days), Florida (30
  days), Texas (60 days; Attorney General if 250 or more Texans), Connecticut (60 days) and
  others. Verify the current definitions and deadlines for every state with affected
  residents.
- **Washington My Health My Data Act (RCW 19.373):** no separate breach-notice duty, but
  sharing consumer health data without consent violates the Act, and consumers can sue
  under the Consumer Protection Act. Nevada (SB 370) and Connecticut (consumer health data
  provisions) are similar. Treat an unauthorized disclosure of health data from residents
  of these states as a likely violation, notify, and stop the sharing at once.
- **California CCPA (Civ. Code 1798.150):** statutory damages for breaches caused by a lack
  of reasonable security, but only for businesses over the CCPA thresholds. ASTRAPHE is
  probably below them today; re-check yearly.
- **Hashed passwords:** Supabase stores passwords hashed. Most "username plus password"
  definitions are about credentials that would permit access; a hash database leak is still
  serious. Force password resets and notify.

### 3.4 Platform partners

Their agreements, not statutes, set these duties. Check the current agreement text during
the incident and record the exact clause and deadline here once confirmed.

| Partner | When | What to do |
|---|---|---|
| **Garmin** (Connect Developer Program Agreement §5.1(g)–(h)) | A confirmed breach or major security incident involving systems or data that connect to Garmin, **or** a security weakness that, if exploited, would threaten Garmin systems or data | Within **24 hours** of confirming it (or of finding the weakness): email **security@garmin.com** and call **+1 913.440.3500**. Do both; one isn't enough. Log the time of each. Then rotate the Garmin client secret and the webhook path tokens (`GARMIN_WEBHOOK_PATH_TOKEN`, `GARMIN_LIFECYCLE_PATH_TOKEN`), and pause the Garmin push endpoint if it's the entry point. |
| **WHOOP** (API terms, effective 2026-10-06) | Any incident involving WHOOP data or WHOOP client credentials | Notify WHOOP through the developer contact (verify the deadline in the API terms). Rotate the client secret; revoke affected users' WHOOP grants. |
| **Strava** (API Agreement) | If Strava data from before Strava was disabled is involved | Strava is off (`STRAVA_ENABLED=false`) and its data is being purged, but notify Strava if old Strava data was exposed (verify the API Agreement's notice clause). |
| **Apple** (App Store, Developer Program License Agreement) | If the iOS app, its signing keys, App Store Connect or in-app purchase data is involved | Verify the current DPLA for any notice duty. Revoke compromised certificates and keys in the developer account; contact Apple Developer Support. If a malicious build shipped, remove the app from sale first. |
| **Stripe** | If Stripe keys leaked | Roll the keys in the Stripe dashboard and tell Stripe support. Card data never reaches ASTRAPHE (hosted Checkout). |
| **Resend** | If the Resend API key leaked | Revoke the key; check sending logs for misuse. |

---

## 4. Notice templates

Edit every bracket. Keep notices plain and short. Never claim something the code doesn't do
(for example "encrypted" for data that wasn't).

### 4.1 Individual notice (email and in-app)

> **Subject:** Notice of a data security incident at ASTRAPHE
>
> We're writing to tell you about a security incident that involved some of your ASTRAPHE
> information.
>
> **What happened.** On [DATE OF BREACH, or "between DATE and DATE"], [PLAIN DESCRIPTION, for
> example "an unauthorized person used a leaked server key to read data from our database"].
> We discovered this on [DATE OF DISCOVERY].
>
> **What information was involved.** [LIST, for example: your name, email address, workout
> history, heart rate and sleep data from Garmin/WHOOP, coach chat messages]. [IF KNOWN: The
> information was obtained by NAME OF THIRD PARTY.] [Your password was not exposed. / Your
> password hash was exposed; please change your password.]
>
> **What we're doing.** [STEPS: for example, we revoked the key, signed everyone out, fixed
> the cause, and are reviewing our security.]
>
> **What you can do.** [STEPS: for example, change your ASTRAPHE password and any account
> where you use the same password; watch for phishing emails that mention ASTRAPHE;
> disconnect and reconnect Garmin or WHOOP in Profile, Connections.]
>
> **For more information.** Email [CONTACT EMAIL], call [TOLL-FREE NUMBER], visit
> [WEBSITE URL], or write to [OPERATOR LEGAL NAME / LLC], [POSTAL ADDRESS].
>
> [OPERATOR LEGAL NAME / LLC]

### 4.2 Massachusetts resident notice (add to 4.1, and remove what MA forbids)

For Massachusetts residents, **remove** the "What happened" details about how the breach
occurred and any count of affected people, and **add**:

> You have the right to obtain a police report about this incident. You may also place a
> security freeze on your credit reports, free of charge, which stops lenders from seeing
> your credit file without your permission. To place one, contact each of the three
> nationwide credit bureaus (Equifax, Experian and TransUnion) online, by phone or by mail.
> They may ask for your full name, Social Security number, date of birth, current and recent
> addresses, and proof of identity and address.
>
> [IF SSNs WERE INVOLVED: We are offering 18 months of free credit monitoring. To enroll:
> INSTRUCTIONS.]

### 4.3 FTC notice

Use the FTC's online Health Breach Notification form. Have ready: number of individuals;
dates of breach and discovery; type of breach (hack, unauthorized disclosure, lost device,
other); kinds of information; the third party that acquired it, if known; safeguards in
place before the breach; notice dates to individuals and media; your contact details.

### 4.4 Massachusetts Attorney General and OCABR

> To: Office of the Attorney General, Data Privacy and Security Division; and Office of
> Consumer Affairs and Business Regulation
>
> Business: [OPERATOR LEGAL NAME / LLC], [POSTAL ADDRESS], [CONTACT EMAIL], [PHONE]
>
> Nature of the breach: [DESCRIPTION, dates of breach and discovery]
>
> Massachusetts residents affected: [NUMBER] (notices sent on [DATE] / being sent on a rolling basis)
>
> Steps taken: [CONTAINMENT, INVESTIGATION, PREVENTION]
>
> Written information security program: [Yes / No]
>
> Credit monitoring offered: [Yes, 18 months / Not applicable: no SSNs involved]

### 4.5 Other state attorneys general

Use the state's online form where one exists. Otherwise send the 4.4 content (without the
Massachusetts-specific lines) plus a copy of the individual notice.

### 4.6 Media notice (500 or more residents of one state)

> [OPERATOR LEGAL NAME / LLC], which runs the ASTRAPHE training app, is notifying [NUMBER]
> [STATE] residents of a security incident discovered on [DATE]. [ONE-SENTENCE DESCRIPTION].
> The information involved was [KINDS OF DATA]. Affected users are being notified directly
> by email. People with questions can call [TOLL-FREE NUMBER] or visit [WEBSITE URL].

### 4.7 Website substitute notice

Post the media-notice text on the home page, conspicuously, for 90 days, with the toll-free
number, which must also work for 90 days.

### 4.8 Partner notice (Garmin, WHOOP, Strava, Apple)

Garmin: send this to security@garmin.com and also phone +1 913.440.3500, both within 24
hours (section 3.4). Cite the Garmin Connect Developer Program Agreement §5.1(g) for a
weakness or §5.1(h) for a breach.

> Subject: Security incident notice: ASTRAPHE ([YOUR APP / CLIENT ID])
>
> We're notifying you under [AGREEMENT, SECTION] of a security incident discovered on
> [DATE] that [involved / may have involved] [PARTNER] data for [NUMBER] users. [WHAT
> HAPPENED, DATES]. Data involved: [KINDS]. Credentials rotated: [WHICH, WHEN]. Next steps:
> [STEPS]. Contact: [NAME, EMAIL, PHONE].

---

## 5. Incident log template

Keep one per incident, outside the cluster (the cluster may be what's compromised).

```
Incident id:
Discovered (date, time, by whom, how):
Breach window (start, end):
Systems involved:
Data involved (kinds):
People affected (count; by state):
Third party that got the data (if known):
Contained (date, time, what was done):
Evidence exported (what, where):
Notifiable? (per law, with reasoning):
  FTC HBNR:
  Massachusetts 93H:
  Other states:
  Partners:
Notices sent (to whom, date, method, copy saved where):
Law-enforcement delay requested? (who, when, until):
Root cause:
Fixes:
Closed (date):
```

---

## 6. Admin MFA

Admin routes (`/v1/admin/*`) need a session that passed multi-factor authentication: the
JWT's `aal` claim must be `aal2`. This is `ADMIN_REQUIRE_MFA` in `backend/app/config.py`,
`true` by default. An admin without it gets `403` and an `admin.mfa_required` row in
`security_events`; a non-admin gets `403` and `admin.access_denied`.

Supabase Auth must allow TOTP. Locally that's `[auth.mfa.totp]` in `supabase/config.toml`
(on). On the self-hosted production GoTrue set `GOTRUE_MFA_TOTP_ENROLL_ENABLED=true` and
`GOTRUE_MFA_TOTP_VERIFY_ENABLED=true` and restart it.

### Rollout without locking yourself out

1. Turn TOTP on in the production GoTrue (above).
2. **Before** deploying a backend image with this change, add `ADMIN_REQUIRE_MFA=false` to
   the `astraphe-api` Secret. (A key in the Deployment's `env` overrides the Secret, so set
   it in the Secret only.)
3. Enroll a TOTP factor on the admin account (below), and enroll a second one as a backup
   (for example on another device).
4. Get an aal2 token and check that `GET /v1/admin/users` answers 200 with it.
5. Remove `ADMIN_REQUIRE_MFA` from the Secret (or set it to `true`) and restart the API.

### Enroll TOTP and get an aal2 token

There is no admin screen in the app; use the Supabase Auth API. `$SUPABASE_URL` is the
public Supabase URL and `$ANON` the anon key.

```sh
# 1. Sign in with the password: an aal1 session.
curl -s "$SUPABASE_URL/auth/v1/token?grant_type=password" \
  -H "apikey: $ANON" -H 'Content-Type: application/json' \
  -d '{"email":"[ADMIN EMAIL]","password":"[PASSWORD]"}'          # -> access_token (AAL1)

# 2. Enroll a TOTP factor (once). Add totp.secret or totp.uri to your authenticator app.
curl -s "$SUPABASE_URL/auth/v1/factors" \
  -H "apikey: $ANON" -H "Authorization: Bearer $AAL1" -H 'Content-Type: application/json' \
  -d '{"factor_type":"totp","friendly_name":"admin-phone"}'      # -> id (FACTOR_ID), totp.secret

# 3. Each time you need admin access: challenge, then verify the current code.
curl -s -X POST "$SUPABASE_URL/auth/v1/factors/$FACTOR_ID/challenge" \
  -H "apikey: $ANON" -H "Authorization: Bearer $AAL1"             # -> id (CHALLENGE_ID)
curl -s "$SUPABASE_URL/auth/v1/factors/$FACTOR_ID/verify" \
  -H "apikey: $ANON" -H "Authorization: Bearer $AAL1" -H 'Content-Type: application/json' \
  -d '{"challenge_id":"'$CHALLENGE_ID'","code":"123456"}'         # -> access_token (aal2)
```

Use that last `access_token` for admin calls. Verifying the first code also marks the factor
verified (an `mfa.factor_verified` row in `security_events`).

### Lost authenticator

Use the backup factor. Without one, remove the lost factor with the service role
(`DELETE $SUPABASE_URL/auth/v1/admin/users/{user_id}/factors/{factor_id}` with the
service-role key, or in Supabase Studio), then enroll again. Setting
`ADMIN_REQUIRE_MFA=false` also works as a short-term fallback. Each of these leaves a row in
`security_events`.

---

## 7. Alerts

Provisioned in `infrastructure/observability/grafana/alerts.yaml`, group `astraphe-security`
(folder Astraphe), emailed to the alert address:

| Alert | Fires when | Source |
|---|---|---|
| API 401/403 spike | More than 50 requests refused with 401/403 in 10 minutes | Prometheus `astraphe_http_requests_total` |
| Admin route used | Any `admin.*` security event in 5 minutes: admin routes used, or the admin account refused (no MFA, third-party token). Non-admins refused there are recorded (at most once per user per 10 minutes) but don't fire it. | Loki `app.security` |
| MCP client registered | Any `POST .../oauth/clients/register` reaching Supabase Auth in 15 minutes | Loki, `supabase` namespace |

"Admin route used" fires when you do admin work yourself; that's intended. If it fires when
you didn't, treat it as an incident.

---

## 8. GDPR (out of scope)

ASTRAPHE is for US residents only and has no EU or UK program. If that ever changes, the
GDPR adds a 72-hour deadline to notify the supervisory authority (Article 33) and a duty to
notify affected people without undue delay when the risk to them is high (Article 34). This
runbook would need a section for it first.
