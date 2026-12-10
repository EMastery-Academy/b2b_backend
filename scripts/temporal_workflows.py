"""List or terminate Temporal workflows by visibility query (cutover tool, SEPARATION.md phase 5).

    python scripts/temporal_workflows.py 'TaskQueue="mastery-b2c-crm" AND ExecutionStatus="Running"'
    python scripts/temporal_workflows.py '<query>' --terminate --reason cutover            # dry run
    python scripts/temporal_workflows.py '<query>' --terminate --reason cutover --apply

Uses this backend's Temporal settings (namespace shared with B2C). Always filter on a task
queue: both backends use the same workflow ids.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter

from app.modules.temporal.infrastructure.client import connect_temporal_client


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("query")
    parser.add_argument("--terminate", action="store_true")
    parser.add_argument("--reason", default="cutover")
    parser.add_argument("--apply", action="store_true", help="Terminate (default: dry run)")
    args = parser.parse_args()
    if "TaskQueue" not in args.query:
        raise SystemExit("Refusing a query without TaskQueue: both backends share workflow ids.")

    client = await connect_temporal_client()
    found = [wf async for wf in client.list_workflows(args.query)]
    by_type = Counter(wf.workflow_type for wf in found)
    print(f"{len(found)} workflow(s) match {args.query}")
    for name, count in by_type.most_common():
        print(f"  {name}: {count}")
    if not args.terminate:
        return
    if not args.apply:
        print("Dry run: add --apply to terminate them.")
        return
    failed = 0
    for wf in found:
        try:
            await client.get_workflow_handle(wf.id, run_id=wf.run_id).terminate(reason=args.reason)
        except Exception as error:  # noqa: BLE001 - report and continue (already closed, …)
            failed += 1
            print(f"  could not terminate {wf.id}: {error}")
    print(f"Terminated {len(found) - failed}, failed {failed}.")


if __name__ == "__main__":
    asyncio.run(main())
