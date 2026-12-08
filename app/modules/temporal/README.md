# Temporal Module

Shared integration layer between application modules and Temporal Cloud. It owns connection setup, a small workflow-command service, and the worker factory/runtime that every module-owned worker reuses. Business workflow code stays in the owning module.

**Status:** Core

## Responsibilities

- Configure and open the Temporal Cloud client (endpoint, namespace, API key, TLS).
- Define transport-neutral workflow command objects (`TemporalWorkflowStart`, `TemporalSignal`, `TemporalRetryPolicyConfig`).
- Expose `TemporalClientPort` for dependency inversion and `DurableWorkflowService` for start/signal/execute.
- Provide `TemporalClientAdapter` (SDK adapter), `build_worker`, `WorkerSpec`, and the shared runtime: `run_temporal_workers` runs many specs (one `Worker` per task queue) on one client in one process — used by the unified worker `python -m app.worker` — and `run_temporal_worker` is the single-queue wrapper.
- Graceful shutdown on SIGTERM/SIGINT (`WORKER_GRACEFUL_SHUTDOWN_SECONDS`); if any worker or background loop fails, the rest are cancelled and the process exits so ECS restarts it.
- Fail fast when a worker entry point registers no workflows or activities (`TemporalWorkerConfigurationError`).

It does not define HTTP endpoints or own application tables.

## Layers

| Layer | Files | Contents |
| --- | --- | --- |
| domain | `domain/models.py` | `TemporalWorkflowStart:7`, `TemporalSignal:16`, `TemporalRetryPolicyConfig:23` |
| application | `application/ports.py:6` | `TemporalClientPort` (`start_workflow`, `signal_workflow`, `execute_workflow`) |
| application | `application/services.py:7` | `DurableWorkflowService` |
| infrastructure | `infrastructure/client.py:28` | `connect_temporal_client`, `require_temporal_settings:14`, `TemporalClientAdapter:39` |
| infrastructure | `infrastructure/worker.py:8` | `build_worker` |
| infrastructure | `infrastructure/runtime.py` | `WorkerSpec`, `run_temporal_workers` (one client, many queues + background loops), `run_temporal_worker` |
| presentation | — | None |

## Owned Data

None. The module defines no SQLModel tables and registers nothing in `app/db/models.py`.

## External Dependencies

- Temporal Cloud (the `temporalio` SDK), configured by `TEMPORAL_ENDPOINT`, `TEMPORAL_NAMESPACE`, `TEMPORAL_API_KEY`, `TEMPORAL_TLS`.
- `app.core.config.settings` for connection and per-worker task-queue names.

## HTTP API

None. The module exposes no router.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| None | — | — | No HTTP routes |

## Depends On (modules this module uses)

| Module | Why | file:line |
| --- | --- | --- |
| None | Shared leaf integration layer; it depends only on `app.core` | — |

## Depended On By (modules that use this module)

| Module | Why | file:line |
| --- | --- | --- |
| payments | Starts/signals `PaymentWorkflow` through `DurableWorkflowService`; runs its worker via `run_temporal_worker` | `app/modules/payments/infrastructure/temporal.py:9`, `app/modules/payments/worker.py:22` |
| fulfillment | Runs the active fulfillment worker via `run_temporal_worker` | `app/modules/fulfillment/worker.py:15` |
| notifications | Starts invoice/greeting workflows through `DurableWorkflowService`; runs its worker via `run_temporal_worker` | `app/modules/notifications/infrastructure/temporal.py:18`, `app/modules/notifications/worker.py:24` |
| subscriptions | Scaffold worker calls `run_temporal_worker` with empty registrations | `app/modules/subscriptions/worker.py:15` |

## Data Flow / Workflows

Checkout starts `PaymentWorkflow` after the Stripe Checkout Session is saved. Its stable workflow ID is `payment-intent-{payment_intent_id}` and its queue is `TEMPORAL_PAYMENT_TASK_QUEUE` (default `mastery-b2c-payments`). The API starts the workflow; the unified worker process (`app/worker.py`) polls the queue alongside every other module's queue.

