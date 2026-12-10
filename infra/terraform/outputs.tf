output "public_ipv4" {
  description = "A record target for api.b2b.emasteryacademy.com."
  value       = hcloud_server.b2b.ipv4_address
}

output "public_ipv6" {
  description = "Optional AAAA record target."
  value       = hcloud_server.b2b.ipv6_address
}

output "data_volume_device" {
  description = "Stable device path of the data volume (Ansible mounts it at /mnt/b2b-data)."
  value       = hcloud_volume.data.linux_device
}

output "ansible_inventory" {
  description = "Body of ../ansible/inventory.ini."
  value = join("\n", [
    "[b2b]",
    format(
      "%s ansible_host=%s data_volume_device=%s",
      hcloud_server.b2b.name,
      hcloud_server.b2b.ipv4_address,
      hcloud_volume.data.linux_device,
    ),
    "",
    "[b2b:vars]",
    "ansible_user=root",
    "ansible_ssh_private_key_file=~/.ssh/hetzner_lab",
    "",
  ])
}
