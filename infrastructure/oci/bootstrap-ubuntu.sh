#!/usr/bin/env bash
set -Eeuo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with sudo: sudo bash infrastructure/oci/bootstrap-ubuntu.sh" >&2
  exit 1
fi

if [[ ! -r /etc/os-release ]]; then
  echo "Cannot identify the operating system." >&2
  exit 1
fi
# shellcheck disable=SC1091
source /etc/os-release
if [[ "${ID:-}" != "ubuntu" ]]; then
  echo "This bootstrap is intended for Ubuntu 24.04 LTS." >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  age ca-certificates curl docker.io docker-compose-v2 git

systemctl enable --now docker

TARGET_USER="${SUDO_USER:-ubuntu}"
if id "$TARGET_USER" >/dev/null 2>&1; then
  usermod -aG docker "$TARGET_USER"
  echo "Added $TARGET_USER to the docker group. Log out and back in before using Docker without sudo."
else
  echo "User $TARGET_USER was not found; use the VM's configured admin user." >&2
fi

install -d -m 0750 -o root -g root /opt/retailmind
echo "Docker and Compose are installed. No firewall rules, cloud resources, or application secrets were changed."