```mermaid
sequenceDiagram
    participant API as FastAPI
    participant T as Temporal Cloud
    participant W as Payment Worker
    participant DB as SQL Server
    participant S as Stripe

    API->>T: Start PaymentWorkflow(payment_intent_id)
    W->>T: Poll mastery-b2c-payments
    T-->>W: Run workflow task
    W->>DB: Activity: load payment state
    W->>T: Wait for webhook signal (up to 30 min)
    API->>DB: Verify and persist webhook in inbox
    API->>T: Signal webhook ID
    T-->>W: Resume workflow
    W->>DB: Read Stripe Checkout Session ID
    W->>S: Retrieve authoritative Checkout Session
    W->>DB: Apply payment/order/event/inbox updates atomically
    W-->>T: Complete with normalized payment result
```

`PaymentWorkflow` uses the patch marker `payment-webhook-batch-v1` to keep histories replayable. Preserve workflow determinism when editing workflow code: use Temporal patch/version markers for command or control-flow changes and keep side effects inside activities.

## Configuration / Notes

- Required settings: `TEMPORAL_ENDPOINT`, `TEMPORAL_NAMESPACE`, `TEMPORAL_API_KEY`, `TEMPORAL_TLS`.
- Per-worker task queues: `TEMPORAL_PAYMENT_TASK_QUEUE`, `TEMPORAL_SUBSCRIPTIONS_TASK_QUEUE`, `TEMPORAL_NOTIFICATIONS_TASK_QUEUE`, `TEMPORAL_FULFILLMENT_TASK_QUEUE` (registered in `app/core/config.py:184-188`).
- Worker entry points are module-owned `worker.py` files run with `python -m`; the Docker image never hard-codes a worker script. Docker Compose selects the entry point per container.

| Worker | Entry point | Task queue setting | Default queue | State |
| --- | --- | --- | --- | --- |
| Payments | `app.modules.payments.worker` | `TEMPORAL_PAYMENT_TASK_QUEUE` | `mastery-b2c-payments` | Active |
| Notifications | `app.modules.notifications.worker` | `TEMPORAL_NOTIFICATIONS_TASK_QUEUE` | `mastery-b2c-notifications` | Active |
| Fulfillment | `app.modules.fulfillment.worker` | `TEMPORAL_FULFILLMENT_TASK_QUEUE` | `mastery-b2c-fulfillments` | Active |
| Subscriptions | `app.modules.subscriptions.worker` | `TEMPORAL_SUBSCRIPTIONS_TASK_QUEUE` | `mastery-b2c-subscriptions` | Scaffold (no registrations; fails fast) |

- The fulfillment and notification workers now register real workflows/activities (see their module READMEs); only the subscriptions worker is still a scaffold.
- Adding a worker: define workflows/activities in the owning module, add `worker.py` calling `run_temporal_worker(...)`, add a compose service running `python -m app.modules.<module>.worker`, and add it to `worker_services` in `ansible/deploy.yml`.

### Isolate task queues per environment (important)

Two worker fleets that share a namespace **and** a task-queue name are a single
pool: Temporal may dispatch an activity to a stale worker in the other fleet,
which then runs old code. Symptoms are instant, `nonRetryable` failures whose
stack trace points at an older `.../activities.py` line than the code you just
built — e.g. a remote EC2 fleet (Ansible `hostname: payment-worker`) stealing
your local checkout's `load_payment_workflow_state`.

Rules:

- Give every environment distinct queue names, e.g. local dev sets
  `TEMPORAL_*_TASK_QUEUE=mastery-b2c-*-dev` (the local `.env` uses `-local`).
  Production keeps the base names.
- The API and **all** local workers must read the same suffixes, or a workflow
  will be started on a queue no worker polls.
- Alternatively use a separate Temporal namespace per environment.
- After changing queues, recreate the API and workers together; old executions
  stay on the old queue and will not resume.

- Application services must depend on `TemporalClientPort`/`DurableWorkflowService`, not the concrete SDK client. Use stable workflow IDs, idempotent activities, explicit retry/timeout policies, and DB uniqueness constraints for retried effects.
