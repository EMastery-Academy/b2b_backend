terraform {
  required_version = ">= 1.9"

  required_providers {
    hcloud = {
      source  = "hetznercloud/hcloud"
      version = "~> 1.70.0"
    }
  }

  # Remote state, kept apart from B2C's Hetzner state so this plan can never
  # touch B2C resources. Partial configuration: the bucket, key and endpoint
  # come from a backend file at init time (see README.md):
  #   terraform init -backend-config=backend.hcl
  backend "s3" {}
}

# The token comes from HCLOUD_TOKEN (same Hetzner project as B2C).
provider "hcloud" {}
