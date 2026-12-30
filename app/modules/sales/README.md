# CRM workflow — B2B Sales Academy on Bitrix24

This module carries every Sales Academy lead from the landing-page form to a won or lost
deal. **Bitrix24 is where the sales team works** and the source of truth for stages. **This
backend owns the process**: it stores the lead, creates and assigns it in Bitrix, sends the
emails, triggers WhatsApp, creates tasks, runs the follow-up timers and reacts to every stage
change until the deal is closed.

- [0. Automation matrix v2 and Bitrix simulator (2026-12-07)](#0-automation-matrix-v2-and-bitrix-simulator-2026-12-07)
- [0b. Landing-page form webhooks (Framer)](#0b-landing-page-form-webhooks-framer)
- [0c. Bitrix fallback layers (webhook → Bitrix24 app proxy)](#0c-bitrix-fallback-layers-webhook--bitrix24-app-proxy)
- [0d–0g. Marketing (moved)](#0d0g-marketing-moved)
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
| 3–4 | Meeting booked (lead meeting field set) | now; again if moved | email / WA details | `meeting_confirmed` / `sa_booked_card` | SA-Booked | LeadJourney |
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
- No Meet link means no placeholder text: the email drops the join link, and the rep gets a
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

- The layout is `notifications/templates/b2b_sales_academy_email.html.j2`. It is built from blocks set in `messaging/infrastructure/b2b_emails.py`: progress steps, meeting card, numbered list, icon list, timeline, quote, dashboard image, meta row, dark step cards, webinar hero and buttons.
- The dark variant switches through `prefers-color-scheme` (Apple Mail, iOS, Outlook.com). Gmail always shows the light one.
- Images are PNGs cropped from the design: logo, expert photo, glass icons and dashboards. They live in `b2b_sales_academy/demo1/public/email/` and are served from `CRM_EMAIL_ASSETS_BASE_URL` (default `https://business.sales.emasteryacademy.com/email`). If that setting is empty, the emails render without images.
- The welcome-partner email shows the customer's logo when `CRM_PARTNER_LOGO_FIELD` (a deal field with an https URL) is filled.
- **No buttons in customer emails** (2026-12-17). The text asks for a reply. The Meet, offer, onboarding and webinar links are plain text links (`links` block), as is a marketing email's optional link (`button_label` + `button_url`; both needed).
- Replies go to the rep, else to `NOTIFICATIONS_REPLY_TO` / `CRM_EMAIL_CONTACT`: the sending domain receives no mail.
- Meeting dates are written in Arabic, for example "الخميس 10 ديسمبر 2026 · 11:00 ص".
- The webinar campaign takes `speaker_name`, `speaker_title` and `platform`.

**WhatsApp:** the 16 `sa_*` drafts carry the script's wording. Confirmations and reminders are
UTILITY templates; the track-2 chasers are MARKETING.

- Meta rejects a template that starts or ends with a variable, so some messages open with "مرحباً" or end with a closing line.
- Until a draft is approved, the message uses the approved template it replaces: `appointmentconfirm`, `appointmentdelayed` or `followup`. With no such template, the message is skipped as `template_*`.
- Submit the drafts with `POST /admin/crm/whatsapp/templates/submit`.
- Meta does not let an approved text change: new wording gets a new template name (`…_v2`), and the message keys stay the same.
- **No self-booking page.** Staff schedule every meeting. Booking prompts ask the customer to reply with a time (`{reply_url}` in emails = `mailto:` the rep). Links to `*.bitrix24.site` / `b24form` are refused in every editor and blocked again before sending (`booking_link_blocked`, `app/core/booking_links.py`).

**Bitrix setup for the matrix:** `POST /admin/crm/setup/ensure?dry_run=true` checks for the lead status *Meeting Done*, the field `UF_CRM_SA_TAGS` and the checkbox `UF_CRM_SA_REPLIED` on leads and deals. Run it with `?dry_run=false` to create them, which needs an admin webhook.

### No-answer ladder (2026-12-14)

The rep calls and the customer does not pick up: the rep moves the lead to **No Answer 1** (or an AI
client calls `crm_mark_no_answer`). The lead journey (`domain/no_answer.py`, patch `crm-no-answer-v1`)
then runs:

| Status | On entry | If nothing changes |
|---|---|---|
| No Answer 1 (`UC_NOANS1`) | tag `SA-NoAnswer`, WhatsApp `sa_no_answer` | after 24 h the journey moves it to No Answer 2 |
| No Answer 2 (`UC_NOANS2`) | WhatsApp `sa_no_answer` | after 7 days the journey moves it to «متردد / Nurturing» |
| No Answer 3 (`UC_NOANS3`, rep only) | WhatsApp `sa_no_answer` | after 7 days → «متردد / Nurturing» |
| «متردد / Nurturing» (`UC_NURTURE`, key `nurture`) | journey ends: tag `SA-Nurture` (→ ActiveCampaign for the ad retargeting audience, SendPulse nurture list) and the 3 nurture emails | — |

The WhatsApp is the sales team's wording: «*فريق اكاديمية المبيعات* مرحبا {name} ، حاولنا نتواصل معك بمكالمة
بس ما قدرنا نوصلك …» (UTILITY template, submit it with `POST /admin/crm/whatsapp/templates/submit`;
until Meta approves it the message is skipped).

An automatic move happens only while the lead still sits in the status the journey saw, the "customer
replied" box is not ticked, no future meeting is set and no WhatsApp reply came in. Each move leaves a
Bitrix comment. Sequence A (no booking) keeps running through the No Answer statuses; the one-WhatsApp-a-day
rule pushes its rows after a no-answer message.

Setup: `POST /admin/crm/setup/ensure?dry_run=false` creates the four statuses and pins their keys
(`no_answer`, `nurture`). Settings: `CRM_NO_ANSWER_ENABLED` (kill switch, default on),
`CRM_LEAD_NO_ANSWER_STATUS_IDS`, `CRM_LEAD_NURTURE_STATUS_ID`, `CRM_NO_ANSWER_ADVANCE_HOURS` (24),
`CRM_NO_ANSWER_NURTURE_DAYS` (7).

### CRM edits and deletes reach the backend

Every CRM event for a known lead (outbound webhook or the 5-minute reconciler) first copies the record
onto `crm.leads` (`application/lead_sync.py`): name, email, phone, company, rep and stage. An empty CRM
value never wipes ours. A changed email, name or company goes to marketing as `sales.contact_snapshot`.
Messages always read the live CRM record, so a new phone number is used from the next WhatsApp on.
A deleted lead gets `status = deleted` (migration `20270218_crm_lead_deleted.sql`): an open journey
wakes and stops, sequences and nurture stop at their next gate, and nothing restarts it.

Deleted leads leave every list and count: the lead list, facets, segments, pipeline board and
`/stats/*` (pass `status=deleted` to list them). A delete never shows up in the reconciler's change
poll, and a webhook can be lost, so every `CRM_LEAD_SWEEP_MINUTES` (default 60, 0 = off) the reconciler
re-reads each open lead from the CRM (`sweep_leads`). "Not found" marks the lead deleted. Any other
error leaves it alone. `POST /admin/crm/leads/sync` (MCP `leads_sync_from_crm`) runs the same sweep on
demand and lists the leads it found deleted.

### Moving records and steering journeys (API and MCP)

| REST | MCP tool | Does |
|---|---|---|
| `POST /admin/crm/bitrix/{lead|deal}/{id}/move` `{status_id}` | `crm_move` | Move a Sales Academy lead/deal; the journey reacts at once |
| `POST /admin/crm/bitrix/lead/{id}/no-answer` | `crm_mark_no_answer` | Lead → No Answer 1 (starts the ladder) |
| `GET /admin/crm/leads/{id}/journey` | `leads_journey` | Every automation of the lead with its live Temporal state |
| `POST /admin/crm/leads/{id}/journey/stop` | `leads_journey_stop` (dry run → confirm) | Cancel running automations; the CRM record is untouched |
| `POST /admin/crm/leads/{id}/wake` | `leads_wake` | Re-read the CRM now (refused for deleted leads) |
| `POST /admin/crm/leads/sync` | `leads_sync_from_crm` | Re-read every open lead from the CRM now (deletes + edits) |

Each lead keeps its exact CRM status in `crm.leads.bitrix_status_id` (migration `20270219`), next to
the semantic `stage`. Every CRM sync of the lead and the hourly sweep fill it, and a move from the
dashboard or MCP sets it right away. `GET /admin/crm/leads?bitrix_status=<id>` (`none` = not known
yet) serves the dashboard board, which has one column per Bitrix lead status. The stage sync
(`/stages/sync`, `/setup/ensure`) also forgets statuses that were deleted in Bitrix.

### Meetings on Google Meet (2026-12-16)

Customers no longer get a self-booking link. They reply with a suitable time, and staff set the meeting in one of two places:

| Where | What happens |
|---|---|
| Dashboard (lead page or **Meetings**), or the `meetings_*` MCP tools | The event goes into the host's calendar, then date and Meet link are written to Bitrix in one update |
| Bitrix (the rep fills the meeting date) | Before confirming, the journey's `ensure_meeting` step creates or moves the event and writes the link back |

Either way the **journey** tells the customer (confirmation, then 24 h / 3 h / 15 min reminders), because it reacts to the date in the CRM. Cancellations and changes without a new date go through `MeetingNoticeWorkflow`. Google never emails customers (`sendUpdates=none`).

- **Host**: the chosen one; else the record's rep, else `CRM_MEETING_FALLBACK_HOST_ID`, whichever has connected Google. With nobody connected the journey uses `CRM_REP_MEETING_LINKS` / `CRM_DEFAULT_MEETING_LINK` as before and leaves a note on the record.
- **Connecting a host**: dashboard → Integrations → Google Meet hosts. The host signs in once; the refresh token is stored encrypted (`GOOGLE_TOKEN_KEY`). Losing that key means every host connects again.
- **Google Cloud**: Calendar API enabled, audience *Internal* (an *External* app in testing loses its tokens after 7 days), redirect URI `{API_PUBLIC_BASE_URL}/api/v1/integrations/google/oauth/callback`.
- **Reconciler**: every pass compares upcoming meetings with Bitrix and Google. A time changed in Google Calendar is written to Bitrix; a date cleared in Bitrix, a lost or a deleted lead removes the event; an event deleted in Google leaves a note for the rep.
- **No booking links**: `app/core/booking_links.py` refuses `bitrix24.site` / `b24form` links in emails, WhatsApp templates and flows, when saved and again when sent. `scripts/scan_booking_links.py` searches stored content (read-only).

Code: `application/meetings.py`, `presentation/meetings_router.py`, `integrations/infrastructure/google/`, migration `20270221_crm_meetings.sql`.

### Editable journeys (2026-12-16)

Staff edit **what** a customer gets and **when** in the dashboard (**Automations → Built-in journeys**), with the same visual builder as the marketing flows. The lead and deal workflows still decide **that** something happened (a registration, a meeting, a missed meeting…); each such moment starts one `JourneyFlowWorkflow` that runs the published graph.

| Journey | Starts when | Default content |
|---|---|---|
| `registered` | The form arrives | Rows 1–2, then sequence A |
| `meeting` | A meeting is set or moved | Rows 3–7 |
| `noshow` | The lead is marked missed | Sequence B |
| `attended` | The customer attended | Rows 8–9, then sequence C |
| `quote` | The deal enters the proposal stage | Row 14, then sequence D |
| `won` | The deal is won | Rows 18–19 |
| `no_answer` | No Answer 1, 2 or 3 | The WhatsApp message and the timed status moves |
| `nurture` | A sequence ends without an answer, or the nurture status | Nurture emails 1–3 |

- **Nothing edited = the original journey.** `domain/journey_flows.py` builds the default graphs from `automation_matrix.py`.
- **Publishing affects customers who enter from then on.** A run keeps the graph it started with. Turning a journey off stops its runs before their next step, and they do not resume.
- **Stops that staff cannot remove**: a reply (WhatsApp is detected; for an email reply the rep ticks "customer replied"), unsubscribe, a booking or a stage change, at most one follow-up WhatsApp and one marketing email per customer per day, test recipients outside production, no self-booking link, only templates Meta approved.
- **Reply detection** reads `crm.whatsapp_contacts`. `last_inbound_seen_at` starts as the time of *our* first send, so only a row with `replies > 0` is a reply.
- **Waits** add up from the start of the journey. A step held for working hours or the daily limit does not push the later ones.
- **Old runs**: customers who were mid-journey when this was released finish on the fixed sequences.
- **Kill switch**: `CRM_JOURNEY_FLOWS_ENABLED=false` runs the fixed sequences for new customers. A missing table or an unreadable graph falls back to the original journey, so confirmations still go out.

API `/admin/crm/journeys`, MCP tools `journeys_*` (§9.6), tables `crm.journey_flows`, `crm.journey_flow_versions`, `crm.journey_runs` (migration `20270223_crm_journeys.sql`).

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
   ├─ email "طلب جديد من …"  → notify list (hossam.anwar@), fallback list (b.saleh@) if that fails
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

### Assessments

Public quizzes on the Sales Academy site (`/assessments/{slug}`), edited in the dashboard. Rules and
scoring: `domain/assessments.py`. Service: `application/assessments.py`. Routes: `presentation/assessments_router.py`.

- **Public:** `GET /crm/assessments`, `GET /crm/assessments/{slug}` (no points), `GET /crm/assessments/results/{token}`.
  `PUT …/{slug}/progress` and `POST …/{slug}/submit` need `X-Intake-Key`; the site also sends `X-Visitor-IP`.
- **Dashboard:** `/admin/crm/assessments` (list, draft, publish, status, analytics, responses, export).
- **New assessment:** `POST /admin/crm/assessments` makes a blank draft, or a copy with `copy_from`.
- **Versions:** publishing locks a copy. A result is always shown with the version the person answered.
- **Lead:** a finished quiz becomes one `sales-assessment` form submission, so the team email, Bitrix lead and
  retries are the ones above. **It starts no journey:** the source description never starts with "B2B Sales
  Academy", and ActiveCampaign gets no `lead_created` event, stage or B2B list.
- **ActiveCampaign:** the contact joins `ACTIVECAMPAIGN_B2B_ASSESSMENT_LIST_ID` (default 14, "Sales Team Assessment
  - B2B"; empty = no list) with tags `form:sales-assessment`, `assessment:<slug>`, `assessment-level:<level id>` and
  fields `B2B_JOB_TITLE`, `B2B_SALES_TEAM`, `B2B_UTM_*`, `B2B_ASSESSMENT`, `B2B_ASSESSMENT_{SCORE,LEVEL,PRIORITIES,URL,DATE}`.
  The fields hold the latest attempt; level tags add up. New fields need one run of the ActiveCampaign setup
  (dashboard → Integrations). People from before: `scripts/sync_assessment_contacts.py`.
- **Booking after a quiz:** `POST /crm/leads` takes `assessmentToken`; the score and result link go into the
  booking lead's comments.
- **Retries:** `run_assessment_deliveries` (worker, every minute) sends what is missing.
- **Setup:** `migrations/20270227_crm_assessments.sql`, then `scripts/seed_assessments.py` (loads the first one as a
  draft). Kill switch: `CRM_ASSESSMENTS_ENABLED` (default true).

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

- It accepts only the form's `allowed_origins` (for `team-training-48h`: `https://business.emasteryacademy.com`, and `https://mastery-business.pages.dev` for the Astro site preview; source in `b2b_sites/business`), and answers with CORS for that origin.
- **Honeypot:** a filled `website` field is answered `{"ok": true}` and nothing is stored.
- Email or phone is required. Rate limit: 5/min and 30/h per IP (fails open if Redis is down).
- It answers `{"ok": true}` like `lead.php`.

**Live check 2026-12-02**

- The webhook was refused, and reads went through the proxy (lead, statuses, `modified_since`).
- A TEST submission on the browser endpoint was stored, notified, and created **lead 3412** through the proxy. Lead 3412 has source "ابدأ تدريب فريقك خلال 48 ساعة (form: team-training-48h)", is assigned to 16, and has POST and employee count set.
- The page's fallback order was verified in Chromium with mocked endpoints.

**Status:** `GET /api/v1/admin/crm/provider/status` (alias `/bitrix/status`) shows the active provider, a probe, and which endpoint answers, each endpoint's last error, and its cooldown.

---

## 0d–0g. Marketing (moved)

The ActiveCampaign mirror, the AC automations, segmentation and the backend marketing
automations live in the **marketing module** since 2026-12-09:
[`app/modules/marketing/README.md`](../marketing/README.md). The journeys never call it. They
publish `sales.milestone` events to the outbox (SA-* tags, `deal_lost`, `flag:duplicate`). Landing
forms publish `sales.form_submitted`. Sales reacts to marketing's `marketing.sales_signal` (a rep
task, once per signal, lead and day: `application/signals.py`) and `marketing.unsubscribed`
(the journeys stop marketing emails and WhatsApp). Sales imports only `app.modules.marketing.public`
(the lead segment, tracked and unsubscribe links, who owns the marketing emails).

---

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
| `welcome_whatsapp` | WhatsApp template `sa_welcome_v2` through the SendPulse API (§7) | Skipped if the template isn't approved or the phone is missing |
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
| Customer follow-up | +2 business days | Email `lead_followup` + WhatsApp `lead_followup` (asks for a suitable time) | same |
| Manager escalation | +4 business days | Task + email `internal_escalation` to `CRM_MANAGER_USER_ID` | *New Lead* or *Call attempts*, no meeting booked |
| **Call attempts** | Rep moves the lead to *Call attempts* | Email + WhatsApp `lead_call_attempt` ("we tried to reach you" + asks for a suitable time); the reminder and customer follow-up above stop | — |
| Contacted | Rep moves the lead to *Call me Again* / *Meeting Scheduling* | Nothing is sent; all chasers stop | — |
| Meeting booked | The lead's appointment field gets a future date | Confirmation email + WhatsApp + timeline comment; warm-up and reminders armed | appointment in the future |
| Meeting moved | The appointment date changes | New confirmation; warm-up and reminders re-armed for the new time; old ones never fire | — |
| Warm-up content | 48 h before the appointment | Email + WhatsApp `meeting_warmup` (what to prepare + case study) | only if still ahead when booked |
| Meeting reminders | 24 h and 1 h before the appointment | Email `meeting_reminder` + WhatsApp | only reminders still ahead when the meeting was booked |
| **Meeting Postponed / Missed** | Rep marks the meeting postponed or missed | Warm-up/reminders stop; email + WhatsApp `meeting_reschedule` (asks for a suitable time) | — |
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
| `UC_5F367I` / `UC_JJYS0W` | Meeting Postponed / Missed | **meeting reschedule** — reminders and confirmations stop; WhatsApp: postponed → `mb_meeting_postponed_v2`, missed → `sa_noshow_30m_v2` |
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
| `lead_welcome` | Customer | Lead onboarding (asks for a suitable time) |
| `lead_followup` | Customer | +2 business days, lead still New (asks for a suitable time) |
| `lead_call_attempt` | Customer | Lead moved to Call attempts (asks for a suitable time) |
| `meeting_confirmed` | Customer | Meeting booked or moved |
| `meeting_warmup` | Customer | 48 h before the meeting |
| `meeting_reminder` | Customer | 24 h and 1 h before the meeting |
| `meeting_reschedule` | Customer | Meeting Postponed / Missed (asks for a suitable time) |
| `meeting_held` | Customer | Deal enters Meeting held |
| `objection_content` | Customer | +2 business days in Meeting held |
| `proposal_sent` | Customer | Deal enters Proposal (day 1) |
| `proposal_followup` | Customer | Day 3 and day 5 in Proposal |
| `hesitant_articles` → `hesitant_free_product` → `hesitant_case_study` → `hesitant_offer` | Customer | Hesitant funnel: entry, +2, +4, +6 business days |
| `deal_won` | Customer | Deal won: onboarding welcome + getting started |
| `review_request` | Customer | 21 days after Won |
| `lost_recontact` | Customer | 90 days after Lost, if still lost (asks for a suitable time) |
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
| `proposal_followup` | `followup` | first name, rep | approved |
| `sa_booked_card` (meeting confirmed) | `sa_booked_card_v2`, else `appointmentconfirm` | first name, rep, date, time, meeting link | v2: submit |
| `meeting_moved` (meeting time changed) | `sa_meeting_moved_v2`, else `appointmentdelayed` | first name, rep, new date, time, meeting link | v2: submit |
| `sa_meeting_cancelled` | same name | first name, date, time | submit |
| `lead_welcome`, `meeting_missed` (lead *Meeting Missed*) | sent as `sa_welcome`, `sa_noshow_30m` | first name | v2: submit |
| `lead_followup`, `lead_call_attempt`, `meeting_postponed`, `meeting_warmup`, `meeting_reminder`, `meeting_held`, `objection_content`, `proposal_sent`, `hesitant_*` (4), `deal_won`, `review_request`, `lost_recontact` | `mb_<message>` | see the catalog | **drafts** — submit for approval |

- *Meeting Postponed* (`UC_5F367I`) sends `meeting_postponed`; *Meeting Missed* (`CRM_LEAD_MISSED_STATUS_IDS`,
  default `UC_JJYS0W`) sends `sa_noshow_30m`.
- The approved `welcomee` and `appointmentmissed` templates have a button to the retired booking page: never use them.
- Links in the content messages come from `CRM_CONTENT_LINKS` (`articles`, `free_product`,
  `case_study`, `offer`, `review`); a missing link skips that WhatsApp message (the email still goes).
- Meeting link: `CRM_MEETING_LINK_FIELD` (lead) / `CRM_DEAL_MEETING_LINK_FIELD` (deal), else "يرسله المستشار قبل الموعد".

*Editing a message's text* — dashboard → **WhatsApp → Message texts** (`/admin/crm/whatsapp/messages`,
`application/whatsapp_editor.py`, table `crm.whatsapp_versions`, migration `20270222`). Meta never edits an
approved template, so each saved text becomes a new template (`sa_welcome_e1`, `_e2`…) and is submitted at
once. Customers keep getting the current text until Meta approves the new one; then the newest approved
version is sent (approvals are cached for up to 10 minutes). Any older text can be restored.

*New templates and deleting* — same page (`application/whatsapp_templates.py`). A new template is a draft in
`CRM_WHATSAPP_CUSTOM_TEMPLATES` until it is sent for review: text with variables, plus an optional text
header, footer and buttons (quick replies and fixed `https` links, no variables). A tap on a quick reply is an
inbound message, so it counts as a customer reply (below) and stops that customer's follow-ups.

**Before anything is submitted** it is compared with the templates on the number and Meta's published rejection
reasons (`domain/whatsapp_review.py`, `POST …/messages/check`). A duplicate text or formatting in the header is
refused; a short text, test wording, or a part no approved template on the number has (text header, footer, reply
button) is a warning staff confirm. It cannot foresee a Commerce or Business Policy rejection. **A rejection emails
the WhatsApp account's managers: never submit test templates to the live number** (done once, 2026-12-17). A new
text asks for the category Meta gave the current template.

Deleting removes one template from the bot and Meta, for good. The server re-checks every time:

- only our templates: built-in messages, custom ones and their saved versions. The bot also carries other
  campaigns' templates; those are listed read-only and refused with 403;
- never the last approved text of a message something sends: the journeys (live, draft, and older versions
  customers are still in), custom flows, and the fixed rows behind the kill switch
  (`application/whatsapp_usage.py`). If the uses cannot be read, nothing is deleted;
- deletions are recorded in `crm.whatsapp_deletions` (migration `20270225`) *before* the call to SendPulse, so
  workers skip the template even while their 10-minute cache lists it. A deleted name is never used again.

*Submitting the drafts* — `POST /api/v1/admin/crm/whatsapp/templates/submit` with
`{"dry_run": true}` shows the exact payloads; `{"dry_run": false}` sends every missing draft to
SendPulse → Meta (names that already exist are never resubmitted). Approval takes minutes to 24 h;
`GET /api/v1/admin/crm/whatsapp/templates` shows each message as ready or the problem. Edit the
built-in wording in `domain/whatsapp_catalog.py` *before* submitting — an approved template can't be edited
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
| add a tag to a contact | delete contacts or tags |
| delete one of our templates by id | delete another campaign's template |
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
| **Inbound webhook** (`BITRIX24_WEBHOOK_URL`, and `BITRIX24_FALLBACK_WEBHOOK_URL`) | Scopes **crm, user_brief (or user), task, bizproc**. Create it under a dedicated integration user whose CRM role can **read and edit all leads, deals and contacts** (not only their own), create tasks for other users, and start business processes. The webhook acts with that user's permissions. Since 2026-12-15 the MCP and the dashboard can add, rename, reorder and delete stages and add/rename pipelines (§9.5): that needs the user to be a portal **administrator** (`crm.status.*`, `crm.category.*`). Editing the webhook's permissions in Bitrix keeps its URL; if Bitrix issues a new one, update both env vars. |
| **Outbound webhook** (`BITRIX24_OUTBOUND_TOKEN`) | Events: **ONCRMLEADADD, ONCRMLEADUPDATE, ONCRMLEADDELETE, ONCRMDEALADD, ONCRMDEALUPDATE, ONCRMDEALDELETE, ONCRMDEALMOVETOCATEGORY, ONCRMCONTACTUPDATE**. Handler: `https://api.b2b.emasteryacademy.com/api/v1/crm/webhooks/bitrix24`. Bitrix sends no event when stages or pipelines are edited: the stage tools re-sync at once and «مزامنة مع Bitrix» / the hourly sweep catch edits made in Bitrix. |

`crm_permissions` (MCP) and `GET /admin/crm/bitrix/permissions` compare what each endpoint holds with
this list and count the outbound events received in the last 7 days.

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
| Leads → *Meeting Scheduling* / *Meeting Scheduled* | Robots that change status, send booking links or meeting confirmations | Remove meeting confirmations/reminders (the journey sends them from the appointment field). Remove booking-link sending: staff schedule the meeting. |
| Leads → **Triggers** on any status | Triggers that move leads automatically (e.g. on email open, form fill) | Keep only if they don't fight the journey; document them. |
| Deals (Closing pipeline) → *Sent/Follow up* | Proposal emails or follow-up robots | Remove customer messages (journey sends proposal + follow-ups). |
| Deals → *Deal won* | Thank-you / welcome messages | Remove the customer thank-you (journey sends `deal_won`). |
| CRM → Automation → **Business processes** for Leads/Deals with *autostart* | Processes that run on create/update and send messages | Turn autostart off or delete duplicates. Keep the WhatsApp processes the journey starts (they must **not** autostart). |
| **CRM forms** (web forms) auto-reply | Auto-reply email to the person who submitted | Disable for Sales Academy forms. |
| **Open Channels** / SendPulse connector | Automatic greeting replies | Keep conversational replies; remove scheduled marketing pushes to the same leads. |
| Field-driven automation, e.g. *Send Email with Booking link?* (`UF_CRM_1776541297388`) | Robots fired by a field change | Remove for Sales Academy leads: the booking page is retired. |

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
   - Deals: the same condition, **Source description** — *does not contain* — `B2B Sales Academy`.
     Never switch a robot off for the whole *Closing pipeline*: other campaigns use it.
     Check on a converted test deal that the deal kept the lead's source description.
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

### 9.5 Managing the CRM from the MCP and the dashboard (2026-12-15)

Everything below stays inside Sales Academy scope (`SalesAcademyCrm._scoped`) and is audited.

| What | MCP tool | REST (`/admin/crm/bitrix`) | Scope |
|---|---|---|---|
| Fields of a lead/deal/contact | `crm_fields` | `GET /fields/{entity}` | crm:read |
| Edit a lead's or deal's details | `crm_update_record` | `PATCH /{entity}/{id}` | crm:write |
| Edit a deal's contact | `crm_update_contact` | `PATCH /contacts/{id}?deal_id=` | crm:write |
| Convert a lead into a deal (pipeline + stage) | `crm_convert_lead` | `POST /lead/{id}/convert` | crm:write |
| Move a deal to another pipeline | `crm_move_pipeline` | `POST /deal/{id}/pipeline` | crm:write |
| Add / rename / recolour / reorder a stage | `crm_stage_create`, `crm_stage_update` | `POST /stages`, `PATCH /stages/{kind}/{id}` | integrations:admin |
| Delete an empty stage (two steps on MCP) | `crm_stage_delete` | `DELETE /stages/{kind}/{id}` | integrations:admin |
| Add / rename a pipeline | `crm_pipeline_create`, `crm_pipeline_rename` | `POST /pipelines`, `PATCH /pipelines/{id}` | integrations:admin |
| Permission check | `crm_permissions` | `GET /permissions` | crm:read |

- Record edits use neutral names (`first_name`, `company`, `emails` …; `RECORD_FIELDS` in
  `integrations/application/ports.py`), configured custom fields, or a writable `UF_CRM_*` code.
  Status, stage, pipeline and the backend's origin fields are never set this way. A lead's row
  follows at once (`sync_lead_row`).
- Stage delete refuses the CRM's system stages, the No Answer rungs and any stage that still holds
  records. Lead statuses are shared with the other teams' campaigns.
- Contact edits in Bitrix (`ONCRMCONTACTUPDATE`) reach the lead the contact was converted from
  (`lead_sync.sync_contact`).

**Stage automations** (custom flows on a stage). A flow trigger can now be a CRM stage
(`{"on": "stage", "value": "lead:UC_X"}` or `deal:<stage id>`), and `wait_event` can wait for one. Two
new steps: `crm_move {stage}` and `crm_update {fields}` (title, comments, assignee_id,
source_description, amount). When a lead's status or a tracked deal's stage changes, sales publishes
`sales.stage_changed`; marketing starts the flows on that stage (`mirror.on_stage_changed`). The
flow's WhatsApp step is now **sent**: marketing publishes `marketing.whatsapp_requested` and sales
sends it through the journey sender (approved template, test recipients, send log, reply watch),
deduped by the flow's workflow id + step key. MCP: `stage_automations_list`,
`stage_automations_attach` (draft → `flows_publish`). Flows key on email: a lead without one
cannot start a flow.

**Custom WhatsApp templates**: `whatsapp_template_save` writes `CRM_WHATSAPP_CUSTOM_TEMPLATES`
(`{"key": {"category", "body", "params", "header", "footer", "buttons"}}`, a runtime setting); submit with
`whatsapp_submit_templates`, wait for APPROVED in `whatsapp_templates`, then use the key in a flow.
`whatsapp_template_delete` (two steps, destructive) follows the same rules as the dashboard (§7).

MCP resources: `b2b://reference/bitrix-permissions`, `b2b://reference/stages`,
`b2b://reference/stage-automations`, `b2b://reference/messages`.

### 9.6 Meetings, journeys and message texts from the MCP (2026-12-16)

"Two steps" = `dry_run: true` returns a `confirm_token`, the second call sends it back within five minutes.

| What | MCP tool | REST (`/admin`) | Scope · capability |
|---|---|---|---|
| Hosts and their Google state | `meetings_hosts` | `GET /integrations/google/accounts` | sales:read |
| Meetings; free times | `meetings_list`, `meetings_availability` | `GET /crm/meetings`, `…/availability` | sales:read |
| Schedule or change (two steps) | `meetings_schedule`, `meetings_reschedule` | `POST /crm/meetings`, `PATCH …/{id}` | sales:write |
| Cancel (two steps) | `meetings_cancel` | `POST /crm/meetings/{id}/cancel` | sales:write · destructive |
| One-time Google sign-in link for a host | `meetings_host_connect` | `POST /integrations/google/connect` | sales:write |
| Disconnect a host (two steps) | `meetings_host_disconnect` | `DELETE /integrations/google/accounts/{id}` | sales:write · destructive |
| Journeys: list, steps, history, customers, dry run | `journeys_list`, `_get`, `_versions`, `_runs`, `_simulate` | `GET /crm/journeys…`, `POST …/simulate` | sales:read |
| Edit the draft (small `ops` or a whole graph) | `journeys_edit` | `PUT /crm/journeys/{key}/draft` | sales:write |
| Older version into the draft | `journeys_restore` | `POST …/restore/{version}` | sales:write |
| Publish; on, off, reset (two steps) | `journeys_publish`, `journeys_switch` | `POST …/publish`, `…/enabled`, `…/reset` | sales:write · publish |
| WhatsApp texts | `whatsapp_messages`, `whatsapp_message_edit`, `whatsapp_message_restore` | `/crm/whatsapp/messages…` | sales:read / sales:write |

The edit operations (`set`, `insert_after`, `remove`, `link`) are in `domain/journey_edit.py`. Resource
`b2b://reference/journeys` lists step settings, operations, emails, WhatsApp keys and tags. Prompts:
`schedule-meeting`, `edit-sales-journey`.

---

## 10. Configuration

| Setting | Example / default | Purpose |
|---|---|---|
| `CRM_ENABLED` | `false` | Master switch: workflows start only when true |
| `BITRIX24_WEBHOOK_URL` | secret | Inbound webhook (REST credential) |
| `BITRIX24_OUTBOUND_TOKEN` | secret | Authenticates Bitrix → backend events |
| `BITRIX24_DOMAIN` | `crm.emasteryacademy.com` | Events from other portals are rejected |
| `CRM_INTAKE_KEY` | secret | Shared with the landing page (`X-Intake-Key`) |
| `CRM_ASSIGNEE_USER_IDS` | `16` (Hossam Anwar) | Reps that receive new leads (rotated) |
| `CRM_MANAGER_USER_ID` | — | Escalation tasks and emails |
| `CRM_DEAL_CATEGORY_ID` | `0` (default) | Sales pipeline (Closing). A deal leaving it (e.g. Won → Customer Success) ends its sales journey; other pipelines never get sales meanings in the stage map |
| `CRM_ADOPT_BITRIX_LEADS` | `true` | Adopt fallback leads born in Bitrix |
| `CRM_LEAD_MEETING_FIELD` | `UF_CRM_1762073468990` | Lead appointment time |
| `CRM_MEETING_FIELD` | `UF_CRM_691394946718C` | Deal appointment time |
| `CRM_LANDING_FORM_URL` | `https://business.sales.emasteryacademy.com/#booking` | Our request form: `{reply_url}` of marketing emails edited in the studio |
| `CRM_CONTENT_LINKS` | `{}` | `{"articles", "free_product", "case_study", "offer", "getting_started", "review"}` → URLs for WhatsApp messages (`{links.*}` in studio emails) |
| `CRM_PROPOSAL_URL_FIELD` / `CRM_LOSS_REASON_FIELD` | — | Optional deal fields |
| `SEND_PULSE_API_KEY` | secret | SendPulse API key (Settings → API → API keys); IP-restrict it to the servers |
| `CRM_SENDPULSE_BOT_ID` | `6a871cededd881baba0c51e2` | WhatsApp bot *Mastery Academy Business* |
| `CRM_WHATSAPP_ENABLED` | `true` | Kill switch for every WhatsApp step |
| `CRM_WHATSAPP_TEMPLATES` | `{}` | Optional renames: `{"deal_won": {"name": "mb_deal_won_v2"}}` (§7) |
| `CRM_WHATSAPP_CUSTOM_TEMPLATES` | `{}` | Custom templates written by `whatsapp_template_save` (§9.5) |
| `CRM_WHATSAPP_POLL_SECONDS` / `CRM_WHATSAPP_WATCH_DAYS` | `300` / `14` | Reply polling cadence and how long a contact is watched after our last send |
| `CRM_SENDPULSE_NURTURE_BOOK_ID` | — | SendPulse mailing list for the long nurture (tag only when empty) |
| `CRM_LEAD_MISSED_STATUS_IDS` | `UC_JJYS0W` | Lead statuses that mean "meeting missed" |
| `CRM_MEETING_LINK_FIELD` | — | Lead field with the online meeting link |
| `CRM_DEAL_MEETING_LINK_FIELD` | `UF_CRM_69DD1D3469819` | The same on deals; empty = the lead field's code |
| `CRM_EMAIL_VIA_BITRIX` | `true` | Only with `CRM_EMAIL_PROVIDER=bitrix`: customer emails from the rep's Bitrix mailbox (§7) |
| `CRM_EMAIL_FROM`, `CRM_EMAIL_FROM_NAME`, `CRM_EMAIL_REPLY_TO` | — | Central sender for fallback and internal emails (reply-to defaults to the rep) |
| `CRM_TEST_RECIPIENTS` | `m.gomaa@emasteryacademy.com,01023154225` | Non-production allowlist (emails and WhatsApp numbers) |
| `CRM_RECONCILE_INTERVAL_SECONDS` | `300` | Reconciler cadence |
| `CRM_DATABASE_URL` | empty | Move the `crm` schema to its own database |
| `TEMPORAL_CRM_TASK_QUEUE` | `mastery-b2b-sales` | Worker queue |
| `CRM_BITRIX_MODE` | `live` | `simulate` = Bitrix simulator (§0), refused in production |
| `CRM_MATRIX_ONLY` | `true` | Customer messages exactly per the automation matrix |
| `CRM_EMAIL_PROVIDER` | `sendpulse` | `sendpulse` (SMTP API, Resend fallback) / `bitrix` (rep mailbox) / `resend` |
| `CRM_JOURNEY_FLOWS_ENABLED` | `true` | Kill switch for the editable journeys (off = the fixed sequences) |
| `GOOGLE_MEET_ENABLED` | `true` | Kill switch for Google Meet scheduling |
| `MEETING_PROVIDER` | `google` | `google` / `simulator` (refused in production) |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_TOKEN_KEY` | secret | OAuth client, and the Fernet key that encrypts host tokens |
| `GOOGLE_WORKSPACE_DOMAIN` | `emasteryacademy.com` | Only accounts of this domain may host |
| `CRM_MEETING_FALLBACK_HOST_ID` | `16` | Host when the rep has not connected Google |
| `CRM_MEETING_DURATION_MINUTES` | `30` | Meeting end = start + this (attended / no-show timing) |
| `CRM_TIME_SCALE` | `1` | Non-production: divide every delay (1440 = a day per minute) |
| `CRM_TAGS_FIELD` | `UF_CRM_SA_TAGS` | Bitrix lead/deal field for SA-* tags |
| `CRM_WHATSAPP_BOOKED_IMAGE_URL` | — | Image for a template with an image header (none of the built-in ones now) |
| `CRM_EMAIL_ASSETS_BASE_URL` | `https://business.sales.emasteryacademy.com/email` | Public folder with the email images (demo1 `public/email`) |
| `CRM_PARTNER_LOGO_FIELD` | — | Deal field with the customer's logo URL (welcome-partner email) |
| `BITRIX24_FALLBACK_WEBHOOK_URL` | secret | Bitrix24 app proxy used when the webhook refuses (§0c) |
| `BITRIX24_FAILOVER_COOLDOWN_SECONDS` | `300` | How long a refusing endpoint is skipped |
| `CRM_USERS` | Ebrahim (14), Hossam Anwar (16) | Rep name/email when `user.get` is not allowed |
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
8. Set `CRM_MEETING_LINK_FIELD`, `CRM_EMAIL_FROM`, `CRM_PROPOSAL_URL_FIELD`,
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
| domain | `automation_matrix.py` (track 1 rows, sequences A–D, tags), `signals.py` (rep tasks for marketing's signals), `models.py` (semantic stages, Bitrix field mapping), `policies.py` (KSA business calendar, follow-up schedules), `whatsapp_catalog.py` (message → template + variables, Arabic drafts) |
| application | `services.py` (intake, CRM event routing, reconciler, stage sync + ensure), `crm.py` (helpers over the neutral `CrmProvider`), `forms.py`, `signals.py` + `subscribers.py` (marketing's events), `whatsapp.py` (reply poller), `ports.py` |
| infrastructure | `repositories.py` (raw T-SQL), `database.py`, `temporal.py`. Vendors are in `integrations/` (Bitrix, SendPulse, ActiveCampaign); email rendering and sending are in `messaging/` (`b2b_emails.py`, `b2b_email.py`) |
| workflows | `lead_workflow.py`, `deal_workflow.py`, `sequence_workflow.py` (track 2, A–D), `nurture_workflow.py`, `webinar_workflow.py`, `activities.py` (all I/O, every side effect guarded; `crm_sequence_gate`; publishes `sales.milestone`) |
| presentation | `router.py` (intake, CRM webhook, forms), `admin_router.py` (incl. `POST /marketing/snapshot`), `sim_router.py` |
| landing page | `b2b_sales_academy/demo1/functions/_lib/leads.ts`, `src/lib/attribution.ts` |

Tests: `tests/unit/sales/` — business calendar, field mapping, Bitrix client retries, webhook
parsing and token checks, intake validation, every email template, routing/adoption rules, and
both journeys on Temporal's time-skipping server (follow-ups, cancellation on contact, meeting
confirm/reschedule/reminders, conversion, proposal follow-ups, won/lost, WhatsApp replies stopping
chasers); `test_matrix_journeys.py` — the matrix against the script, each sequence end to end
and every stop rule, the throttle and the nurture handover; `test_replay.py` — v1 histories still
replay; `test_whatsapp.py` — SendPulse allowlist and no-retry sends, phone formats, template
variables and buttons, draft validity, reply poller, idempotent stage creation.
