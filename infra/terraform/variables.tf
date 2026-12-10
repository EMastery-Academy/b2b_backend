variable "location" {
  description = <<-EOT
    Hetzner location. hel1 = Helsinki: the only location selling CPX22 at $19.49/mo (2026-12-10;
    fsn1/nbg1 $22.99, not sold in ash). EU, closer to the Saudi/Egypt audience than Ashburn. It
    can't join B2C's US-only private network, so B2C reaches this server over public HTTPS.
  EOT
  type        = string
  default     = "hel1"
}

variable "server_name" {
  type    = string
  default = "mastery-b2b-1"
}

variable "server_type" {
  description = <<-EOT
    CPX22 = 2 vCPU / 4 GB / 80 GB / 20 TB ($19.49/mo in hel1, 2026-12-10). Memory is tight, so
    Ansible caps SQL Server Express at 1.5 GB, runs the API with 1 uvicorn worker and adds 2 GB
    swap. A type change is an in-place resize (power off, resize, power on).
  EOT
  type        = string
  default     = "cpx22"
}

variable "image" {
  description = "Same image as the B2C nodes, so Ansible roles copied from B2C apply unchanged."
  type        = string
  default     = "ubuntu-26.04"
}

variable "ssh_key_name" {
  description = "Existing Hetzner SSH key (the one B2C's nodes use; private key ~/.ssh/hetzner_lab)."
  type        = string
  default     = "mohamedgomaa@Mohameds-MacBook-Air.local"
}

variable "data_volume_size" {
  description = "GB for SQL Server data and local backup files, mounted at /mnt/b2b-data by Ansible."
  type        = number
  default     = 30
}

variable "ssh_source_ips" {
  description = <<-EOT
    Sources allowed to reach SSH (22). Ansible and CI connect here. Defaults to anywhere, like the
    B2C nodes (key-only login, hardened by Ansible); narrow it to operator and CI ranges when known.
  EOT
  type        = list(string)
  default     = ["0.0.0.0/0", "::/0"]
}

variable "labels" {
  type = map(string)
  default = {
    project = "mastery"
    env     = "prod"
    app     = "b2b"
  }
}
