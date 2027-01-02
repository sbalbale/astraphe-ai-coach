# Business plan: pricing, costs and hosting

Decisions and estimates from the January 2027 planning, after the compliance work (see [COMPLIANCE_STATUS.md](COMPLIANCE_STATUS.md)). Prices and costs are estimates as of 2027-01-01, mostly from third-party price trackers. Check the providers' own pricing pages before relying on a number.

Prices themselves live in Stripe and App Store Connect. The code reads price and product IDs from config (see [BILLING.md](BILLING.md)), so a price change doesn't need a deploy. Never hardcode a price in the UI.

## Plans

| Plan | Web (Stripe) | iPhone (App Store) | What's included |
|---|---|---|---|
| Free | $0, forever | $0 | Data sync (Garmin, WHOOP, Apple Health, intervals.icu, file import), dashboards, readiness, history import, and the Claude/MCP connector (it runs on the user's own AI assistant, so it costs us no AI compute). Export and deletion are always free. **No AI coach after the trial.** |
| Trial | 14 days, no card | same | Full Premium, AI coach included. Never turns into a paid plan on its own. |
| Premium monthly | $9.99 | $10.99 | AI coach (fair use), plan import, debriefs, coach memory |
| Premium annual | $79.99 (~33% off monthly) | $89.99 | same |
| Founding member | $59.99/yr | $67.99/yr | Everything in Premium. First 100 subscribers only; the price holds while the subscription stays active. If it lapses, the founding price is gone. |

- **iPhone prices are higher** to cover Apple's 15% (Small Business Program), so a subscriber nets about the same either way. In the US App Store the app links out to the cheaper web price, which the US link-out rules (App Review Guideline 3.1.1(a)/3.1.3 and the US court injunction) allow. Re-check before each App Review.
- **Minors (13–17) can subscribe**, but whoever pays must be 18+ or the athlete's parent or guardian. Web checkout asks for that acknowledgment. On iPhone, Apple's Family Sharing and Ask to Buy handle it.
- **No team or coach plan.** A coach seeing minors' health data raises consent questions, so it's off the table for now.
- Sales tax is added on the web (Stripe Tax). Apple calculates and collects it for in-app purchases.
- Auto-renewal law: price, renewal period, how to cancel and "plus tax" must sit next to the subscribe button. Annual plans get a reminder before renewal. See `docs/legal/SUBSCRIPTION_TERMS.md` and the website's Subscription Terms.

## Net revenue per subscriber

Assumed fees: Stripe card 2.9% + 30¢, Stripe Billing 0.7%, Stripe Tax 0.5%; Apple 15%.

| Plan | Web nets | iPhone nets |
|---|---|---|
| Monthly | ~$9.28/mo | ~$9.34/mo |
| Annual | ~$76.41/yr (~$6.37/mo) | ~$76.49/yr |
| Founding | ~$57.23/yr (~$4.77/mo) | ~$57.79/yr |

With about 60% of subscribers on annual plans, the blend is roughly **$7.50 a month per paying subscriber**.

## Costs today (home lab)

Everything runs on our own k3s cluster and GPU box: chat and vision on Qwen4-35B-A3B, embeddings on Qwen3-Embedding-0.6B. Cash cost per user is about zero (electricity aside). The real limits are:

- **GPU capacity.** One box can answer only so many chats at once. The "fair use" clause in the terms exists for this.
- **Garmin.** The Starter tier caps at about 1,000 users. Enterprise billing starts in April 2027 (amount unknown).
- **Uptime.** A home lab has no redundancy, which is the main reason to move to a cloud provider.

## Moving to the cloud (when revenue is real)

Plan: move to GCP or AWS for uptime, and use a **pay-per-token AI API instead of renting a GPU**.

| Piece | Estimate |
|---|---|
| Managed Postgres with a standby (RDS Multi-AZ or Cloud SQL HA) | ~$100–240/mo |
| App servers (API, MCP, Redis) | ~$100–200/mo |
| Backups, logs, data transfer | ~$50–100/mo |
| **Fixed total** | **~$300–450/mo** |
| AI, per active Premium user | ~$0.20/mo (hosted Qwen) · ~$1–1.20 (hosted DeepSeek) · ~$2–3 (OpenAI mid-size) |
| Free users | $0 (no coach) |
| Trial users | one-off AI cost during the 14 days, which works as a signup cost |

**Break-even: about 45–100 paying subscribers**, depending on the AI provider. For comparison, renting a cloud GPU would have cost about $1,000–1,900/mo on its own and needed about 140–260 subscribers.

**When to move:** once net subscription revenue covers the cloud bill with room to spare, say 1.5× for three months running.

**Founding plan:** $59.99/yr stays profitable with every provider. It nets about $42/yr per founder on hosted Qwen, ~$30 on DeepSeek and ~$14 on OpenAI, after a ~$15/yr share of the cloud bill. Pricing it at cost was considered and rejected: the price is locked, and a locked near-cost price loses money once costs rise.

## AI provider rules

The app serves 13–17-year-olds, so the provider's terms must allow apps used by minors.

| Option | Verdict |
|---|---|
| **Gemini API / Vertex AI** | **Not allowed.** Both sets of terms forbid services "directed towards or … likely to be accessed by individuals under the age of 18" (Gemini API Additional Terms; Google Cloud Service Specific Terms §20(d)). Sending only adults' chats there doesn't help: the test is the app's audience. |
| **OpenAI API** | **Allowed, with safeguards** (OpenAI's under-18 API guidance). The app already has most of them: AI disclosure, age gate and parental consent, crisis guard, no weight-loss or dieting advice for minors. Add OpenAI's moderation check for minors before switching. OpenAI recommends its current top models for minors, so budget for the mid-size model. |
| **OpenRouter** | **Unclear.** Cheapest route to the same Qwen model we run now, but its terms (since about September 2026) require users to be 18+, and they don't say whether an app's teenage end users count. Get written confirmation first. If using it, set `zdr: true` and `data_collection: "deny"`, and pin the allowed hosts. |
| **A US host selling Qwen or DeepSeek directly** | **Allowed if their terms permit teen apps** (check before signing up). One company instead of two, and the same models. |
| **DeepSeek's or Alibaba's own APIs** | **Never.** That would send US minors' health data to China-based companies. The DOJ Data Security Program (28 CFR Part 202, in force since April 2025) restricts giving them bulk US sensitive data, health data included, and as we read it the rule counts anonymized or de-identified data too. Anonymizing doesn't fix this: coach chats are inherently health data, free text can't be reliably de-identified, and the disclosure alone would lose parents' trust. Use the same open models from a US host instead. |

Model choice: **Qwen4-35B-A3B** is what we run today, so moving to a hosted copy changes nothing about how the coach behaves. **DeepSeek V4.x** is larger and stronger, but switching means re-testing the coach's safety rules, especially the rules for minors.

### Before switching to any hosted AI provider

1. Confirm in writing that the provider's terms allow apps used by 13–17-year-olds. Use the paid tier with no training on our data, and zero data retention if they offer it.
2. Keep `LLM_SCRUB_IDENTIFIERS` on, once the identifier-stripping PR has merged (names, emails, phone numbers, coordinates, addresses and links are stripped before anything reaches a model; see [AI_COACH.md](AI_COACH.md)). This is minimization, not anonymization. Images sent for plan import can't be scrubbed.
3. Point `OPENAI_API_BASE_URL`, `OPENAI_API_KEY` and `LLM_MODEL` at the provider; the app already uses the OpenAI request format.
4. Embeddings: either keep a small self-hosted embedding model or use the provider's. If the vector size changes from 1024, send a `dimensions` setting or migrate, then run `backend/scripts/reembed_memories.py`.
5. Re-run the coach safety tests: crisis handling, red flags, minors' rules.
6. Update the privacy policy, the Consumer Health Data policy, the subprocessors list, the AI-processing consent text, `docs/legal/MODEL_LICENSES.md`, and the website's "the coach runs on our own servers" wording. Then bump the consent version so users re-consent.

## Pricing decisions log

- 2027-01-01: Free includes no AI coach after the trial. A 5-messages-a-week free allowance was considered and dropped.
- 2027-01-01: Annual price set at $79.99 (down from the $99.99 in the original upgrade screens).
- 2027-01-01: Founding plan kept at $59.99/yr for the first 100 subscribers, instead of a near-cost price.
- 2027-01-01: iPhone prices set higher to cover Apple's fee, instead of matching the web.
- 2027-01-01: No team plan.
