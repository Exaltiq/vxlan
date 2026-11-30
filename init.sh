#!/bin/bash
# Prepare this Ubuntu VM and start the phone gateway.
# Run from the cloned repository: sudo ./init.sh
set -euo pipefail

ROOT=$(cd -- "$(dirname "$0")" && pwd)
cd "$ROOT"
ENV_FILE=$ROOT/.env

if [ "$(id -u)" -ne 0 ]; then
  exec sudo -- "$0" "$@"
fi

read_env() {
  key=$1
  line=$(grep -E "^${key}=" "$ENV_FILE" 2>/dev/null | tail -n 1 || true)
  value=${line#*=}
  value=$(printf '%s' "$value" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")
  printf '%s' "$value"
}

has_wireless() {
  local entry
  for entry in /sys/class/net/*; do
    if [ -d "$entry/wireless" ] || [ -d "$entry/phy80211" ]; then
      return 0
    fi
  done
  return 1
}

export DEBIAN_FRONTEND=noninteractive

if ! has_wireless; then
  echo "No wireless interface yet. Installing the kernel modules for the USB adapter."
  apt-get update
  apt-get install -y "linux-modules-extra-$(uname -r)"
  if ! has_wireless; then
    echo "The USB adapter is still not a wireless interface. Attach it to the VM in VirtualBox, reboot, then run ./init.sh again." >&2
    exit 1
  fi
fi

arch=$(dpkg --print-architecture)
if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  echo "Installing Docker Engine and the Compose plugin."
  apt-get update
  apt-get install -y ca-certificates curl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  # shellcheck disable=SC1091
  . /etc/os-release
  echo "deb [arch=${arch} signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

if [ ! -f "$ENV_FILE" ]; then
  cp .env.example "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  echo "Created .env from .env.example. Set BITLAUNCH_TOKEN, BITLAUNCH_REGION, WIFI_PASSWORD, and NORDVPN_TOKEN, then run ./init.sh again."
  exit 1
fi

missing=""
for key in BITLAUNCH_TOKEN BITLAUNCH_REGION WIFI_PASSWORD NORDVPN_TOKEN; do
  if [ -z "$(read_env "$key")" ]; then
    missing="$missing $key"
  fi
done
if [ -n "$missing" ]; then
  echo "Fill these in .env, then run ./init.sh again:${missing}" >&2
  exit 1
fi
wifi_password=$(read_env WIFI_PASSWORD)
if [ "$wifi_password" = "change-me-now" ] || [ "${#wifi_password}" -lt 8 ] || [ "${#wifi_password}" -gt 63 ]; then
  echo "WIFI_PASSWORD must be 8 to 63 characters, and not the example value." >&2
  exit 1
fi

install_vm_nordvpn() {
  deb=$ROOT/third_party/nordvpn_6.1.1_amd64.deb
  if [ ! -f "$deb" ]; then
    echo "Missing the bundled NordVPN package: $deb" >&2
    exit 1
  fi
  bundled=$(dpkg-deb -f "$deb" Version)
  installed=$(dpkg-query -W -f='${Version}' nordvpn 2>/dev/null || true)
  if [ -n "$installed" ] && dpkg --compare-versions "$installed" ge "$bundled"; then
    echo "NordVPN ${installed} is already installed on the VM. Skipping the bundled package."
  else
    if [ -n "$installed" ]; then
      echo "Updating VM NordVPN from ${installed} to the bundled ${bundled}."
    else
      echo "Installing NordVPN ${bundled} on the VM from the bundled package."
    fi
    apt-get install -y "$deb"
  fi
  systemctl enable --now nordvpnd
}

vm_tunnel=$(printf '%s' "$(read_env VM_NEED_TUNNEL)" | tr '[:upper:]' '[:lower:]')
case "$vm_tunnel" in
  1|true|yes|on)
    if [ -z "$(read_env VM_NORDVPN_CONNECT)" ]; then
      echo "Set VM_NORDVPN_CONNECT in .env, then run ./init.sh again." >&2
      exit 1
    fi
    if [ "$arch" != "amd64" ]; then
      echo "The bundled NordVPN package is amd64. This VM is ${arch}." >&2
      exit 1
    fi
    echo "The VM uses NordVPN only while reaching BitLaunch."
    install_vm_nordvpn
    ;;
esac

docker compose up --build
