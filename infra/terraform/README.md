# B2B server (Terraform)

Provisions the machine the B2B backend runs on (`SEPARATION.md`, phase 1). Ansible (`../ansible`, phase 2) installs everything on it.

| Resource | What |
|---|---|
| `hcloud_server.b2b` | `mastery-b2b-1`, `cpx22` (2 vCPU / 4 GB / 80 GB / 20 TB), `ubuntu-26.04`, **Helsinki (hel1)**, public IPv4 + IPv6, SSH key `hetzner_lab` |
| `hcloud_volume.data` | 30 GB ext4, attached without automount; Ansible mounts it at `/mnt/b2b-data` (SQL Server data, local backups) |
| `hcloud_firewall.b2b` | inbound 22 (`ssh_source_ips`), 80, 443, ICMP. 1433 is never open |

The server and the volume have `prevent_destroy`: once Ansible has run, they hold the B2B database. To replace or destroy one, take a fresh backup to R2, then remove that line on purpose.

It is **not on B2C's private network**: that network is in the US zone, and Hetzner networks don't span zones. B2C's Nginx forwards the compatibility routes to `https://api.b2b.emasteryacademy.com` over the internet.

State is remote and separate from B2C's (`newwebsitebackend/infrastructure/hetzner/terraform`, local state), so a plan here can't touch the B2C nodes, the load balancer or the network.

## Usage

```bash
cd b2b_backend/infra/terraform

# Same Hetzner project and token as B2C.
set -a; . ../../../../newwebsitebackend/infrastructure/hetzner/.env; set +a
export HCLOUD_TOKEN="$HETZNER_API_KEY"

# State: R2 bucket mastery-b2b-tfstate (company Cloudflare account). backend.hcl is
# git-ignored; recreate it from backend.hcl.example (option B) if missing.
# R2 API token (Object Read & Write, this bucket only) in .env.r2 (git-ignored):
#   AWS_ACCESS_KEY_ID=…  AWS_SECRET_ACCESS_KEY=…
set -a; . ./.env.r2; set +a
terraform init -backend-config=backend.hcl
terraform plan -out=tfplan            # expect: 4 to add (firewall, server, volume, attachment)
terraform apply tfplan

terraform output -raw ansible_inventory > ../ansible/inventory.ini
terraform output public_ipv4
```

Then:

1. **DNS:** add an A record `api.b2b.emasteryacademy.com` → `public_ipv4` with TTL 300, and optionally an AAAA record → `public_ipv6`. This is manual: the zone isn't managed by Terraform.
2. Check: `dig +short api.b2b.emasteryacademy.com` returns the IP.
3. Continue with phase 2 (Ansible).

## Notes

- Cost (2026-12-10): CPX22 $19.49/mo in hel1 (the only location at that price; not sold in ash), plus the volume at about €0.05/GB/month.
- Memory is tight on 4 GB: Ansible caps SQL Server Express at 1.5 GB, runs the API on 1 uvicorn worker and adds 2 GB swap. If it swaps under load, resize to a larger type in place.
- `ssh_source_ips` defaults to anywhere, like the B2C nodes (key-only login, hardened by Ansible). Narrow it when the operator and CI ranges are fixed.
- Changing `server_type` is an in-place resize with `keep_disk`, so it's a short outage. Schedule it.
- Rollback before Ansible has run: remove the two `prevent_destroy` lines, then `terraform destroy`.
