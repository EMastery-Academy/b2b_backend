from typing import Any

from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.runtime import Runtime

from app.core.config import Settings, get_settings
from app.core.telemetry import temporal_interceptors
from app.modules.temporal.domain.models import TemporalSignal, TemporalWorkflowStart


class TemporalConfigurationError(RuntimeError):
    """Raised when Temporal is requested without complete connection settings."""


def require_temporal_settings(settings: Settings) -> tuple[str, str, str | None]:
    """Endpoint, namespace and API key. The key is optional only without TLS, i.e. for the
    local ``temporal server start-dev`` (docker-compose); Temporal Cloud always needs it."""
    if not settings.temporal_endpoint:
        raise TemporalConfigurationError("TEMPORAL_ENDPOINT is required")
    if not settings.temporal_namespace:
        raise TemporalConfigurationError("TEMPORAL_NAMESPACE is required")
    if not settings.temporal_api_key and settings.temporal_tls:
        raise TemporalConfigurationError("TEMPORAL_API_KEY is required when TEMPORAL_TLS is on")
    return (
        settings.temporal_endpoint,
        settings.temporal_namespace,
        settings.temporal_api_key,
    )


async def connect_temporal_client(
    settings: Settings | None = None, *, runtime: Runtime | None = None
) -> Client:
    resolved = settings or get_settings()
    endpoint, namespace, api_key = require_temporal_settings(resolved)
    options: dict[str, Any] = {}
    if runtime is not None:
        options["runtime"] = runtime
    # Client interceptors also apply to workers built on this client, so one trace spans
    # API request -> workflow start -> workflow -> activities (across hosts).
    return await Client.connect(
        endpoint,
        namespace=namespace,
        api_key=api_key,
        tls=resolved.temporal_tls,
        interceptors=temporal_interceptors(),
        **options,
    )


class TemporalClientAdapter:
    def __init__(self, client: Client) -> None:
        self._client = client

    async def start_workflow(self, command: TemporalWorkflowStart) -> str:
        id_reuse_policy = _workflow_id_reuse_policy(command.id_reuse_policy)
        options = {}
        if id_reuse_policy is not None:
            options["id_reuse_policy"] = id_reuse_policy
        handle = await self._client.start_workflow(
            command.workflow,
            args=command.args,
            id=command.workflow_id,
            task_queue=command.task_queue,
            **options,
        )
        return handle.id

    async def signal_workflow(self, command: TemporalSignal) -> None:
        handle = self._client.get_workflow_handle(command.workflow_id)
        await handle.signal(command.signal_name, args=command.args)

    async def execute_workflow(self, command: TemporalWorkflowStart) -> Any:
        id_reuse_policy = _workflow_id_reuse_policy(command.id_reuse_policy)
        options = {}
        if id_reuse_policy is not None:
            options["id_reuse_policy"] = id_reuse_policy
        return await self._client.execute_workflow(
            command.workflow,
            args=command.args,
            id=command.workflow_id,
            task_queue=command.task_queue,
            **options,
        )


def _workflow_id_reuse_policy(value: str | None) -> WorkflowIDReusePolicy | None:
    if value is None:
        return None
    policies = {
        "allow_duplicate": WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        "allow_duplicate_failed_only": WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
        "reject_duplicate": WorkflowIDReusePolicy.REJECT_DUPLICATE,
        "terminate_if_running": WorkflowIDReusePolicy.TERMINATE_IF_RUNNING,
    }
    return policies[value]
