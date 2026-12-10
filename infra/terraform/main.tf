# One server for the whole B2B backend: Nginx + Let's Encrypt, API, Temporal
# worker, Redis and SQL Server Express (data on a separate volume). It runs in
# Helsinki, so it is not on B2C's (US-only) private network: the B2C nodes'
# Nginx forwards the compatibility routes (/api/v1/crm/, /api/v1/b2b/,
# /api/v1/admin/crm/, /_b2b/) to https://api.b2b.emasteryacademy.com.
# Everything on the server is installed by Ansible (../ansible); see
# ../../SEPARATION.md, phases 1 and 2.

data "hcloud_ssh_key" "deploy" {
  name = var.ssh_key_name
}

# All traffic is public: users, webhooks and B2C's compatibility routes arrive
# on 443. SQL Server (1433) is never exposed.
resource "hcloud_firewall" "b2b" {
  name   = "${var.server_name}-fw"
  labels = var.labels

  rule {
    description = "SSH (Ansible, CI)"
    direction   = "in"
    protocol    = "tcp"
    port        = "22"
    source_ips  = var.ssh_source_ips
  }

  rule {
    description = "HTTP (Let's Encrypt challenge, redirect to HTTPS)"
    direction   = "in"
    protocol    = "tcp"
    port        = "80"
    source_ips  = ["0.0.0.0/0", "::/0"]
  }

  rule {
    description = "HTTPS (api.b2b.emasteryacademy.com)"
    direction   = "in"
    protocol    = "tcp"
    port        = "443"
    source_ips  = ["0.0.0.0/0", "::/0"]
  }

  rule {
    description = "ICMP"
    direction   = "in"
    protocol    = "icmp"
    source_ips  = ["0.0.0.0/0", "::/0"]
  }
}

resource "hcloud_server" "b2b" {
  name        = var.server_name
  image       = var.image
  server_type = var.server_type
  location    = var.location
  # Resize without growing the disk, so the type can be downgraded again.
  keep_disk = true

  ssh_keys     = [data.hcloud_ssh_key.deploy.id]
  firewall_ids = [hcloud_firewall.b2b.id]

  public_net {
    ipv4_enabled = true
    ipv6_enabled = true
  }

  labels = merge(var.labels, { role = "b2b" })

  lifecycle {
    ignore_changes = [user_data, image]
    # Holds the B2B database once Ansible has run. Remove this line on purpose
    # (after a fresh backup in R2) to replace or destroy the server.
    prevent_destroy = true
  }
}

# SQL Server data and local .bak files. Formatted here; Ansible mounts it by
# its stable device path at /mnt/b2b-data. Survives a server rebuild.
resource "hcloud_volume" "data" {
  name     = "${var.server_name}-data"
  size     = var.data_volume_size
  location = var.location
  format   = "ext4"
  labels   = merge(var.labels, { role = "b2b-data" })

  lifecycle {
    prevent_destroy = true
  }
}

resource "hcloud_volume_attachment" "data" {
  volume_id = hcloud_volume.data.id
  server_id = hcloud_server.b2b.id
  # Ansible owns the mount (fstab by device path), not Hetzner's automount.
  automount = false
}
