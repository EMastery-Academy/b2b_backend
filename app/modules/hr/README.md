# HR module (boundary only)

**Status:** planned. Ports and event names are fixed here so sales/marketing can publish the facts
HR will need; no tables, endpoints or workflows exist yet.

Two sub-domains, both owned by this module:

| Sub-domain | What it covers | Port |
|---|---|---|
| Client workforce | The companies we sell to: client accounts, employees/seats, training-needs analysis (TNA), competency matrices, Qiwa disclosure, team progress | `ClientAccountPort`, `WorkforcePort` |
| Internal HR | Mastery's own team: sales reps, assignment pools, targets, commissions, onboarding; an HR provider (Jisr, Bayzat, Frappe HR…) behind an adapter | `InternalHrPort` |

## Events it will consume (`subscriptions.py`)

| Event | Reaction |
|---|---|
| `sales.deal_won` | create/activate the client account and its seat allocation |
| `sales.deal_lost` | nothing yet (kept for churn analytics) |

Until the module is built, `SUBSCRIPTIONS` is empty, so the outbox queues nothing for it.
