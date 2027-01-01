# Compliance status

Where the December 2026 legal-compliance work stands: the decisions behind it, what's done, and what's still open. Pricing and hosting plans are in [BUSINESS_PLAN.md](BUSINESS_PLAN.md). This is not legal advice; the legal drafts in `docs/legal/` still need attorney review before launch.

Last updated: 2027-01-01.

## Decisions

- **US only.** No EU/UK service for now. GDPR would apply to anyone offering the service in the EU or UK, with no small-business exemption for health data, and it needs EU and UK representatives (Art. 27), impact assessments, transfer clauses and VAT registration. Revisit when there's EU demand.
- **Minimum age 13**, with parent or guardian consent for ages 13–17. Users under 13 are blocked and their data deleted.
- **Local AI only, for now.** Chat, vision and embeddings run on our own hardware, and Gemini is fully off. The rules for moving to a hosted provider are in [BUSINESS_PLAN.md](BUSINESS_PLAN.md#ai-provider-rules).
- **Strava disabled** until Strava gives written permission. Its 2026 API Policy bans AI use, embeddings, MCP exposure and caching for more than 7 days. Existing Strava data was purged on 2027-01-01.
- **Garmin through the official API only** (Connect Developer Program, Starter tier, push only). The password-based login is for self-hosters only, behind `GARMIN_CREDENTIAL_LOGIN_ENABLED`.
- **License: Apache 2.0** (January 2027). The project used PolyForm Noncommercial briefly after tag `apache-2.0-final`; those versions are now also offered under Apache-2.0. The name and logo stay reserved (`TRADEMARKS.md`). See `LICENSING.md`.
- **Governing law and venue: Massachusetts.** No LLC yet; if one is formed, it's a Massachusetts LLC.
- **No lawyer or insurance budget yet**, so the Terms of Service, in-app flows and disclaimers carry as much liability protection as possible.

## Done

**Code** (all merged and deployed by 2026-12-31, PRs #156–#179):
- Local-only AI and local embeddings
- Coach safety guardrails and crisis protocol
- Consent, terms acceptance, age gate and US residency check
- Honest privacy settings and generic lock-screen notifications
- Data export, correction and full deletion, plus provider unlinking
- Strava disabled, with a purge script
- Official Garmin connect flow and push handlers
- History import from files
- MCP data-source controls
- iOS App Store readiness, APNs push and HealthKit
- Stripe and Apple subscriptions with auto-renewal law compliance
- Legal drafts
- Relicensing
- Third-party notices
- Redis and network hardening
- Audit log, admin MFA and incident response runbook
- Encryption at rest
- Data retention

**Production operations** (2027-01-01):
- Redis requires a password. Network policies tightened in the `astraphe`, `observability` and `monitoring` namespaces.
- Kubernetes Secrets encrypted at rest on all three k3s servers.
- OAuth token encryption key moved to its own Secret (`astraphe-token-key`). All stored tokens verified on the current key, and `OAUTH_TOKEN_REJECT_PLAINTEXT=true`.
- `longhorn-encrypted` StorageClass created. Every volume holding app data now uses it: database, file storage, Redis, logs, traces, Grafana.
- Strava data purged: 59 workouts deleted, 345 stripped of Strava fields, no Strava data left.

## Open

**Needs the owner:**
- [ ] Off-site encrypted database backups: needs an S3-compatible bucket (`infrastructure/backups`).
- [ ] Move the offline key copies (k3s encryption config, token key, Longhorn passphrase) into a password manager, then delete the local copies.
- [ ] Garmin: confirm whether push notifications are signed and register the webhook, then set `GARMIN_CREDENTIAL_LOGIN_ENABLED=false`. It's still `true` in production so existing users keep syncing.
- [ ] Enroll admin TOTP, then set `ADMIN_REQUIRE_MFA=true`.
- [ ] Revoke the old Gemini API key, then delete the pre-change `astraphe-env` backup on the cluster node.
- [ ] Website: fill in the placeholders in the legal-pages PRs and merge them, then the pricing page.
- [ ] Mac/Xcode build and device tests for the iOS work (#163, #171, #172, #178, #179).
- [ ] Stripe prices and App Store Connect products (see [BUSINESS_PLAN.md](BUSINESS_PLAN.md#plans) and [BILLING.md](BILLING.md)).
- [ ] Attorney review of `docs/legal/*`, the minors flow and the arbitration and waiver language. Also ask whether earlier use of Gemini's free tier requires notice under the FTC Health Breach Notification Rule or Washington's My Health My Data Act.
- [ ] Garmin written approval for AI use and MCP sharing; Garmin Enterprise pricing from April 2027.
- [ ] Trademark search and filing for ASTRAPHE.
- [ ] Sales tax registration before the first web sale.

**Scheduled operations work:**
- [ ] About 2027-01-02: apply the Supabase-namespace network policies (`infrastructure/network-policies/supabase`) after a day of clean running.
- [ ] About 2027-01-08: delete the seven retained unencrypted Longhorn volumes left over from the encryption move. The old database volume still holds Strava data.
- [ ] Optional: switch the `supabase-db` StatefulSet's `volumeClaimTemplates` to `longhorn-encrypted` (`kubectl delete sts --cascade=orphan`, then re-apply).
- [ ] Optional: rotate the k3s cluster join token.

**Known issue:** `purge_strava_data.py` leaves a workout labelled as Strava when relabelling it would clash with another workout already holding the same session ID. It should delete the duplicate instead. Fixed by hand in production; the script fix isn't done yet.

## Runbook notes

- Migrations must be timestamped after the newest migration already applied, or CI's migrate step fails and the deploy is skipped. Rename a PR's migrations to the current UTC time before merging.
- Supabase `storage` requires an `imgproxy` pod on the same node (required pod affinity). Never scale `imgproxy` to 0 while `storage` needs to start.
- k3s servers are `k3s-5h03`, `k3s-5082` and `k3s-vcv2` (embedded etcd). `k3s-4ls2` is an agent. Restart servers one at a time.
