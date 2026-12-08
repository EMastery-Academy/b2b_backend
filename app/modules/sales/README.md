# CRM workflow — B2B Sales Academy on Bitrix24

This module carries every Sales Academy lead from the landing-page form to a won or lost
deal. **Bitrix24 is where the sales team works** and the source of truth for stages. **This
backend owns the process**: it stores the lead, creates and assigns it in Bitrix, sends the
emails, triggers WhatsApp, creates tasks, runs the follow-up timers and reacts to every stage
change until the deal is closed.

- [0. Automation matrix v2 and Bitrix simulator (2026-12-07)](#0-automation-matrix-v2-and-bitrix-simulator-2026-12-07)
- [0b. Landing-page form webhooks (Framer)](#0b-landing-page-form-webhooks-framer)
- [0c. Bitrix fallback layers (webhook → Bitrix24 app proxy)](#0c-bitrix-fallback-layers-webhook--bitrix24-app-proxy)
- [0g. Backend marketing automations (2026-12-08)](#0g-backend-marketing-automations-2026-12-08)
- [1. The big picture](#1-the-big-picture)
- [2. Lead intake](#2-lead-intake)
- [3. Lead journey](#3-lead-journey)
- [4. Deal journey](#4-deal-journey)
- [5. How Bitrix changes reach the journeys](#5-how-bitrix-changes-reach-the-journeys)
- [6. Stage mapping (crm.emasteryacademy.com)](#6-stage-mapping-crmemasteryacademycom)
- [7. Messages](#7-messages)
- [8. Safety rules](#8-safety-rules)
- [9. Bitrix permissions and retiring old automations](#9-bitrix-permissions-and-retiring-old-automations)
- [10. Configuration](#10-configuration)
- [11. Operations](#11-operations)
- [12. Code map and tests](#12-code-map-and-tests)

---

## 0. Automation matrix v2 and Bitrix simulator (2026-12-07)

The customer messages follow `b2b_sales_academy/automation_scripts.docx.md`, which replaces the
20-row matrix in `automations.txt`. The script has two tracks:

- **Track 1, the responsive customer:** rows 1–20, the same row numbers and step keys
  (`r01:email` …) as before, so prod's step log never sends anything twice.
- **Track 2, the hesitant customer:** four sequences, A–D. Each one ends in Nurturing.

The matrix is data in `domain/automation_matrix.py` (`MATRIX` and `SEQUENCES`), and the journeys
read their delays from it. `CRM_MATRIX_ONLY=true` (the default) turns off the older extra customer
messages described in §3–§4. Internal rep tasks and escalations stay on.

**Track 1**

| # | Stage | When | Channel | Message key | Tag | Runs in |
|---|---|---|---|---|---|---|
| 1–2 | Form submitted | now | email / WA | `lead_welcome` / `sa_welcome` | SA-Registered | LeadJourney (then starts sequence A) |
| 3–4 | Meeting booked (lead meeting field set) | now; again if moved | email / WA card (image) | `meeting_confirmed` / `sa_booked_card` | SA-Booked | LeadJourney |
| 5–7 | Before the meeting | −24 h / −3 h / −15 min | email / WA / WA | `meeting_reminder_24h` / `sa_reminder_3h` / `sa_reminder_15m` | — | LeadJourney |
| 8–9 | Attended: lead → *Meeting Done* (`UC_MEETDONE`) or *Good Lead*, or deal → *تم الاجتماع* | meeting end + 1 h | email / WA | `attended_thanks` / `sa_attended_thanks` | SA-Attended (once per customer) | LeadJourney, else DealJourney; then sequence C |
| — | Attendance not marked | meeting end | rep task | "سجّل حضور جلسة …" | — | LeadJourney |
| 10 | No-show: lead → *Meeting Missed* (`UC_JJYS0W`) | marked | sequence B | — | SA-NoShow | LeadJourney |
| 13 | Nurturing (also *Retarget* / *Not a Lead*) | 0 / +7 d / +14 d | email | `nurture_1..3` | — | NurtureWorkflow `crm-nurture-{uuid}` |
| 14 | Deal → *Sent/Follow up* | now | email | `proposal_sent` | SA-Quote | DealJourney (then sequence D) |
| 18–19 | Deal → *Won* | now | email / WA | `deal_won` / `sa_won` | SA-Won (once per customer) | DealJourney |
| 20 | Webinar | on demand | email | `webinar_invite` | audience = a tag | WebinarCampaignWorkflow, `POST /admin/crm/campaigns/webinar` |

Rows 11–12 and 15–17 are now part of sequences B and D. Journeys that started before this
release still run them the old way (see "Safe rollout" below).

**Track 2: the sequences** (`workflows/sequence_workflow.py`, `HesitantSequenceWorkflow`, id
`crm-seq-{sequence}-{lead uuid | deal-<id>}[-{ref}]`)

| Seq | Started when | Rows (offset from the anchor; step key, message) | Stops when |
|---|---|---|---|
| A `nobooking` | lead created; anchor = intake | `nb1` +4 h WA `sa_nobooking_4h` (tag SA-NoBooking) · `nb2` d1 email `nobooking_d1` · `nb3` d3 WA `sa_nobooking_d3` · `nb4` d5 email `nobooking_video_d5` · `nb5` d7 WA `sa_nobooking_d7` · `nb6` d10 email `nobooking_close_d10` | a meeting is set; a deal exists; the lead leaves *New* / *Call attempt* (moving between those two does not stop it) |
| B `noshow` | rep marks *Meeting Missed*; anchor = max(marked, meeting start + 30 min) | `ns1` now WA `sa_noshow_30m` (tag SA-NoShow) · `ns2` +24 h email `noshow_reschedule` · `ns3` +3 d WA `sa_noshow_rebook` · `ns4` +7 d email `noshow_video_w1` | a new future meeting; the lead leaves *Missed*; converted / attended / junk / nurture |
| C `attended_quiet` | SA-Attended applied; anchor = meeting end (lead) or now (deal) | `aq1` d3 WA `sa_attended_quiet_d3` (tag SA-Attended-Quiet) · `aq2` d5 email `attended_quiet_question_d5` · `aq3` d8 WA `sa_attended_quiet_d8` · `aq4` d12 email `attended_quiet_options_d12` | the deal reaches *Sent/Follow up*, negotiation, Won or Lost; without a deal, the lead goes junk / nurture / postponed |
| D `quote` | SA-Quote applied (deal → *Sent/Follow up*); ref = the entry count | `qq0` +1 h WA `sa_quote_1h` · `qq1` +2 d WA `sa_quote_followup` (tag SA-Quote-Quiet) · `qq2` +5 d email `proposal_followup` · `qq3` +10 d WA `sa_quote_final` · `qq4` +15 d email `quote_quiet_close_d15` | the deal leaves *Sent/Follow up* (Won, Lost or another stage) or is deleted |

Every sequence also stops on:

- a WhatsApp reply (`crm.whatsapp_contacts.last_inbound_seen_at` after the sequence started),
  or the `customer_replied` signal;
- the rep ticking **"customer replied"** (`CRM_REPLIED_FIELD`, `UF_CRM_SA_REPLIED`) on the lead
  or deal: this is how an email reply stops a sequence;
- an unsubscribe (`SA-Unsubscribed`), or a deleted lead.

The `crm_sequence_gate` activity checks all of this against Bitrix and our DB just before each
row. A Bitrix outage makes the sequence wait, never skip.

**At most one WhatsApp a day.** Track-2 WhatsApp rows are *throttled*. When the customer already
got a WhatsApp on the same KSA day (`last_outbound_at`), the row moves to the next day's sending
window, at most 4 times. Track-1 transactional messages (confirmation, reminders, attended
thanks, won) and `qq0` are exempt.

**End of a sequence.** A sequence that runs to the end with no reply tags `SA-Nurture`, adds a
Bitrix comment, and starts the nurture series 7 days after the closing email
(`NURTURE_AFTER_SEQUENCE`). Nurture also stops on a reply or an unsubscribe.

**Timing.** Day offsets are calendar days moved into the KSA sending window
(`BusinessCalendar.next_open`). Outside production, `CRM_TIME_SCALE` shrinks them.

**Safe rollout.** The lead, deal and nurture journeys check `workflow.patched("crm-sequences-v2")`
and `workflow.patched("crm-nurture-v2")`. Journeys that were already running replay the old path
exactly, and only new journeys start sequences. A deal journey carries the `v2` flag through
continue-as-new. `tests/unit/sales/test_replay.py` replays histories recorded from the v1 code
(`tests/unit/sales/histories/`) against the current code.

**Other behaviour**

- A new meeting date ends a no-show series, even if the status still says *Missed*. The new
  meeting is confirmed and reminded like the first one.
- *Meeting Postponed* only stops the reminders.
- Nurture stops when a future meeting is booked, or when the lead is converted, attended or junk.
- No Meet link means no placeholder text: the email drops the join button, and the rep gets a
  Bitrix comment asking for the link.

**Marketing email and unsubscribe.** The track-2 emails, nurture and the webinar are marketing
(`MARKETING_EMAIL_KEYS`). They carry a footer unsubscribe link and the
`List-Unsubscribe` / `List-Unsubscribe-Post: List-Unsubscribe=One-Click` headers (RFC 8058).

- The link goes to `GET /api/v1/crm/unsubscribe?t=<token>`, which shows a confirmation page.
  The `POST` (the button, or a one-click mail client) tags the email `SA-Unsubscribed` and
  mirrors the tag to ActiveCampaign.
- The token is `base64url(email).HMAC-SHA256` signed with `CRM_UNSUBSCRIBE_SECRET` (32+
  characters).
- In production, a marketing email with no unsubscribe link (secret unset) is skipped as
  `unsubscribe_link_unavailable`.
- Unsubscribed contacts are left out of webinar audiences.
- Track-1 emails are transactional and have no unsubscribe link.

**Tags** are written in three places:

- `crm.lead_tags`: always. This table is also the "once per customer" guard.
- The SendPulse WhatsApp contact.
- The Bitrix field `CRM_TAGS_FIELD` (`UF_CRM_SA_TAGS`).

`SA-Nurture` also adds the email to `CRM_SENDPULSE_NURTURE_BOOK_ID`. To see a lead's tags, call
`GET /admin/crm/leads/{id}/tags`.

**Email** is sent through the SendPulse SMTP API (`CRM_EMAIL_PROVIDER=sendpulse`), from
`CRM_EMAIL_FROM` with Reply-To set to the rep.

- If SendPulse refuses the request without sending (401/403), or no sender is configured, the email goes through Resend instead. The step log records the reason.
- If a send times out, it is not retried, because the email may already have gone out.
- **Required in SendPulse:** activate the SMTP service. On 2026-12-01 the account showed `smtp: null`, and the API answered `403 Unauthorized action (800)`. The sender `ebrahim@emasteryacademy.com` is already active and allowed for SMTP. Check with `GET /admin/crm/email/status`.

**Email design** follows `Mastery_Bitrix_Emails.pdf`, each email with a light and a dark variant.
The copy follows `automation_scripts.docx.md` in a Saudi register: «هلا {الاسم}،», signed by
«فريق ماستري أكاديمي للأعمال» (`BRAND` in `emails.py`, also the from-name and calendar title).

- Videos come from `CRM_VIDEO_LINKS` (a JSON map, slots `attended`, `nobooking`, `noshow`,
  `attended_quiet`, `nurture`). They render as a YouTube thumbnail that links to the video; a
  missing slot drops the block.
- Every link except Meet, Calendar, YouTube and Zoom gets
  `utm_source=crm&utm_medium=email&utm_campaign=<key>`.

- The layout is `notifications/templates/b2b_sales_academy_email.html.j2`. It is built from blocks set in `infrastructure/emails.py`: progress steps, meeting card, numbered list, icon list, timeline, quote, dashboard image, meta row, dark step cards, webinar hero and buttons.
- The dark variant switches through `prefers-color-scheme` (Apple Mail, iOS, Outlook.com). Gmail always shows the light one.
- Images are PNGs cropped from the design: logo, expert photo, glass icons and dashboards. They live in `b2b_sales_academy/demo1/public/email/` and are served from `CRM_EMAIL_ASSETS_BASE_URL` (default `https://business.sales.emasteryacademy.com/email`). If that setting is empty, the emails render without images.
- The welcome-partner email shows the customer's logo when `CRM_PARTNER_LOGO_FIELD` (a deal field with an https URL) is filled.
- Meeting dates are written in Arabic, for example "الخميس 10 ديسمبر 2026 · 11:00 ص".
- The webinar campaign takes `speaker_name`, `speaker_title` and `platform`.

**WhatsApp:** the 16 `sa_*` drafts carry the script's wording. Confirmations and reminders are
UTILITY templates; the track-2 chasers are MARKETING.

- Meta rejects a template that starts or ends with a variable, so some messages open with "مرحباً" or end with a closing line.
- Until a draft is approved, the message uses the approved template it replaces: `welcomee`, `appointmentconfirm`, `appointmentmissed` or `followup`. With no such template, the message is skipped as `template_*`.
- Submit the drafts with `POST /admin/crm/whatsapp/templates/submit`.
- `sa_booked_card` has an image header. Create it by hand in SendPulse and set `CRM_WHATSAPP_BOOKED_IMAGE_URL`.

**Bitrix setup for the matrix:** `POST /admin/crm/setup/ensure?dry_run=true` checks for the lead status *Meeting Done*, the field `UF_CRM_SA_TAGS` and the checkbox `UF_CRM_SA_REPLIED` on leads and deals. Run it with `?dry_run=false` to create them, which needs an admin webhook.

### Bitrix simulator (`CRM_BITRIX_MODE=simulate`)

While the portal's REST API answers `FEATURE_NOT_AVAILABLE_ON_CURRENT_PLAN`,
`infrastructure/bitrix_simulator.py` stands in for Bitrix:

- It has the same methods as `BitrixCrmAdapter`.
- It returns records in the REST shape: string ids, `STATUS_SEMANTIC_ID`, `EMAIL`/`PHONE` multi-fields, `UF_*` fields and portal-time `DATE_MODIFY`.
- It stores records in `crm.sim_records` (ids from 9 000 000) and logs every call in `crm.sim_calls`.
- It is refused in production.

Play the sales rep with `/api/v1/admin/crm/sim/*`:

| Endpoint | Does |
|---|---|
| `GET catalog`, `GET records/{lead|deal|contact|task|comment|activity}`, `GET calls` | Inspect the simulated portal |
| `POST leads/{id}/meeting` `{at, meet_link}` | Book or move the meeting (meeting field + *Meeting Scheduled*) |
| `POST leads/{id}/attended` (`?convert=true`) | *Meeting Done*, or convert to a deal (*Good Lead*) |
| `POST leads/{id}/no-show` | *Meeting Missed* |
| `POST leads/{id}/status`, `POST leads/{id}/fields`, `POST leads/{id}/convert` | Anything else |
| `POST deals/{id}/stage` `{stage_id}`, `POST deals/{id}/fields` | Move a deal (`UC_1S3V5Q` = quote, `WON`, `LOSE`, `UC_MTGHELD`) |
| `POST reset` `{"confirm": true}` | Wipe the simulated portal |

Every change is followed by the outbound-webhook event Bitrix would send. The event goes through
the real parser, the `crm.inbound_events` dedupe and the router.

**Switching to the real portal:** set `CRM_BITRIX_MODE=live`. Simulated leads then read as
deleted, and their journeys end.

Before the first run in simulate mode, call `POST /admin/crm/stages/sync`. It maps *Meeting Done*
to `attended`.

**Live demo:** set `CRM_TIME_SCALE=1440` (one day = one minute; non-production only). The whole
matrix then runs in about 30 minutes.

---

## 0b. Landing-page form webhooks (Framer)

Use this for campaign pages whose form used to post to Bitrix through Zapier, for example
**صفحة التسويق المتكامل** (`integrated-marketing`). The form now posts straight to the backend:

```
Framer form ──POST (signed)──► /api/v1/crm/forms/{form_key}
   ├─ crm.form_submissions   (once per Framer-Webhook-Submission-Id; Framer retries until 2xx)
   ├─ email "طلب جديد من …"  → notify list (ebrahim@), fallback list (b.saleh@) if that fails
   └─ optional forward of the raw fields → forward_url (e.g. the old Zapier hook)
```

- **Signature:** `Framer-Signature` = `sha256=` + HMAC-SHA256(secret, raw body + submission id).
  - A missing or invalid signature gets `401`. An unknown form gets `404`. A form whose secret is not set gets `503`.
- **Stored data:** every field exactly as sent. Name, email, phone and company are also extracted from the field names, Arabic or English.
- **Notification email:** lists every field. Reply-To is the customer's email.
  - A notification that fails is retried every minute by the CRM worker (`run_form_notifier`), up to 6 attempts. This runs even with `CRM_ENABLED=false`.
- **Config:**
  - Forms are defined in `domain/forms.py` `DEFAULT_FORMS`. `CRM_FORMS` (JSON) can add forms or override `title` / `notify` / `fallback` / `forward_url`.
  - Each form's Framer secret goes in `CRM_FORM_SECRETS` (JSON, sensitive): `{"integrated-marketing": "<≥32 chars>"}`.
- **Admin:**
  - `GET /api/v1/admin/crm/forms` lists the forms, their recipients and whether the secret is set.
  - `GET …/forms/submissions?form_key=` lists the submissions.
  - `POST …/forms/submissions/{id}/notify` sends the email again.
- **Framer setup:** select the form → *Send To* → *Add…* → *Webhook*.
  - URL: `https://api.v3.emasteryacademy.com/api/v1/crm/forms/integrated-marketing`
  - Secret: the same value as in `CRM_FORM_SECRETS`.
- **Migration:** `migrations/20270109_crm_form_submissions.sql`.

---

## 0c. Bitrix fallback layers (webhook → Bitrix24 app proxy)

Since 2026-12-01 the portal's plan blocks inbound webhooks: every call answers
`FEATURE_NOT_AVAILABLE_ON_CURRENT_PLAN`. The support team installed a Bitrix24 app on Hostinger
that still works. It has two parts:

- **REST proxy** `https://…/b24app/rest/<token>/`: the same REST dialect as a webhook, acting as user 10 ("Bitrix24 Partner", admin).
  - **Scope: `crm` only.** `tasks.*` and `user.*` answer `insufficient_scope`.
  - The token in the URL is the credential. Keep it in secrets only.
- **`lead.php`**: creates a lead from the support team's page (`b2b_sales_academy/emastry.html`).
  - It answers `{"ok": true}`, 422 with a list of invalid fields, or 405 for anything but POST. It allows CORS from any origin.
  - Mapping: TITLE ← company, NAME ← full_name, POST ← job_title, COMMENTS ← notes, `UF_CRM_1763654826992` ← employees, assigned to user 16.
  - It sets **no source**.

| Layer | Order | Fails over when |
|---|---|---|
| Backend → Bitrix (`FailoverBitrixClient`) | `BITRIX24_WEBHOOK_URL` → `BITRIX24_FALLBACK_WEBHOOK_URL` (the proxy) | The endpoint refused (plan, auth, scope, 401/403/404), or a 5xx/timeout on a call that is safe to repeat. A write that may have run (`retry=False`, e.g. sending an email) is never repeated on another endpoint. A refusing endpoint is skipped for `BITRIX24_FAILOVER_COOLDOWN_SECONDS` (300). |
| Missing scopes on the proxy | — | `tasks.task.add` → a **timeline comment** "📌 مهمة لـ …" on the lead/deal. `user.get` → `CRM_USERS` directory (rep name/email). |
| Form submissions → Bitrix (§0b) | Store → notify → `crm.lead.add` through the chain above | One lead per submission (`ORIGINATOR_ID=mastery-backend-forms`, `ORIGIN_ID=form:<id>`). A failure is retried by the worker every minute (12 attempts, 7 days). |
| Support page `emastry.html` | Backend `POST /api/v1/crm/forms/team-training-48h/submit` → Hostinger `lead.php` | The backend is unreachable, times out (10 s), or answers 404/403/429/5xx. A 422 stops (the data is invalid). The `?id=` key makes the backend dedupe repeats. |
| Sales Academy landing (demo1 `functions/_lib/leads.ts`) | Backend → `BITRIX24_WEBHOOK_URL` → `BITRIX24_FALLBACK_WEBHOOK_URL` | Only when the endpoint refused, never after a timeout (the lead may exist). |
| Bitrix → backend events | Outbound webhook → **reconciler polling** (`crm.lead.list` / `crm.deal.list` by `DATE_MODIFY`, every 5 min) | Polling works through the proxy, so journeys keep moving without the outbound webhook. |

**Browser endpoint** `POST /api/v1/crm/forms/{form_key}/submit` is for forms with `public: true` in
`CRM_FORMS`/`DEFAULT_FORMS`:

- It accepts only the form's `allowed_origins` (for `team-training-48h`: `https://business.emasteryacademy.com`), and answers with CORS for that origin.
- **Honeypot:** a filled `website` field is answered `{"ok": true}` and nothing is stored.
- Email or phone is required. Rate limit: 5/min and 30/h per IP (fails open if Redis is down).
- It answers `{"ok": true}` like `lead.php`.

**Live check 2026-12-02**

- The webhook was refused, and reads went through the proxy (lead, statuses, `modified_since`).
- A TEST submission on the browser endpoint was stored, notified, and created **lead 3412** through the proxy. Lead 3412 has source "ابدأ تدريب فريقك خلال 48 ساعة (form: team-training-48h)", is assigned to 16, and has POST and employee count set.
- The page's fallback order was verified in Chromium with mocked endpoints.

**Status:** `GET /api/v1/admin/crm/provider/status` (alias `/bitrix/status`) shows the active provider, a probe, and which endpoint answers, each endpoint's last error, and its cooldown.

---

## 0d. ActiveCampaign marketing mirror (2026-12-02)

ActiveCampaign (AC) gets a copy of every B2B Sales Academy contact and its tags, so marketing
automations (welcome, nurture, onboarding sequences) can start from AC. Our `crm.leads` /
`crm.lead_tags` rows stay the source of truth; AC is never read back.

| When | Where | AC tags |
|---|---|---|
| Journey lead created (`SA-Registered`) | `workflows/activities.py` `_apply_tag` → `_tag_activecampaign` | `ACTIVECAMPAIGN_B2B_BASE_TAGS` (default `B2B`, `B2B-Sales-Academy`), `form:<source>` (`booking` / `direct` / `booking_fallback` / `bitrix`; was `src:<source>` before 0f), `SA-Registered`, + list `ACTIVECAMPAIGN_B2B_LIST_ID` |
| Each later milestone | same | the SA-* tag (`SA-Booked`, `SA-Attended`, `SA-NoShow`, `SA-Nurture`, `SA-Quote`, `SA-Won`) |
| Form submission (`/crm/forms/{key}`) | `application/forms.py` `FormNotifier.sync_activecampaign` | base tags + `form:<form_key>`, + list |

- Client: `infrastructure/activecampaign_client.py` (API v3, `Api-Token` header). Allowlist:
  `contact/sync` (create/update by email), `tags` (find/create), `contactTags`, `contactLists`,
  `GET fields`, plus `trackcmp.net/event`; the admin setup alone may create fields/fieldRels,
  register events and switch Event Tracking on. Never deletes.
  Retries 429/5xx; everything is idempotent (a duplicate contact tag is a success).
- Best effort: an AC failure logs `crm_tag_activecampaign_failed` / `crm_form_activecampaign_failed`
  and the step still succeeds (the tag step reports `…,activecampaign` only when AC took it).
- Same guard as other customer messages: outside production only `CRM_TEST_RECIPIENTS` are synced
  from journeys. No workflow code changed, so running journeys replay safely.
- Config: `ACTIVECAMPAIGN_B2B_ENABLED`, `ACTIVECAMPAIGN_B2B_URL`, `ACTIVECAMPAIGN_B2B_KEY` (secret),
  `ACTIVECAMPAIGN_B2B_LIST_ID`, `ACTIVECAMPAIGN_B2B_BASE_TAGS`; for 0e also
  `ACTIVECAMPAIGN_B2B_ACCOUNT_ID`, `ACTIVECAMPAIGN_B2B_EVENT_KEY` (secret),
  `ACTIVECAMPAIGN_B2B_WEBHOOK_TOKEN` (secret), `CRM_MARKETING_EMAILS`.
- In AC: build automations on "Tag is added" (e.g. `SA-Registered` → welcome, `SA-Nurture` →
  nurture, `SA-Won` → onboarding). The landing page (demo1) also runs AC Site Tracking and calls
  `vgo('setEmail')` after a booking, so page visits attach to the same contact.

## 0e. ActiveCampaign marketing automations (2026-12-06)

Who sends what (decided 2026-12-06): the journeys keep every **sales** message tied to a meeting
or a deal (welcome + booking link, confirmations, reminders, proposal chasers, won welcome,
WhatsApp, rep tasks). ActiveCampaign owns **marketing** (solution overview, case studies, long
nurture, lost-deal reactivation, engagement, win-back). Build guide for the AC side:
`b2b_sales_academy/activecampaign-automations.md`. Code: `domain/marketing.py`.

Lifecycle events. Each one reaches AC as the tag `evt:<event>` **and** the custom event
`<event>` (JSON payload), together with the B2B contact fields:

| Event | Fires with | Payload / fields |
|---|---|---|
| `lead_created` | `SA-Registered`; also every `/crm/forms/{key}` submission (`source=form:<key>`) | company, source, lead_id |
| `demo_requested` | `SA-Booked` | + owner |
| `demo_attended` / `demo_noshow` | `SA-Attended` / `SA-NoShow` | |
| `nurture_started` | `SA-Nurture` | |
| `proposal_sent` | `SA-Quote` | deal_id, value, currency |
| `deal_won` | `SA-Won` | deal_id, value |
| `deal_lost` | deal journey enters LOST (step `marketing_event`, patch `crm-ac-deal-lost-v1`) | value, reason (`CRM_LOSS_REASON_FIELD`) |

- Contact fields (perstag): `B2B_COMPANY`, `B2B_COMPANY_SIZE`, `B2B_SALES_TEAM`, `B2B_COUNTRY`,
  `B2B_SOURCE`, `B2B_UTM_CAMPAIGN`, `B2B_STAGE` (last event), `B2B_OWNER` (rep name),
  `B2B_DEAL_VALUE`, `B2B_LOSS_REASON`. Empty values are never sent, so later events don't blank them.
- Events need `ACTIVECAMPAIGN_B2B_ACCOUNT_ID` (479077997) + `ACTIVECAMPAIGN_B2B_EVENT_KEY`
  (AC → Settings → Tracking → Event Tracking; the API does not return it). Without them only the
  `evt:*` tags go. A refused event only logs `activecampaign_event_failed`.
- Setup (idempotent): `POST /api/v1/admin/crm/activecampaign/setup` creates the fields, turns
  Event Tracking on and registers the events. `GET /admin/crm/activecampaign/status` shows what is
  missing. Ran against the live account 2026-12-06.
- `CRM_MARKETING_EMAILS=journeys|activecampaign` (default `journeys`). With `activecampaign`
  the journeys skip `nurture_1..3` (and the legacy `hesitant_articles`, `lost_recontact`);
  steps log `skipped: activecampaign_owns_marketing`. Switch only when the AC nurture automation is live.
- AC → backend: an automation's "Webhook" action posts to
  `POST /api/v1/crm/webhooks/activecampaign/{signal}?token=<ACTIVECAMPAIGN_B2B_WEBHOOK_TOKEN>`
  with `signal` = `high_intent` (SALES-01), `proposal_inactive` (B2B-03) or `reengaged`
  (B2B-05 / ENG-02). The backend finds our lead by `contact[email]` and gives its rep a Bitrix
  task (comment when the endpoint has no task scope) on the deal, else the lead. At most one per
  signal, lead and day (`crm.inbound_events`, source `activecampaign`; the Bitrix retry loop
  only replays CRM events, `source <> activecampaign`). Non-Sales-Academy contacts are ignored.


## 0f. Segmentation (2026-12-06)

Spec: `docs/segmntations.md` (monorepo root). Code: `domain/segmentation.py` (pure), used by
intake, the lead journey, the ActiveCampaign sync and the admin lead views.

**Input.** The landing posts the booking answers (`sector`, `plan`, `jobTitle`, `challenge`,
`decisionPartner`, `startTimeline`, `inviteEmail`), landing `behavior` codes, first-touch
`attribution` (UTM + gclid/gbraid/wbraid/fbclid/msclkid/ttclid/li_fat_id/sccid + referrer) and
`lastTouch`. They are stored in `crm.leads.payload_json` (no new columns); `lead_segment(row)`
reads them back. Leads born in Bitrix have no payload: channel `unknown`, no `src:` tag.

**Dimensions -> tags** (AC), all added at intake with `SA-Registered`:

| Dimension | Tags |
|---|---|
| A heat | `time:month` / `time:3months` / `time:exploring` |
| B plan | `plan:start` / `plan:growth` / `plan:lead` |
| C role | `role:gm` / `role:sales_mgr` / `role:hr` / `role:dm` |
| D sector | `sector:real_estate` … `sector:other` |
| E pain | `pain:price_discount`, `pain:followup`, `pain:no_method`, `pain:onboarding`, `pain:cs_knowledge`, `pain:cs_standards`, `pain:complaints`, `pain:turnover`, `pain:leadership` (keyword match on the challenge text) |
| F channel | `src:meta_ads`, `src:google_ads`, `src:tiktok_ads`, `src:snap_ads`, `src:linkedin_ads`, `src:x_ads`, `src:bing_ads`, `src:paid_other`, `src:social`, `src:organic`, `src:email`, `src:whatsapp`, `src:sms`, `src:website`, `src:referral`, `src:campaign`, `src:direct` |
| G behaviour | `beh:<code>` (pricing_click_start/growth/lead, video_watched, faq_qiwa, faq_risk, visited_ai …) |
| H geo | `geo:sa` / `geo:gcc` / `geo:other` |
| flags | `email:personal` (S13), `committee:missing_dm` (S11), `committee:invited_dm` |
| stage | `stage:lead` (+ `stage:mql` when hot + decision maker); later `stage:sql` (booked), `stage:opportunity` (proposal), `stage:customer` (won); `stage:known` for visitors |

Fields (perstag): `B2B_HEAT`, `B2B_TIMELINE`, `B2B_PLAN`, `B2B_ROLE`, `B2B_DECISION_PARTNER`,
`B2B_SECTOR`, `B2B_PAIN`, `B2B_CHALLENGE`, `B2B_CHANNEL`, `B2B_LAST_CHANNEL`, `B2B_UTM_SOURCE`,
`B2B_UTM_MEDIUM`, `B2B_EMAIL_TYPE`, `B2B_SEGMENT` (e.g. `S01,S05`), `B2B_MEETING_AT`,
`B2B_INVITED_BY` (created on the live account 2026-12-06; `POST /admin/crm/activecampaign/setup`
is idempotent).

**Bitrix side.**
- New lead: `POST` = job title, COMMENTS + a timeline comment with the segment brief (segments,
  heat, plan, role, partner, sector, challenge + pain, channel/campaign, warnings S11–S13).
  Optional `CRM_LEAD_SEGMENT_FIELDS` maps segment keys to custom `UF_CRM_*` lead fields.
- `plan:lead` leads rotate over `CRM_SENIOR_USER_IDS` when set (S05).
- First-contact task deadline: S01 1 business hour, S02 2, warm 16 (2 days), exploring 24;
  hot leads get a 🔥 title and, if still "New Lead" without a meeting after 4 business hours,
  a manager task (`hot_escalation`). The timing comes from `crm_load_lead`'s result, so
  journeys started before this change replay unchanged. The rep alert email lists the brief.
- Duplicate check also tags the AC contact `flag:duplicate` (A11).

**Invitee (A05 / S10).** `inviteEmail` gets its own AC contact (no Bitrix lead): tags `invite:dm`
+ `evt:dm_invited` at intake, `evt:dm_meeting_booked` + `B2B_MEETING_AT` when the meeting is
booked; `B2B_INVITED_BY` = the inviter. Non-prod: only `CRM_TEST_RECIPIENTS`.

**Known visitors.** `POST /api/v1/crm/visitors` (X-Intake-Key; the landing's `/api/visitors`
forwards the hero email): AC contact with `stage:known`, `form:hero`, `src:*`, `beh:*`,
`evt:visitor_known`, subscribed to the list. An email that already belongs to one of our leads
only gets the new `beh:*` tags.

**Signals.** New `pricing_return` (A06 / S14: "the customer is on the pricing page now", 2 h).

**UTM on our links.** Journey emails tag our own landing links (`emasteryacademy.com`,
`*.pages.dev`) with `utm_source=crm_journey&utm_medium=email&utm_campaign=<template>`; other
hosts and links that already have `utm_source` are untouched. WhatsApp template links are not
changed (approved URL buttons).

`CRM_SEGMENTATION_ENABLED=false` turns all of it off (old intake tags, 2-hour SLA).

## 0g. Backend marketing automations (2026-12-08)

Decision 2026-12-08: the marketing automations planned for ActiveCampaign's builder
(`b2b_sales_academy/activecampaign-automations.md` §5: A01–A11, known visitor, SALES-01 intent
scoring) run **in this backend** as durable Temporal workflows. ActiveCampaign keeps the contact,
tag and field mirror (unchanged) and manual broadcast campaigns; no AC automation is needed.
Emails go out through the journey stack (SendPulse → Resend fallback, unsubscribe link).

| Key | Starts on | Rows | Ends when |
|---|---|---|---|
| `hot` (A02) | `lead_created` + `time:month` | email d1 | `stage:sql/opportunity/customer`, `flag:duplicate` |
| `warm` (A03) | `lead_created` + `time:3months` | 6 emails d12…d47 (w1 by `pain:`, w2 `sector:`, w4 `role:`), then `exploring` | same, or intent ≥ 60 |
| `exploring` (A04) | `lead_created` + `time:exploring` / after `warm` | 4 emails d12, d26, d40, d54 | same, or intent ≥ 60 |
| `dm_invite` (A05) | `dm_invited` (invitee's email) | invitation now, reminder d3 | `evt:dm_meeting_booked` |
| `dm_booked` (A05) | `dm_meeting_booked` | session time | — |
| `committee` (A05) | `lead_created` + `committee:missing_dm` | email d2 | lead done |
| `pricing_return` (A06) | a lead (not `stage:sql`) back on `/pricing` | +2 h: rep task `pricing_return` + email | lead done; once per KSA month |
| `onboarding` (A08) | `deal_won` | task `onboarding_handover`, emails d2, d7, d21 | `flag:duplicate` |
| `expansion` (A09) | `deal_won` | d60 email by `plan:` (referral for `plan:lead`) | `flag:duplicate` |
| `known_visitor` | `visitor_known` | emails d2, d4 | becomes a lead |

How it works:

- **Triggers.** `_marketing_hook` in `workflows/activities.py` runs with every SA-* tag step
  (the same moment AC gets `evt:*`), mirrors the tags AC gets onto `crm.marketing_contacts`, and
  `MarketingAutomations.record` (`application/marketing_automations.py`) starts what
  `automations_for()` routes the event to (A01). The known-visitor endpoint does the same for
  `visitor_known`. A start that fails is stored as `pending_start` in `crm.marketing_runs` and
  retried by the reconciler.
- **Workflow.** `MarketingAutomationWorkflow` (`crm-mkt-{key}-{email key}[-{ref}]`, once per
  contact): timers in the KSA sending window, `crm_marketing_gate` before every row (switch off,
  unsubscribed, stop tags, intent goal, Bitrix junk/lost → stop; one marketing email per contact
  per KSA day → wait), rows through `crm_step` (idempotent).
- **Copy.** Written by marketing in `crm.marketing_templates` (`PUT /admin/crm/marketing/templates/{key}`,
  `ready=true` to publish). A row with no ready copy is **skipped** (`copy_missing:<key>`), never
  sent half-written. Variant keys (`mkt_warm_1_followup`) win over the base key. Placeholders:
  `{name} {company} {invited_by} {meeting_at}`. `GET /admin/crm/marketing/automations` shows
  which rows have copy.
- **Intent (SALES-01).** `crm.marketing_signals`, 30-day sum (`domain/intent.py`): +10 `/pricing`,
  +5 `/paths` `/how` `/ai` (once per day), +15 email click (`GET /crm/r?t=` signed redirect), +15
  `beh:pricing_click_*`, +10 video / `faq_qiwa`, +20 `demo_requested`, +20 `mql` (behaviour flags
  once per contact). ≥ 50 → `high_intent` rep task (once per 30 days); ≥ 60 ends warm/exploring.
  Page visits come from the landing (`source=page` on `/crm/visitors`, demo1 `reportTopicVisit`).
- **Switches.** `CRM_MARKETING_AUTOMATIONS_ENABLED` (default off) + `CRM_MARKETING_AUTOMATIONS`
  allowlist (`all` or keys). Turn on `warm`/`exploring` together with `CRM_MARKETING_EMAILS=automations`
  so the journeys' own `nurture_1..3` stop (no double nurture).
- **Admin.** `GET /admin/crm/marketing/runs`, `POST /admin/crm/marketing/runs/{id}/cancel`,
  `GET /admin/crm/marketing/contact?email=` (tags, intent, runs).
- Migration `20270119_crm_marketing_automations.sql`. Tests `tests/unit/sales/test_marketing_automations.py`.
- Not yet: ENG-01/02 (engagement, reactivation), A10 Meta audiences, an admin UI.


## 1. The big picture

```mermaid
flowchart LR
    F[Landing form<br/>demo1 /api/leads] -->|X-Intake-Key| I[POST /api/v1/crm/leads]
    F -. backend down .-> FB[Bitrix lead<br/>tagged fallback]
    I --> DB[(crm.leads)]
    DB --> LJ[LeadJourneyWorkflow<br/>crm-lead-uuid]
    LJ -->|REST| BX[(Bitrix24)]
    LJ -->|Resend| EM[Email]
    LJ -->|SendPulse API| WA[WhatsApp templates]
    WA -. replies polled .-> LJ
    BX -->|outbound webhook| WH[POST /api/v1/crm/webhooks/crm]
    FB -.-> BX
    WH -->|signal| LJ
    WH -->|signal| DJ[DealJourneyWorkflow<br/>crm-deal-id]
    LJ -->|converted| DJ
    DJ -->|REST| BX
    RC[Reconciler every 5 min] -->|missed events| LJ
    RC --> DJ
```

| Piece | What it is |
|---|---|
| **Journeys** | Two durable [Temporal](https://temporal.io) workflows: one per lead, one per deal. They survive restarts, wait days for timers and wake on Bitrix changes. |
| **Activities** | Every side effect (Bitrix call, email, task, WhatsApp) runs as a retried activity and is recorded once in `crm.workflow_steps`, so a retry never sends twice. |
| **Webhook** | Bitrix tells us when a lead or deal changes; the event only *wakes* the journey, which then re-reads Bitrix. |
| **Reconciler** | A loop in the worker that repairs anything missed (a lost webhook, a lead whose journey failed to start). |
| **Database** | Its own `crm` schema (`migrations/20270106_crm_foundation.sql`). It never references `b2c`/`legacy`, so it can move to a separate database (`CRM_DATABASE_URL`). |

**Golden rule:** the journeys never trust what they last saw. Before any timed message they
re-read the lead or deal in Bitrix, so a stage changed by a person, by a portal robot or
through a lost webhook is always respected.

---

## 2. Lead intake

```mermaid
flowchart TD
    A[Visitor submits the booking form] --> B{demo1 server<br/>functions/_lib/leads.ts}
    B -->|validate like the form;<br/>honeypot filled| X[202 skipped, nothing stored]
    B -->|valid| C[POST /api/v1/crm/leads<br/>X-Intake-Key + Idempotency-Key]
    C -->|2xx| D[crm.leads row<br/>status pending_start]
    D --> E{CRM_ENABLED<br/>and Temporal up?}
    E -->|yes| F[start crm-lead-uuid<br/>status running]
    E -->|no| G[stays pending_start;<br/>reconciler starts it]
    C -->|error / timeout| H[Bitrix crm.lead.add directly<br/>SOURCE_DESCRIPTION ... fallback]
    H --> I[adopted later from the webhook]
```

- **Who calls it:** only the landing page's server (Cloudflare Pages Function, or the Vite dev
  middleware). Browsers never see `CRM_INTAKE_KEY` or the Bitrix webhook.
- **Validation:** the same rules as the form (`demo1/src/lib/booking.ts`): company, two-word
  name, phone with country code, work email, employee band, sales-team size, country.
- **Attribution:** first-touch `utm_*`, `gclid`, `fbclid`, referrer and landing path are
  captured in the browser (`demo1/src/lib/attribution.ts`) and stored on the lead and in Bitrix.
- **Idempotency:** one `Idempotency-Key` per form submission; a resubmit returns the same lead.
- **Fallback:** if the backend is down, the lead still reaches Bitrix tagged
  `B2B Sales Academy — … (fallback)`. When Bitrix reports it, the backend adopts it and starts
  its journey — unless one of our leads with the same email/phone arrived in the last 24 hours
  (then it gets a "duplicate" comment and no automation).

---

## 3. Lead journey

`LeadJourneyWorkflow` — id `crm-lead-{lead uuid}` — `workflows/lead_workflow.py`.

```mermaid
stateDiagram-v2
    [*] --> Ensure: start (intake, adoption or reconciler)
    Ensure: Ensure Bitrix lead\n(find by ORIGIN_ID or create + assign)
    Ensure --> Onboarding: not converted/junk
    Ensure --> Done: already converted/junk
    Onboarding --> Waiting
    Waiting: Waiting\n(next timer or Bitrix change)
    Waiting --> FollowUp: timer due
    FollowUp --> Waiting
    Waiting --> Meeting: appointment set or moved
    Meeting --> Waiting
    Waiting --> Converted: status = converted
    Waiting --> Junk: status = junk
    Waiting --> Stale: 90 days idle
    Converted --> DealJourney: link deal + start deal journey
    DealJourney --> Done
    Junk --> Done
    Stale --> Done
    Done --> [*]
```

### 3.1 Onboarding (once, right after the lead exists)

| Step | What happens | Notes |
|---|---|---|
| `duplicate_check` | Searches Bitrix leads/contacts with the same email or phone | Adds a timeline comment with links if any are found; never blocks |
| `welcome_email` | Welcome email to the customer | Template `lead_welcome` |
| `welcome_whatsapp` | WhatsApp template `welcomee` through the SendPulse API (§7) | Skipped if the template isn't approved or the phone is missing |
| `rep_alert_email` | "New lead" email to the assigned rep | Template `internal_new_lead` |
| `first_contact_task` | Task for the rep: call within **2 business hours** | Linked to the lead (`L_{id}`) |

The lead **stays in *New Lead***. The rep moves it to *Call attempts* after a real call attempt —
that status carries the "we tried to reach you" message, so the workflow never moves it there itself.

### 3.2 Branches while the journey waits

Each wait ends either when a timer is due or when Bitrix reports a change. Either way the
journey re-reads the lead, then takes **one** of these branches:

| Branch | Trigger | Action | Only when |
|---|---|---|---|
| Rep reminder | +1 business day | Task to the rep: "not contacted yet" | status still *New Lead*, no meeting booked |
| Customer follow-up | +2 business days | Email `lead_followup` + WhatsApp `lead_followup` (+ booking link) | same |
| Manager escalation | +4 business days | Task + email `internal_escalation` to `CRM_MANAGER_USER_ID` | *New Lead* or *Call attempts*, no meeting booked |
| **Call attempts** | Rep moves the lead to *Call attempts* | Email + WhatsApp `lead_call_attempt` ("we tried to reach you" + booking link); the reminder and customer follow-up above stop | — |
| Contacted | Rep moves the lead to *Call me Again* / *Meeting Scheduling* | Nothing is sent; all chasers stop | — |
| Meeting booked | The lead's appointment field gets a future date | Confirmation email + WhatsApp + timeline comment; warm-up and reminders armed | appointment in the future |
| Meeting moved | The appointment date changes | New confirmation; warm-up and reminders re-armed for the new time; old ones never fire | — |
| Warm-up content | 48 h before the appointment | Email + WhatsApp `meeting_warmup` (what to prepare + case study) | only if still ahead when booked |
| Meeting reminders | 24 h and 1 h before the appointment | Email `meeting_reminder` + WhatsApp | only reminders still ahead when the meeting was booked |
| **Meeting Postponed / Missed** | Rep marks the meeting postponed or missed | Warm-up/reminders stop; email + WhatsApp `meeting_reschedule` (+ booking link) | — |
| Converted | Status = *converted* (Good Lead) | Finds the deal, links it, starts/wakes the deal journey | — |
| **Retarget / Not a Lead** | Status = *Retarget* or *Not a Lead* | Bitrix process `lead.nurture` subscribes the lead to the SendPulse monthly newsletter; journey ends | — |
| Junk | *Junk Lead*, *Wrong Number*, *B2C*, *Archive*, or the lead is deleted | Journey ends, nothing sent | — |
| Stale | 90 days with no conversion | Final re-read, then the journey ends | — |

- **Business time** is KSA: Sunday–Thursday, 09:00–17:00 Asia/Riyadh. "+1 business day" from
  Thursday 12:00 is Sunday 12:00.
- **Meetings follow the appointment field, not the status.** The portal's own automation rules
  move leads between "Meeting Scheduling" and "Meeting Scheduled"; a booked appointment time is
  what counts. A booked meeting also counts as contact, so no customer chasers are sent.

---

## 4. Deal journey

`DealJourneyWorkflow` — id `crm-deal-{bitrix deal id}` — `workflows/deal_workflow.py`.

A deal journey runs only for deals that belong to the Sales Academy (see [§8](#8-safety-rules)).
It acts **when a deal enters a stage**, never on unrelated edits.

```mermaid
stateDiagram-v2
    [*] --> New
    New --> MeetingHeld: "تم الاجتماع"
    MeetingHeld --> Proposal: Sent/Follow up
    Proposal --> Hesitant: "متردد / نيرتشر"
    Proposal --> Negotiation
    Hesitant --> Negotiation
    Negotiation --> Proposal: revised proposal
    Negotiation --> Won
    Proposal --> Won
    Hesitant --> Won
    Proposal --> Lost
    Hesitant --> Lost
    Negotiation --> Lost
    Won --> ReviewRequest: +21 days (also in Customer Success)
    Lost --> Recontact: +90 days if still lost
    ReviewRequest --> [*]
    Recontact --> [*]
```

| Stage entered | Immediately | Timers while the deal stays there |
|---|---|---|
| **New** | Task: "book the discovery meeting" (due next business day) | — |
| **Meeting** (if a deal stage is mapped to it) | Confirmation email + WhatsApp from the deal appointment field (`CRM_MEETING_FIELD`); if empty, a task asking the rep to fill it | Reminders 24 h and 1 h before; re-confirmed and re-armed when moved |
| **Meeting held** — "تم الاجتماع" *(create in Bitrix)* | Email + WhatsApp `meeting_held` (summary + thank-you + next steps) | +2 business days: email + WhatsApp `objection_content` (common objections answered + case study) |
| **Proposal** | Day 1: email `proposal_sent` (+ link from `CRM_PROPOSAL_URL_FIELD` if set) + WhatsApp | Day 3 (+2 business days): email + WhatsApp `proposal_followup`; day 5 (+4): email + rep task |
| **Hesitant / nurture** — "متردد / نيرتشر" *(create in Bitrix)* | Email + WhatsApp `hesitant_articles` | +2: `hesitant_free_product`; +4: `hesitant_case_study`; +6: `hesitant_offer` + rep task (business days) |
| **Negotiation** | Task: "follow up the negotiation" | Rep task every 3 business days, up to 5 |
| **Won** | Email + WhatsApp `deal_won` = onboarding welcome + getting-started steps; timeline comment | +21 days: email + WhatsApp `review_request` (review / referral), even after the deal moves to Customer Success → *On Boarding*; then the journey ends |
| **Lost** | Loss-reason task if `CRM_LOSS_REASON_FIELD` is empty; Bitrix process `deal.nurture` (SendPulse monthly newsletter); timeline comment | +90 days, only if still lost: email + WhatsApp `lost_recontact` + rep task; then the journey ends. Reopened → the journey follows the new stage |
| Stage with no mapping (e.g. *Draft proposal*) | Nothing | The previous stage's timers pause; nothing is sent until a mapped stage is entered |

- Re-entering a stage (e.g. back to Proposal after a revision) counts as a new entry: the
  proposal email and its follow-ups run again for the revised proposal.
- Leaving the Closing pipeline before Won (e.g. moved to another pipeline by hand) ends the
  journey as `left_pipeline`; the other pipeline's stages never trigger sales messages.
- A deal idle for 180 days ends the journey. Very long journeys restart themselves
  (continue-as-new) and keep their state.

---

## 5. How Bitrix changes reach the journeys

1. Bitrix's **outbound webhook** posts `ONCRMLEADADD`, `ONCRMLEADUPDATE`, `ONCRMLEADDELETE`,
   `ONCRMDEALADD`, `ONCRMDEALUPDATE` to `POST /api/v1/crm/webhooks/bitrix24`.
2. The endpoint checks the **application token** (`BITRIX24_OUTBOUND_TOKEN`) and the portal
   domain, stores the event in `crm.inbound_events` (each delivery only once) and routes it:
   - a lead we know → wake its journey;
   - an unknown Sales Academy fallback lead → adopt it (if `CRM_ADOPT_BITRIX_LEADS`) and start a journey;
   - a deal in the Sales Academy pipeline or converted from our lead → wake/start the deal journey;
   - everything else (other teams' leads and deals, task events) → `200 ignored`.
3. The woken journey re-reads Bitrix and decides (see the branches above).
4. **The reconciler** (every `CRM_RECONCILE_INTERVAL_SECONDS`, default 5 min) starts journeys that
   never started, retries events that failed to route and polls Bitrix for stage changes the
   webhook missed.

> The outbound webhook can only reach a public URL. In production that is
> `https://api.v3.emasteryacademy.com/api/v1/crm/webhooks/bitrix24`.
> Subscribed events on crm.emasteryacademy.com: lead created/updated, deal created
> (`ONCRMDEALADD`, added 2026-11-30) and deal updated. The same webhook also delivers task
> events; the endpoint answers them `200 ignored`.

---

## 6. Stage mapping (crm.emasteryacademy.com)

Bitrix status ids are portal configuration. The journeys only understand **semantic stages**;
`crm.stage_map` translates. It is filled by `POST /api/v1/admin/crm/stages/sync` and corrected
with `PUT /api/v1/admin/crm/stages/{lead|deal}/{bitrix_stage_id}`. A synced stage with **no**
semantic key means "no automation" — it never falls back to Bitrix's defaults.

**Lead statuses**

| Bitrix id | Name in Bitrix | Semantic stage |
|---|---|---|
| `NEW` | New Lead | new |
| `UC_4Z3HL4` | Call attempts / محاولات الاتصال | contact attempt (set by the rep after a call attempt) |
| `PROCESSED` | Call me Again | contacted |
| `UC_OBU0PZ` | Meeting Scheduling | contacted |
| `UC_GXBGJR` | Meeting Scheduled | meeting |
| `UC_5F367I` / `UC_JJYS0W` | Meeting Postponed / Missed | **meeting reschedule** — reminders and confirmations stop; WhatsApp: postponed → `mb_meeting_postponed`, missed → `appointmentmissed` |
| `CONVERTED` | Good Lead | converted |
| `UC_B9S95W`, `2` | Retarget / Not a Lead | **nurture** (SendPulse newsletter) |
| `JUNK`, `1`, `UC_GFO8MP`, `3` | Junk / Wrong Number / B2C / Archive | junk |
| `IN_PROCESS` | Send a Welcome Message ✉️ | *none* — the journey never moves leads here (see §9) |
| `UC_G24FQL`, `UC_0DYOQE` | testing / Conference | *none* |

**Deal stages — Closing pipeline (category 0)**

| Bitrix id | Name in Bitrix | Semantic stage |
|---|---|---|
| `NEW` | New Deal | new |
| `UC_MTGHELD` *(created by `POST …/stages/ensure`)* | تم الاجتماع (Meeting held) | **meeting_held** |
| `PREPAYMENT_INVOICE` | Draft Technical & Financial Proposal | *none* (internal draft) |
| `UC_1S3V5Q` | Sent/Follow up | proposal |
| `UC_HESITANT` *(created by `POST …/stages/ensure`)* | متردد / نيرتشر (Hesitant / nurture) | **hesitant** |
| `UC_TZHO3T` | Check payment / send invoice | negotiation |
| `EXECUTING` | In progress | negotiation |
| `FINAL_INVOICE` | Final invoice | negotiation |
| `WON` | Deal won | won |
| `LOSE` / `UC_QJWJZU` | Deal lost / B2C | lost |

After creating the two new stages, run `POST /api/v1/admin/crm/stages/sync` (their names are
recognised and pre-mapped) and confirm with `GET /api/v1/admin/crm/stages`.

**Other pipelines** (*Customer Success*, *B2C*) are synced for reference only, with no semantic
keys: their stages never trigger sales messages. Won → *Customer Success: On Boarding* is the
expected hand-off; the won deal's review request still goes out.

**Custom fields used**

| Field | Entity | Purpose |
|---|---|---|
| `UF_CRM_1762073468990` | Lead | Consultation session appointment time (`CRM_LEAD_MEETING_FIELD`) |
| `UF_CRM_691394946718C` | Deal | Consultation session appointment time (`CRM_MEETING_FIELD`) |
| `UF_CRM_1775660373352` | Lead | Personalized booking link (`CRM_BOOKING_LINK_FIELD`); empty → `CRM_BOOKING_URL` |
| `UF_CRM_1762884821`, `UF_CRM_1763654826992`, `UF_CRM_1762887230142` | Lead | Employees band, employees text, country (set at intake) |

---

## 7. Messages

**Email — customer messages come from the responsible rep's own mailbox.** Each customer
email is sent as a **Bitrix CRM email** (`crm.activity.add`, outgoing, completed) from the
mailbox of the lead's/deal's responsible employee (`From: Ebrahim … <ebrahim@emasteryacademy.com>`).
So the email sits in the rep's *Sent* folder, shows natively on the CRM timeline, and the
customer's reply threads back into the lead/deal.

- **No double sends:** every email activity carries `ORIGINATOR_ID = mastery-backend` and an
  `ORIGIN_ID` derived from the journey step. Before sending — and again after any error — the
  workflow looks it up, so a timeout or retry never sends a second copy. The send call itself
  is never retried.
- **Fallback:** if the rep has no email in Bitrix, Bitrix refuses the sender, or a deal has no
  contact, the email goes out from the central sender (`CRM_EMAIL_FROM`, Resend) with
  **Reply-To the rep**, and a timeline comment records why (`rep mailbox unavailable: …`).
- **Internal emails** (new-lead alert, escalation) always use the central sender.
- **Layout:** the same as the B2C emails (`notifications/templates/b2b_sales_email.html.j2`,
  extends `_base.html.j2`). Right-to-left is set on every block (`dir="rtl"` +
  `direction:rtl;text-align:right`), not only on `<html>`, because Gmail and Outlook drop the
  `<html>` attributes; numbers, emails and phones are wrapped in `dir="ltr"` so they keep their
  order. The Resend plain-text part starts each line with a right-to-left mark (U+200F).
- **Setup per rep:** the rep's company mailbox must be connected in **Bitrix → Mail** and
  available to CRM. Send one test email per rep before going live: the step log shows
  `bitrix-activity:<id>` when it went from the rep's mailbox and `resend:… (fallback)` when it
  did not. Verified 2026-11-30 with user 216's mailbox (activity 11370, `IS_MESSAGE_SENT = true`).
  Whether the integration user may send *as other reps* depends on their mailbox access — check
  with each rep's first test.

| Key | To | When |
|---|---|---|
| `lead_welcome` | Customer | Lead onboarding (+ booking link) |
| `lead_followup` | Customer | +2 business days, lead still New (+ booking link) |
| `lead_call_attempt` | Customer | Lead moved to Call attempts (+ booking link) |
| `meeting_confirmed` | Customer | Meeting booked or moved |
| `meeting_warmup` | Customer | 48 h before the meeting |
| `meeting_reminder` | Customer | 24 h and 1 h before the meeting |
| `meeting_reschedule` | Customer | Meeting Postponed / Missed (+ booking link) |
| `meeting_held` | Customer | Deal enters Meeting held |
| `objection_content` | Customer | +2 business days in Meeting held |
| `proposal_sent` | Customer | Deal enters Proposal (day 1) |
| `proposal_followup` | Customer | Day 3 and day 5 in Proposal |
| `hesitant_articles` → `hesitant_free_product` → `hesitant_case_study` → `hesitant_offer` | Customer | Hesitant funnel: entry, +2, +4, +6 business days |
| `deal_won` | Customer | Deal won: onboarding welcome + getting started |
| `review_request` | Customer | 21 days after Won |
| `lost_recontact` | Customer | 90 days after Lost, if still lost (+ booking link) |
| `internal_new_lead` | Assigned rep | Lead onboarding |
| `internal_escalation` | Sales manager | +4 business days without contact |

**WhatsApp** — sent by the backend through the **SendPulse API** (bot *Mastery Academy Business*,
966579299970, `CRM_SENDPULSE_BOT_ID`), approved templates only. WhatsApp only lets a business
open a conversation with a template Meta approved, so every journey message maps to one template
plus the values of its `{{n}}` variables (`domain/whatsapp_catalog.py`). A message whose template
is missing, pending, rejected or doesn't match its variables is recorded as `skipped` with the
reason (`template_pending:mb_deal_won`) — never improvised.

```
journey ──crm_step(whatsapp)──► catalog: message → template + variables
                                   └─ SendPulse POST /whatsapp/contacts/sendTemplateByPhone ──► customer
                                   └─ tag the SendPulse contact "mastery-backend"
                                   └─ crm.whatsapp_contacts (watch for replies 14 days)
                                   └─ Bitrix timeline comment "💬 أُرسلت رسالة واتساب …"
```

| Message | Template | Variables | Status (2026-12-01) |
|---|---|---|---|
| `lead_welcome` | `welcomee` | first name, rep · button: booking link | approved |
| `proposal_followup` | `followup` | first name, rep | approved |
| `meeting_confirmed` | `appointmentconfirm` | meeting time, rep, meeting link | approved |
| `meeting_moved` (meeting time changed) | `appointmentdelayed` | new time, rep, meeting link | approved |
| `meeting_missed` (lead *Meeting Missed*) | `appointmentmissed` | first name · button: booking link | approved |
| `lead_followup`, `lead_call_attempt`, `meeting_postponed`, `meeting_warmup`, `meeting_reminder`, `meeting_held`, `objection_content`, `proposal_sent`, `hesitant_*` (4), `deal_won`, `review_request`, `lost_recontact` | `mb_<message>` | see the catalog | **drafts** — submit for approval |

- *Meeting Postponed* (`UC_5F367I`) sends `meeting_postponed`; *Meeting Missed* (`CRM_LEAD_MISSED_STATUS_IDS`,
  default `UC_JJYS0W`) sends `appointmentmissed`.
- Booking buttons on `https://emastryacademy.bitrix24.site/{{1}}` take the path of the lead's own
  link on that site, else `CRM_WHATSAPP_BOOKING_PATH`; with neither the message is skipped.
- Links in the content messages come from `CRM_CONTENT_LINKS` (`articles`, `free_product`,
  `case_study`, `offer`, `review`); a missing link skips that WhatsApp message (the email still goes).
- Meeting link: `CRM_MEETING_LINK_FIELD` (lead/deal field), else "يرسله المستشار قبل الموعد".

*Submitting the drafts* — `POST /api/v1/admin/crm/whatsapp/templates/submit` with
`{"dry_run": true}` shows the exact payloads; `{"dry_run": false}` sends every missing draft to
SendPulse → Meta (names that already exist are never resubmitted). Approval takes minutes to 24 h;
`GET /api/v1/admin/crm/whatsapp/templates` shows each message as ready or the problem. Edit the
wording in `domain/whatsapp_catalog.py` *before* submitting — an approved template can't be edited
in place; to change one later, submit it under a new name and point `CRM_WHATSAPP_TEMPLATES` at it
(`{"deal_won": {"name": "mb_deal_won_v2"}}`).

**Customer replies** — the bot's only webhook belongs to another integration (noqta-chat) and is
**not changed**. Instead the worker polls (`CRM_WHATSAPP_POLL_SECONDS`, 5 min) the latest messages
of contacts we messaged in the last `CRM_WHATSAPP_WATCH_DAYS` (14). A new inbound message:

1. signals the journeys (`customer_replied`): the automated customer chasers of the current
   stage stop (lead follow-up; proposal follow-ups; meeting-held content; hesitant funnel;
   lost re-contact). Stage-entry messages, rep tasks and meeting reminders still go out; a
   later stage starts its own chasers again;
2. adds a Bitrix timeline comment with the reply text;
3. creates a task for the responsible rep, due in 2 business hours.

**Nurture** (Retarget / Not a Lead, deal lost) — the SendPulse contact gets the tag
`mastery-nurture` (only if it already exists; tagging never creates a contact) and, when
`CRM_SENDPULSE_NURTURE_BOOK_ID` is set, the email is added to that SendPulse mailing list.

**What the backend can and cannot do in SendPulse** — `infrastructure/sendpulse_client.py` holds
an allowlist; any other call raises before anything is sent:

| Allowed | Never |
|---|---|
| read bots, account, templates, a contact by phone, a contact's messages | run or edit flows, pause automation |
| send an approved template by phone (no retry) | send free text, set or delete variables |
| add a tag to a contact | delete contacts, templates or tags |
| submit a new template for approval | read or change bot settings / webhooks |
| add an email to a mailing list (nurture) | anything else |

Sending a template creates the SendPulse contact if it doesn't exist (like any message the bot
sends). noqta-chat receives the bot's "outgoing message" events for our sends, and a customer's
reply still reaches the bot's normal flows — exactly as with messages agents send today.

Outside production, WhatsApp only goes to phones in `CRM_TEST_RECIPIENTS` (e.g. `01023154225`),
matched in any format. `CRM_WHATSAPP_ENABLED=false` skips every WhatsApp step.

**Tasks** — created in Bitrix Tasks, assigned to the lead/deal owner (or the manager for
escalations), linked to the CRM record.

**"from mastery backend" marker** — everything the automations create can be told apart from
manual work and from the portal's own robots:

| Created by the workflow | Marker |
|---|---|
| Bitrix tasks | Task tag **from mastery backend** (filter Tasks by this tag) |
| Timeline comments | Last line `— from mastery backend` |
| Leads created from the form | `(from mastery backend)` line in *Comments*, plus `ORIGINATOR_ID = mastery-backend` |
| Emails (Resend) | Tag `source = mastery-backend` (next to `category = crm_<message>`) |
| WhatsApp contacts (SendPulse) | Contact tag **mastery-backend** (and **mastery-nurture**) |

---

## 8. Safety rules

Bitrix is shared by the whole company, so the journeys are deliberately narrow:

- **Leads:** only leads the backend created (`ORIGINATOR_ID = mastery-backend`) or Sales Academy
  fallback leads (`SOURCE_DESCRIPTION` starts with `B2B Sales Academy`, and only while
  `CRM_ADOPT_BITRIX_LEADS=true`). Every other lead in the portal is ignored.
- **Deals:** only deals in `CRM_DEAL_CATEGORY_ID` (Closing pipeline = `0`), or — when no pipeline
  is configured — deals converted from our own leads.
- **Test recipients:** outside production, customer emails and WhatsApp only go to
  `CRM_TEST_RECIPIENTS`. Phones match in any format: `01023154225`, `+201023154225` and
  `00201023154225` are the same line.
- **No double sends:** each step key is recorded once per journey; retries and restarts skip it.
- **No stale messages:** every timer re-reads Bitrix before it acts.
- **People win:** the journey never moves a lead the rep has already advanced.

---

## 9. Bitrix permissions and retiring old automations

The portal already has its own automation (robots, triggers and business processes) built before
this workflow. Anything that sends the **same message at the same moment** must be switched off,
or customers get it twice. We saw this risk during testing: the status *Send a Welcome Message*
(`IN_PROCESS`) and the meeting statuses have automation of their own — a robot moved a lead from
*Meeting Scheduled* back to *Meeting Scheduling* within a second.

### 9.1 Who can do the cleanup

Automation rules cannot be listed or deleted through the REST API with our webhook (Bitrix
returns *Access denied* — the REST robot/trigger methods only manage an application's own robots).
The cleanup is done **by a person in the Bitrix UI** with one of:

| Access | What it allows | Where to grant it |
|---|---|---|
| **Portal administrator** (recommended for the cleanup) | Everything below, plus seeing all business-process instances | *Settings → Administrators* (Bitrix24 account owner) |
| CRM role with **"Edit settings"/configure permission on Leads and Deals** | Edit automation rules (robots) and triggers on lead statuses and deal stages | *CRM → Settings → Access permissions → Roles* |
| Business-process template rights | Edit, disable autostart or delete CRM business-process templates | *CRM → Settings → Automation → Business processes* (admin by default) |
| Access to the SendPulse app settings | See templates/automations configured inside the WhatsApp connector | *Applications → SendPulse* |

Menu names vary slightly by Bitrix24 edition and language; the account owner can always find
them through *Settings → Access permissions*.

### 9.2 Permissions the integration itself needs

| Credential | Required access |
|---|---|
| **Inbound webhook** (`BITRIX24_WEBHOOK_URL`) | Scopes **crm, task, user** — nothing else (WhatsApp no longer uses business processes). Creating the two deal stages (`POST …/stages/ensure`) needs this webhook to belong to a portal **administrator**; afterwards it can be replaced by a non-admin one. Create it under a dedicated integration user whose CRM role can **read and edit all leads and deals** (not only their own), create tasks for other users, and start business processes. The webhook acts with that user's permissions. |
| **Outbound webhook** (`BITRIX24_OUTBOUND_TOKEN`) | Events: Lead created/updated/deleted, Deal created/updated/deleted. Handler: the production URL in §5. |

> The webhook used during testing grants nearly every scope on the portal. Replace it with the
> minimal one above, and rotate the webhooks whose URLs were written into `docs/bitrix.txt` and
> demo1 `.dev.vars`.

### 9.3 What to audit and what to do with it

Open each item, note what it sends, then apply the decision. **Export or screenshot before
deleting** — robots cannot be restored once removed.

| Where in Bitrix | What to look for | Decision |
|---|---|---|
| Leads → Kanban → **Automation rules** on *New Lead* | Welcome email / WhatsApp / "send booking link" robots | Remove the welcome email and WhatsApp (the journey sends them). Keep internal-only robots (e.g. notify a channel). |
| Leads → *Send a Welcome Message* (`IN_PROCESS`) | Welcome message robots | The journey never moves leads here any more. Remove its customer messages or retire the status. |
| Leads → *Call attempts* (`UC_4Z3HL4`) | Any customer message on entry | Remove: every new Sales Academy lead now enters this status automatically. |
| Leads → *Meeting Scheduling* / *Meeting Scheduled* | Robots that change status, send booking links or meeting confirmations | Remove meeting confirmations/reminders (the journey sends them from the appointment field). Keep booking-link sending only if the journey does not replace it. |
| Leads → **Triggers** on any status | Triggers that move leads automatically (e.g. on email open, form fill) | Keep only if they don't fight the journey; document them. |
| Deals (Closing pipeline) → *Sent/Follow up* | Proposal emails or follow-up robots | Remove customer messages (journey sends proposal + follow-ups). |
| Deals → *Deal won* | Thank-you / welcome messages | Remove the customer thank-you (journey sends `deal_won`). |
| CRM → Automation → **Business processes** for Leads/Deals with *autostart* | Processes that run on create/update and send messages | Turn autostart off or delete duplicates. Keep the WhatsApp processes the journey starts (they must **not** autostart). |
| **CRM forms** (web forms) auto-reply | Auto-reply email to the person who submitted | Disable for Sales Academy forms. |
| **Open Channels** / SendPulse connector | Automatic greeting replies | Keep conversational replies; remove scheduled marketing pushes to the same leads. |
| Field-driven automation, e.g. *Send Email with Booking link?* (`UF_CRM_1776541297388`) | Robots fired by a field change | Keep if the sales team uses it deliberately; make sure the journey doesn't send the same content. |

### 9.4 Step by step in the Bitrix UI

Do this as a portal administrator, on a quiet hour, one pipeline at a time.

**A. Before changing anything — record what exists**

1. Open **CRM → Leads**, switch to the **Kanban** view (the board with status columns).
2. Click **Automation rules** (top right of the board). The board turns into the automation
   editor: each status column shows its **triggers** at the top and its **robots** (automation
   rules) underneath.
3. Take a screenshot of every column. Click each robot that sends an email, SMS, WhatsApp,
   moves the status or starts a business process, and screenshot its settings (recipient, text,
   delay, condition). Robots cannot be restored once deleted.
4. Repeat in **CRM → Deals**, choosing **Closing pipeline** in the pipeline tabs at the top
   (also check *Customer Success* if Sales Academy deals move there).

**B. Prefer "exclude Sales Academy" over "delete"**

Most of these robots also serve other teams' leads (B2C, conferences, retargeting). Deleting
them would break those flows. Instead, make each conflicting robot skip Sales Academy records:

1. In the automation editor, click the robot → open its settings.
2. Find **Condition** (shown as *Condition* / *Run condition* under the robot's main settings)
   and add a field condition:
   - Leads: **Source description** — *does not contain* — `B2B Sales Academy`
   - Deals: **Pipeline/Category** is not *Closing pipeline*, or (if Closing is Sales Academy
     only) delete the robot instead.
3. Click **Save** on the robot, then **Save** at the bottom of the automation editor
   (changes are lost if you leave the editor without saving).

Delete a robot only when it exists solely for the Sales Academy flow that this workflow now
runs: hover the robot → click its **×** (or open it → **Delete**) → **Save** at the bottom.

**C. Statuses and stages to check (leads)**

| Status column | Typical conflicting robot | Action |
|---|---|---|
| *New Lead* | "Send welcome email / WhatsApp", "Send booking link" | Exclude Sales Academy (condition) or delete |
| *Send a Welcome Message ✉️* | Welcome message robot | Exclude Sales Academy; the journey never moves leads here |
| *Call attempts* | Any customer message on entry | Exclude Sales Academy — every new Sales Academy lead enters this column |
| *Meeting Scheduling* / *Meeting Scheduled* | "Change status" robots (we saw one move a lead back within a second), meeting confirmation / reminder messages | Remove customer confirmations/reminders for Sales Academy; review whether the status-flip robot is still wanted |
| Any column — **triggers** row | Triggers that move a lead on email open, form fill, call, etc. | Keep if useful; they don't send messages themselves, but every status change they make wakes the journey |

**D. Stages to check (deals, Closing pipeline)**

| Stage column | Typical conflicting robot | Action |
|---|---|---|
| *New Deal* | Welcome / "we received your request" | Remove for Sales Academy |
| *Sent/Follow up* | Proposal email, follow-up email/WhatsApp after N days | Remove (the journey sends the proposal and the +3/+7 follow-ups) |
| *Deal won* | Thank-you / welcome message | Remove the customer message (journey sends `deal_won`); keep internal robots (invoice, notify finance) |

**E. Business processes that start on their own**

1. Go to **CRM → Settings** (gear / *More* menu) → **Automation** → **Business processes**
   (in some portals: left menu **Automation → Business processes → CRM**).
2. Open **Leads**, then **Deals**. Each template shows its **autostart** setting
   (*When added* / *When changed*).
3. For every template with autostart that sends a customer message for Sales Academy records:
   open it → **Autostart** → untick *When added* / *When changed* → **Save**. Delete it only if
   nothing else uses it.
4. WhatsApp no longer runs through Bitrix: disable every stage robot or process that sends a
   SendPulse WhatsApp message to Sales Academy leads/deals, or the customer gets it twice.
5. To stop a process already running on a test record: open the lead/deal → **Business
   processes** tab in the card → stop the running instance.

**F. Other places that can email the customer**

- **CRM → Sales channels → CRM forms**: open the Sales Academy form (if any) → *Settings* →
  turn off the automatic reply/notification email to the customer.
- **Contact Center → Open Channels / SendPulse**: keep conversational auto-replies; remove any
  scheduled broadcast aimed at new leads.
- **Marketing → Mailings / Sales Intelligence** campaigns that target new leads by segment:
  exclude source *B2B Sales Academy*.

**G. Verify**

Submit one test lead (company name starting with `TEST`) and move it through the stages. Each
email and WhatsApp must arrive **once**; the backend's step log (`GET /api/v1/admin/crm/leads/{id}`)
shows what the journey sent, the Bitrix timeline shows everything else.

**Rule of thumb:** customer-facing messages about the Sales Academy journey (welcome, follow-ups,
meeting confirmation/reminders, proposal, thank-you) belong to this workflow. Internal
notifications, reporting robots and processes for other teams stay in Bitrix.

After the cleanup, run one test lead end to end (§11) and check the customer receives each
message exactly once.

---

## 10. Configuration

| Setting | Example / default | Purpose |
|---|---|---|
| `CRM_ENABLED` | `false` | Master switch: workflows start only when true |
| `BITRIX24_WEBHOOK_URL` | secret | Inbound webhook (REST credential) |
| `BITRIX24_OUTBOUND_TOKEN` | secret | Authenticates Bitrix → backend events |
| `BITRIX24_DOMAIN` | `crm.emasteryacademy.com` | Events from other portals are rejected |
| `CRM_INTAKE_KEY` | secret | Shared with the landing page (`X-Intake-Key`) |
| `CRM_ASSIGNEE_USER_IDS` | `14` | Reps that receive new leads (rotated) |
| `CRM_MANAGER_USER_ID` | — | Escalation tasks and emails |
| `CRM_DEAL_CATEGORY_ID` | `0` (default) | Sales pipeline (Closing). A deal leaving it (e.g. Won → Customer Success) ends its sales journey; other pipelines never get sales meanings in the stage map |
| `CRM_ADOPT_BITRIX_LEADS` | `true` | Adopt fallback leads born in Bitrix |
| `CRM_LEAD_MEETING_FIELD` | `UF_CRM_1762073468990` | Lead appointment time |
| `CRM_MEETING_FIELD` | `UF_CRM_691394946718C` | Deal appointment time |
| `CRM_BOOKING_LINK_FIELD` | `UF_CRM_1775660373352` | Lead field with the personal booking link |
| `CRM_BOOKING_URL` | — | Booking link when the lead field is empty |
| `CRM_CONTENT_LINKS` | `{}` | `{"articles", "free_product", "case_study", "offer", "getting_started", "review"}` → URLs used as buttons; a missing link drops the button |
| `CRM_PROPOSAL_URL_FIELD` / `CRM_LOSS_REASON_FIELD` | — | Optional deal fields |
| `SEND_PULSE_API_KEY` | secret | SendPulse API key (Settings → API → API keys); IP-restrict it to the servers |
| `CRM_SENDPULSE_BOT_ID` | `6a871cededd881baba0c51e2` | WhatsApp bot *Mastery Academy Business* |
| `CRM_WHATSAPP_ENABLED` | `true` | Kill switch for every WhatsApp step |
| `CRM_WHATSAPP_TEMPLATES` | `{}` | Optional renames: `{"deal_won": {"name": "mb_deal_won_v2"}}` (§7) |
| `CRM_WHATSAPP_BOOKING_PATH` | — | Path for `https://emastryacademy.bitrix24.site/{{1}}` buttons when the lead has no link on that site |
| `CRM_WHATSAPP_POLL_SECONDS` / `CRM_WHATSAPP_WATCH_DAYS` | `300` / `14` | Reply polling cadence and how long a contact is watched after our last send |
| `CRM_SENDPULSE_NURTURE_BOOK_ID` | — | SendPulse mailing list for the long nurture (tag only when empty) |
| `CRM_LEAD_MISSED_STATUS_IDS` | `UC_JJYS0W` | Lead statuses that mean "meeting missed" |
| `CRM_MEETING_LINK_FIELD` | — | Lead/deal field with the online meeting link |
| `CRM_EMAIL_VIA_BITRIX` | `true` | Only with `CRM_EMAIL_PROVIDER=bitrix`: customer emails from the rep's Bitrix mailbox (§7) |
| `CRM_EMAIL_FROM`, `CRM_EMAIL_FROM_NAME`, `CRM_EMAIL_REPLY_TO` | — | Central sender for fallback and internal emails (reply-to defaults to the rep) |
| `CRM_TEST_RECIPIENTS` | `m.gomaa@emasteryacademy.com,01023154225` | Non-production allowlist (emails and WhatsApp numbers) |
| `CRM_RECONCILE_INTERVAL_SECONDS` | `300` | Reconciler cadence |
| `CRM_DATABASE_URL` | empty | Move the `crm` schema to its own database |
| `TEMPORAL_CRM_TASK_QUEUE` | `mastery-b2b-sales` | Worker queue |
| `CRM_BITRIX_MODE` | `live` | `simulate` = Bitrix simulator (§0), refused in production |
| `CRM_MATRIX_ONLY` | `true` | Customer messages exactly per the automation matrix |
| `CRM_EMAIL_PROVIDER` | `sendpulse` | `sendpulse` (SMTP API, Resend fallback) / `bitrix` (rep mailbox) / `resend` |
| `CRM_MEETING_DURATION_MINUTES` | `30` | Meeting end = start + this (attended / no-show timing) |
| `CRM_TIME_SCALE` | `1` | Non-production: divide every delay (1440 = a day per minute) |
| `CRM_TAGS_FIELD` | `UF_CRM_SA_TAGS` | Bitrix lead/deal field for SA-* tags |
| `CRM_WHATSAPP_BOOKED_IMAGE_URL` | — | Image for the `sa_booked_card` header |
| `CRM_EMAIL_ASSETS_BASE_URL` | `https://business.sales.emasteryacademy.com/email` | Public folder with the email images (demo1 `public/email`) |
| `CRM_PARTNER_LOGO_FIELD` | — | Deal field with the customer's logo URL (welcome-partner email) |
| `BITRIX24_FALLBACK_WEBHOOK_URL` | secret | Bitrix24 app proxy used when the webhook refuses (§0c) |
| `BITRIX24_FAILOVER_COOLDOWN_SECONDS` | `300` | How long a refusing endpoint is skipped |
| `CRM_USERS` | Ebrahim (14) | Rep name/email when `user.get` is not allowed |
| `CRM_FORMS` / `CRM_FORM_SECRETS` | `{}` | Landing-page form webhooks (§0b): overrides and Framer secrets |
| `CRM_NURTURE_EMAIL3` | `{}` | Third nurture email (default: the د. ثابت video from `CRM_VIDEO_LINKS`): `{"subject","heading","lines":[…],"link","link_label"}` |
| `CRM_REPLIED_FIELD` | `UF_CRM_SA_REPLIED` | Bitrix checkbox the rep ticks when the customer replied by email: stops every sequence |
| `CRM_VIDEO_LINKS` | the script's four videos | `{"attended","nobooking","noshow","attended_quiet","nurture"}` → YouTube URLs (https only) |
| `CRM_UNSUBSCRIBE_SECRET` | secret, 32+ chars | Signs unsubscribe links; required in production for marketing emails |
| `CRM_EMAIL_CONTACT` | `business@emasteryacademy.com` | Contact address in the email footer |

Landing page (Cloudflare Pages secrets): `BACKEND_URL`, `CRM_INTAKE_KEY`, and
`BITRIX24_WEBHOOK_URL` (fallback only, CRM scope is enough).

---

## 11. Operations

**Go-live checklist**

1. Apply `migrations/20270106_crm_foundation.sql`, `migrations/20270107_crm_whatsapp.sql` and `migrations/20270108_crm_matrix.sql`.
2. Do the Bitrix cleanup in §9 and create the minimal inbound webhook.
3. Configure the outbound webhook (§5) and note its token.
4. Set the secrets and settings (§10); `CRM_ENABLED=true`. The worker runs `crm` by default.
5. `POST /api/v1/admin/crm/stages/sync`, then check the mapping against §6.
6. `POST /api/v1/admin/crm/stages/ensure?dry_run=true`, then `?dry_run=false` with the admin
   webhook: creates **تم الاجتماع** and **متردد / نيرتشر** in the Closing pipeline and maps them.
7. WhatsApp: `GET /api/v1/admin/crm/whatsapp/status`; review the drafts, then
   `POST …/whatsapp/templates/submit` (`dry_run: false`); wait for approval in
   `GET …/whatsapp/templates`; `POST …/whatsapp/test` to your own number.
8. Set `CRM_BOOKING_URL`, `CRM_MEETING_LINK_FIELD`, `CRM_EMAIL_FROM`, `CRM_PROPOSAL_URL_FIELD`,
   `CRM_CONTENT_LINKS` and `CRM_UNSUBSCRIBE_SECRET`; run `POST /admin/crm/setup/ensure` (§0) to
   create `UF_CRM_SA_REPLIED`.
9. Set the landing-page secrets and submit one test lead.

**Admin API** (`admin:marketing:read` / `write`)

| Endpoint | Use |
|---|---|
| `GET /api/v1/admin/crm/leads` | List leads with stage and Bitrix ids |
| `GET /api/v1/admin/crm/leads/{id}` | One lead: journeys + every step (sent, skipped, failed and why) |
| `POST /api/v1/admin/crm/leads/{id}/wake` | Start a journey that never started, or make it re-read Bitrix now |
| `GET /api/v1/admin/crm/stages` · `POST …/stages/sync` · `PUT …/stages/{entity}/{id}` | Stage mapping |
| `POST /api/v1/admin/crm/stages/ensure?dry_run=` | Create the missing sales stages (idempotent; admin webhook) and map them |
| `GET /api/v1/admin/crm/whatsapp/status` | API key, bot, plan, kill switch |
| `GET /api/v1/admin/crm/whatsapp/templates` | Every message: template, approval status, variable check, `ready` |
| `POST /api/v1/admin/crm/whatsapp/templates/submit` | Submit missing drafts for Meta approval (`dry_run` default) |
| `POST /api/v1/admin/crm/whatsapp/test` | Send one message with sample values — only to `CRM_TEST_RECIPIENTS` phones |
| `GET /api/v1/admin/crm/whatsapp/contacts/{phone}` | SendPulse contact, tags, last 20 messages, reply-watch row |
| `POST /api/v1/admin/crm/reconcile` | Run one reconciliation pass now |

**Reading the step log** — `crm.workflow_steps.status`: `succeeded` (with the Resend id, task id
or `sendpulse:<message id>`), `skipped` (with the reason, e.g. `template_pending:mb_deal_won`,
`not_in_test_recipients`, `no_customer_email`), `failed` (with the error; retried, never blocks
the journey).

**End-to-end test recipe** (no follow-ups leak into real time): run a throwaway Temporal dev
server (`temporalio.testing.WorkflowEnvironment.start_local(port=7234)`), the API and worker
containers with local code, `CRM_ADOPT_BITRIX_LEADS=false`, `CRM_TEST_RECIPIENTS=<your email>`
and the reconciler off; expose the API through ngrok (a traffic-policy `url-rewrite` can map any
registered webhook path to `/api/v1/crm/webhooks/bitrix24`); move the test lead/deal through the
stages and watch `crm.workflow_steps`. Stop the dev server afterwards — its journeys disappear
with it.

---

## 12. Code map and tests

| Layer | Files |
|---|---|
| domain | `automation_matrix.py` (track 1 rows, sequences A–D, tags), `unsubscribe.py` (signed tokens), `models.py` (semantic stages, Bitrix field mapping), `policies.py` (KSA business calendar, follow-up schedules), `whatsapp_catalog.py` (message → template + variables, Arabic drafts) |
| application | `services.py` (intake, webhook parsing/verification, routing, reconciler, stage sync + ensure), `whatsapp.py` (reply poller), `ports.py` |
| infrastructure | `bitrix_client.py` / `bitrix_adapter.py` (REST, ~2 req/s, retries), `sendpulse_client.py` (endpoint allowlist, no-retry sends), `repositories.py` (raw T-SQL), `database.py`, `emails.py`, `temporal.py` |
| workflows | `lead_workflow.py`, `deal_workflow.py`, `sequence_workflow.py` (track 2, A–D), `nurture_workflow.py`, `activities.py` (all I/O, every side effect guarded; `crm_sequence_gate`) |
| presentation | `router.py` (intake + webhook), `admin_router.py` |
| landing page | `b2b_sales_academy/demo1/functions/_lib/leads.ts`, `src/lib/attribution.ts` |

Tests: `tests/unit/sales/` — business calendar, field mapping, Bitrix client retries, webhook
parsing and token checks, intake validation, every email template, routing/adoption rules, and
both journeys on Temporal's time-skipping server (follow-ups, cancellation on contact, meeting
confirm/reschedule/reminders, conversion, proposal follow-ups, won/lost, WhatsApp replies stopping
chasers); `test_matrix_journeys.py` — the matrix against the script, each sequence end to end
and every stop rule, the throttle and the nurture handover; `test_replay.py` — v1 histories still
replay; `test_whatsapp.py` — SendPulse allowlist and no-retry sends, phone formats, template
variables and buttons, draft validity, reply poller, idempotent stage creation.
