#!/usr/bin/env python3
"""Write /opt/mastery-b2b/.env on the server from the running B2C API container's environment.

Runs ON the node (python3, docker). Keeps only names b2b_backend reads (accepted.txt, generated
from app.core.config.Settings), points the database at mastery_b2b, keeps journeys off until the
cutover, and generates b2b's own signing secrets once (kept on re-runs). Prints names, never values.

    python3 make_env.py accepted.txt /opt/mastery-b2b/.env [--b2c-container fastapi_backend]
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
from pathlib import Path
from urllib.parse import quote_plus

# Never inherited from B2C: b2b's own values or settings that must differ.
OWN = {"DATABASE_NAME", "REDIS_URL", "IDENTITY_JWT_SECRET", "IDENTITY_DEV_TOKEN", "BEHAVIOR_AUDIT_SECRET",
       "CRM_ENABLED", "LEGACY_DATABASE_URL", "TRUSTED_PROXY_IPS", "WEB_CONCURRENCY", "APP_NAME", "APP_VERSION",
       "WORKER_MODULES", "TEMPORAL_METRICS_PORT", "OTEL_SERVICE_NAME", "OTEL_ENABLED"}
KEEP_ON_RERUN = ("IDENTITY_JWT_SECRET", "BEHAVIOR_AUDIT_SECRET", "CRM_ENABLED")


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                out[key] = value
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("accepted")
    parser.add_argument("target")
    parser.add_argument("--b2c-container", default="fastapi_backend")
    args = parser.parse_args()

    accepted = {line.strip() for line in Path(args.accepted).read_text().splitlines() if line.strip()}
    raw = json.loads(subprocess.check_output(["docker", "inspect", args.b2c_container, "--format", "{{json .Config.Env}}"]))
    b2c = dict(item.split("=", 1) for item in raw if "=" in item)
    previous = read_env(Path(args.target))

    env = {k: v for k, v in b2c.items() if k in accepted and k not in OWN}
    env["ENVIRONMENT"] = "production"
    env["APP_NAME"] = "mastery-b2b-backend"
    env["DATABASE_NAME"] = "mastery_b2b"
    env["CRM_ENABLED"] = "false"  # journeys start at the cutover window (CUTOVER.md step 4)
    env["IDENTITY_DEV_TOKEN"] = ""
    env["TRUSTED_PROXY_IPS"] = "10.20.0.0/16,172.16.0.0/12"
    env["LOG_JSON"] = "true"
    env["OTEL_SERVICE_NAME"] = "mastery-b2b-backend"
    # B2C's collector (alloy) sits on B2C's compose network; off until b2b joins it.
    env["OTEL_ENABLED"] = "false"
    # The B2B library reads the LMS mirror (`legacy` schema) in B2C's database, read-only.
    params = "driver=ODBC+Driver+18+for+SQL+Server&Encrypt={}&TrustServerCertificate={}".format(
        "yes" if b2c.get("DATABASE_ENCRYPT", "yes").lower() in {"yes", "true", "1", "mandatory"} else "no",
        "yes" if b2c.get("DATABASE_TRUST_SERVER_CERTIFICATE", "no").lower() in {"yes", "true", "1"} else "no",
    )
    env["LEGACY_DATABASE_URL"] = "mssql+aioodbc://{}:{}@{}:{}/{}?{}".format(
        quote_plus(b2c["DATABASE_USERNAME"]), quote_plus(b2c["DATABASE_PASSWORD"]), b2c["DATABASE_HOST"],
        b2c.get("DATABASE_PORT", "1433"), b2c.get("DATABASE_NAME", "mastery_b2c"), params,
    )
    for key in KEEP_ON_RERUN:
        if previous.get(key):
            env[key] = previous[key]
    env.setdefault("IDENTITY_JWT_SECRET", secrets.token_urlsafe(48))
    env.setdefault("BEHAVIOR_AUDIT_SECRET", secrets.token_urlsafe(48))

    target = Path(args.target)
    target.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"{k}={v}\n" for k, v in sorted(env.items()))
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(body)
    print(f"wrote {target}: {len(env)} settings")
    print("names:", " ".join(sorted(env)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
