# Marketing — ActiveCampaign mirror, segmentation, intent and the backend automations

Marketing knows contacts, not deals. It hears about the sales journeys only through outbox
events, and it asks sales for a rep's attention the same way. It never imports sales code and
never reads sales tables (`tests/unit/test_module_boundaries.py`).

## Events

| Event | Publisher | Subscriber | What happens |
| --- | --- | --- | --- |
| `sales.milestone` | sales tag step, `marketing_event` step (`deal_lost`), duplicate check (`flag:duplicate`) | `application/mirror.py:on_sales_milestone` | 1. links the contact to its lead + CRM ids (always); 2. automations: tags, A01 routing, intent, A05 invitee (raises → outbox retry, idempotent); 3. ActiveCampaign tags, fields, custom event, invitee contact (best effort, never retried) |
| `sales.form_submitted` | landing forms (`FormNotifier.publish_marketing`) | `mirror.on_form_submitted` | AC contact: base tags, `form:<key>`, list, `lead_created` |
| `sales.contact_snapshot` | `POST /admin/crm/marketing/snapshot` (sales admin, after the cutover copy) | `mirror.on_contact_snapshot` | links every lead's contact and keeps old unsubscribes; no AC, no automations |
| `marketing.sales_signal` | AC webhook, intent alert (50 points), automation rows A06/A08 | sales `on_sales_signal` | a CRM task for the lead's rep, once per signal, lead and day |
| `marketing.unsubscribed` | `POST /crm/unsubscribe` | sales `on_unsubscribed` | `SA-Unsubscribed` on the sales tags: journeys stop marketing emails and WhatsApp |

The `sales.milestone` payload is a snapshot. It carries the tag or event and flags, the lead id,
the entity, the CRM ids, email, phone, name, company, the rep's name, the deal value, currency
and loss reason, the meeting time, and the `crm.leads` row as JSON. The full list is in the
`mirror.py` docstring. Keys: `milestone:lead:<id>:<tag>` (one per lead and tag, whichever journey
tags first), `milestone:<workflow>:<step>` for events, `milestone:duplicate:<entity>:<id>`.

## What lives here

- `domain/`: `events.py` (lifecycle events, AC tags/fields, the SA-* tag names, signal keys),
  `automations.py` (A01–A10 rows), `intent.py` (points, window, alert), `segmentation.py`, `unsubscribe.py`.
- `application/`: `mirror.py` (the subscribers), `automations.py` (start + intent), `visitors.py`
  (known visitor / topic pages), `signals.py` (publishing to sales, AC webhook body parsing).
- `workflows/`: `MarketingAutomationWorkflow` on queue `TEMPORAL_MARKETING_TASK_QUEUE`
  (`mastery-b2b-marketing`). Activity names kept from B2C (`crm_step`, `crm_marketing_gate`,
  `crm_marketing_run`, `crm_start_marketing`). The gate decides "lead closed" through the neutral
  CRM port (deal or lead in the `lost` stage group, or deleted), using the CRM ids from the
  milestones, with no sales stage map. Emails go through `messaging/application/b2b_email.py`.
- `presentation/`: `/crm/visitors`, `/crm/webhooks/activecampaign/{signal}`, `/crm/unsubscribe`,
  `/crm/r` (paths unchanged), admin `/admin/crm/activecampaign/*` and `/admin/crm/marketing/*`
  (scopes `marketing:read` / `marketing:write`).
- `public.py`: the only thing sales imports (segment, `with_utm`, link builders, email ownership).
- Worker module `marketing` (`python -m app.worker --modules marketing`): the workflow plus the
  loop that retries automation starts that failed.

Tables stay in the `crm` schema (`crm.marketing_contacts`, `_signals`, `_runs`, `_templates`,
and `crm.workflow_steps` rows of `crm-mkt-*` runs) until the cutover copies them. Moving them to
a `marketing` schema is a later migration.

## Cutover note

Marketing knows a lead only from events. After copying the B2C rows, call
`POST /api/v1/admin/crm/marketing/snapshot` once. It links every existing lead's contact
(known-visitor detection, the closed-lead gate) and copies old `SA-Unsubscribed` tags onto the
marketing contacts. Until then, the automations would not see those unsubscribes.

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
| Finished assessment | same, `lead_created: false` | base tags + `form:sales-assessment`, `assessment:<slug>`, `assessment-level:<level>`, + list `ACTIVECAMPAIGN_B2B_ASSESSMENT_LIST_ID`; no `evt:*` tag |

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
or a deal (welcome, confirmations, reminders, proposal chasers, won welcome,
WhatsApp, rep tasks). ActiveCampaign owns **marketing** (solution overview, case studies, long
nurture, lost-deal reactivation, engagement, win-back). Build guide for the AC side:
`b2b_sales_academy/activecampaign-automations.md`. Code: `domain/events.py`.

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
  `MarketingAutomations.record` (`application/automations.py`) starts what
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
