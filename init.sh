#!/bin/bash
# Prepare this Ubuntu VM and run the phone gateway one step at a time.
# Run from the cloned repository: sudo ./init.sh [step]
#
#   s0  Clear earlier gateway state, restore DNS, install NordVPN, and log in. Continues through s6.
#   s1  Prepare the VM for the tunnel. Continues through s6.
#   s2  Connect NordVPN, create the VPS, and wait until it is up. Continues through s6.
#   s3  Connect NordVPN and configure the VPS over SSH. Continues through s6.
#   s4  Disconnect NordVPN and start the tunnel. Continues through s6.
#   s5  Prove the VM and VPS exchange packets. Continues through s6.
#   s6  Say GO and keep the tunnel running.
#   s-cleanup      Clear gateway state on the VM. Does not destroy the BitLaunch VPS.
#   s-stop-vm      Stop the gateway, destroy the VPS, disconnect NordVPN.
#   s-destroy-vps  Destroy the VPS and run docker compose down.
#
# With no argument, start at s0.
set -euo pipefail

ROOT=$(cd -- "$(dirname "$0")" && pwd)
cd "$ROOT"
ENV_FILE=$ROOT/.env

usage() {
  cat <<'EOF'
Usage: ./init.sh [step]

  s0               Clear earlier gateway state, restore DNS, install NordVPN, log in, then continue.
  s1               Prepare the VM, then continue through GO.
  s2               Connect NordVPN, create the VPS or replace a deleted one, then continue.
  s3               Connect NordVPN, configure the VPS over SSH, then continue.
  s4               Disconnect NordVPN and start the tunnel, then continue.
  s5               Prove the VM and VPS exchange packets, then continue.
  s6               Say GO and keep the tunnel running.
  s-cleanup        Clear the gateway container, saved state, routes, and NordVPN connection.
  s-stop-vm        Stop the gateway container, destroy the VPS, disconnect NordVPN.
  s-destroy-vps    Destroy the VPS, run docker compose down, disconnect NordVPN.

s-cleanup does not destroy the BitLaunch VPS and does not change .env.
s0 runs s-cleanup before logging in.

No argument starts at s0. A numbered step runs from there through s6.
--help prints this list and does not change the VM or the VPS.
EOF
}

step=${1:-s0}
if [ "$#" -gt 1 ]; then
  usage >&2
  exit 1
fi
case "$step" in
  -h|--help|help) usage; exit 0 ;;
esac

if [ "$(id -u)" -ne 0 ]; then
  exec sudo -- "$0" "$@"
fi

case "$step" in
  s0|s1|s2|s3|s4|s5|s6|s-cleanup|s-stop-vm|s-destroy-vps) ;;
  *) usage >&2; exit 1 ;;
esac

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

install_vm_nordvpn() {
  deb=$ROOT/third_party/nordvpn_6.1.1_amd64.deb
  if [ ! -f "$deb" ]; then
    echo "Missing the bundled NordVPN package: $deb" >&2
    exit 1
  fi
  if [ "$arch" != "amd64" ]; then
    echo "The bundled NordVPN package is amd64. This VM is ${arch}." >&2
    exit 1
  fi
  bundled=$(dpkg-deb -f "$deb" Version)
  installed=$(dpkg-query -W -f='${Version}' nordvpn 2>/dev/null || true)
  if [ -n "$installed" ] && dpkg --compare-versions "$installed" ge "$bundled"; then
    echo "s0: NordVPN ${installed} is already installed."
  else
    if [ -n "$installed" ]; then
      echo "s0: updating NordVPN from ${installed} to ${bundled}."
    else
      echo "s0: installing NordVPN ${bundled}."
    fi
    apt-get install -y "$deb"
  fi
  systemctl enable --now nordvpnd
  ready=0
  for _ in $(seq 1 30); do
    if nordvpn status >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 2
  done
  if [ "$ready" -ne 1 ]; then
    echo "s0: nordvpnd did not become ready." >&2
    exit 1
  fi
}

login_vm_nordvpn() {
  install_vm_nordvpn
  restore_vm_nord_reachability
  if nordvpn account >/dev/null 2>&1; then
    echo "s0: NordVPN is already logged in."
    return 0
  fi
  echo "s0: NordVPN could not load the account. Refreshing the saved login."
  nordvpn logout --persist-token >/dev/null 2>&1 || true
  token=$(read_env NORDVPN_TOKEN)
  if [ -z "$token" ]; then
    echo "Set NORDVPN_TOKEN in .env before s0." >&2
    exit 1
  fi
  echo "s0: logging in to NordVPN."
  set +e
  login_output=$(nordvpn login --token "$token" 2>&1)
  login_status=$?
  set -e
  printf '%s\n' "$login_output"
  if [ "$login_status" -eq 0 ]; then
    return 0
  fi
  if printf '%s' "$login_output" | grep -qi "already logged in"; then
    echo "s0: NordVPN is already logged in."
    return 0
  fi
  echo "s0: NordVPN login failed." >&2
  exit 1
}

restore_vm_dns() {
  if getent hosts api.nordvpn.com >/dev/null 2>&1; then
    return 0
  fi
  echo "s0: restoring DNS."
  if [ -e /run/systemd/resolve/stub-resolv.conf ]; then
    ln -sf /run/systemd/resolve/stub-resolv.conf /etc/resolv.conf
    systemctl restart systemd-resolved >/dev/null 2>&1 || true
  fi
  if ! getent hosts api.nordvpn.com >/dev/null 2>&1; then
    printf 'nameserver 10.0.2.3\nnameserver 8.8.8.8\n' > /etc/resolv.conf
  fi
}

nord_api_reachable() {
  local code
  code=$(curl -4 --max-time 15 -sS -o /dev/null -w '%{http_code}' https://api.nordvpn.com 2>/dev/null || true)
  [ -n "$code" ] && [ "$code" != "000" ]
}

restore_vm_nord_reachability() {
  nordvpn set killswitch off >/dev/null 2>&1 || true
  nordvpn set firewall off >/dev/null 2>&1 || true
  nordvpn set dns off >/dev/null 2>&1 || true
  restore_vm_dns
  if nord_api_reachable; then
    echo "s0: NordVPN account service is reachable."
    return 0
  fi
  echo "s0: NordVPN's firewall is still blocking the account service. Clearing it."
  nft flush ruleset >/dev/null 2>&1 || true
  iptables -F >/dev/null 2>&1 || true
  iptables -P INPUT ACCEPT >/dev/null 2>&1 || true
  iptables -P FORWARD ACCEPT >/dev/null 2>&1 || true
  iptables -P OUTPUT ACCEPT >/dev/null 2>&1 || true
  restore_vm_dns
  systemctl restart nordvpnd >/dev/null 2>&1 || true
  sleep 2
  if ! nord_api_reachable; then
    echo "s0: the VM cannot reach https://api.nordvpn.com. Check that the VirtualBox NAT route is 10.0.2.2." >&2
    return 1
  fi
  echo "s0: NordVPN account service is reachable."
}

connect_host_nord() {
  target=$(read_env VM_NORDVPN_CONNECT)
  if [ -z "$target" ]; then
    echo "Set VM_NORDVPN_CONNECT in .env. BitLaunch is reached through NordVPN." >&2
    exit 1
  fi
  restore_vm_nord_reachability
  nordvpn set killswitch off >/dev/null 2>&1 || true
  nordvpn set autoconnect off >/dev/null 2>&1 || true
  local attempt slot protocol
  for attempt in $(seq 1 20); do
    if [ $(((attempt - 1) % 10)) -eq 0 ]; then
      slot=$(((attempt - 1) / 10 % 3))
      case "$slot" in
        0) protocol=nordwhisper ;;
        1) protocol=openvpn_tcp ;;
        2) protocol=openvpn_udp ;;
      esac
      echo "VM NordVPN protocol: ${protocol}."
      nordvpn disconnect >/dev/null 2>&1 || true
      nordvpn set protocol "$protocol" || true
    fi
    echo "VM NordVPN attempt ${attempt} of 20 (${target})."
    nordvpn connect "$target" || true
    if nordvpn status 2>/dev/null | grep -q "Status: Connected"; then
      echo "VM NordVPN is connected."
      return 0
    fi
    sleep 10
  done
  echo "VM NordVPN did not connect to ${target}." >&2
  exit 1
}

drop_chain() {
  local command=$1 table=$2 chain=$3 parent=$4
  if ! command -v "$command" >/dev/null 2>&1; then
    return 0
  fi
  while "$command" -t "$table" -D "$parent" -j "$chain" 2>/dev/null; do
    :
  done
  "$command" -t "$table" -F "$chain" 2>/dev/null || true
  "$command" -t "$table" -X "$chain" 2>/dev/null || true
}

cleanup_vm() {
  echo "s-cleanup: removing the gateway container, image, and saved tunnel state."
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    docker compose down -v --remove-orphans --rmi local || true
  fi
  pkill -x hostapd 2>/dev/null || true
  pkill -x dnsmasq 2>/dev/null || true
  pkill -x sing-box 2>/dev/null || true
  pkill -f '/usr/local/bin/gateway.py' 2>/dev/null || true
  if ip link show gw0 >/dev/null 2>&1; then
    ip link del gw0 || true
  fi
  while ip rule del from 10.200.0.0/24 lookup 100 2>/dev/null; do
    :
  done
  ip route flush table 100 2>/dev/null || true
  drop_chain iptables filter GATEWAY FORWARD
  drop_chain iptables mangle GATEWAY_MSS FORWARD
  drop_chain ip6tables filter GATEWAY6 FORWARD
  local dev
  while read -r dev; do
    [ -n "$dev" ] || continue
    ip addr del 10.200.0.1/24 dev "$dev" 2>/dev/null || true
    ip link set "$dev" down 2>/dev/null || true
  done < <(ip -o -4 addr show 2>/dev/null | awk '$4 ~ /^10\.200\.0\.1\// {print $2}')
  disconnect_host_nord
  if command -v nordvpn >/dev/null 2>&1; then
    restore_vm_nord_reachability
  fi
  echo "s-cleanup: the VM gateway state is cleared. .env and the BitLaunch VPS were left in place."
}

disconnect_host_nord() {
  if ! command -v nordvpn >/dev/null 2>&1; then
    return 0
  fi
  nordvpn set autoconnect off >/dev/null 2>&1 || true
  nordvpn set killswitch off >/dev/null 2>&1 || true
  nordvpn set dns off >/dev/null 2>&1 || true
  nordvpn disconnect >/dev/null 2>&1 || true
  if nordvpn status 2>/dev/null | grep -q "Status: Connected"; then
    echo "NordVPN is still connected." >&2
    return 1
  fi
}

export DEBIAN_FRONTEND=noninteractive
arch=$(dpkg --print-architecture)

needs_wifi=1
case "$step" in
  s-cleanup|s-stop-vm|s-destroy-vps) needs_wifi=0 ;;
esac
if [ "$needs_wifi" -eq 1 ] && ! has_wireless; then
  echo "No wireless interface yet. Installing the kernel modules for the USB adapter."
  apt-get update
  apt-get install -y "linux-modules-extra-$(uname -r)"
  if ! has_wireless; then
    echo "The USB adapter is still not a wireless interface. Attach it to the VM in VirtualBox, reboot, then run ./init.sh again." >&2
    exit 1
  fi
fi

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

if [ "$step" = "s0" ] || [ "$step" = "s-cleanup" ]; then
  cleanup_vm
fi
if [ "$step" = "s-cleanup" ]; then
  exit 0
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

run_destroy() {
  export GATEWAY_STEP=destroy
  export GATEWAY_FROM=s1
  docker compose run --rm --no-deps --build gateway
}

case "$step" in
  s-stop-vm)
    docker compose stop
    login_vm_nordvpn
    held=0
    release_nord() {
      if [ "$held" -eq 1 ]; then
        disconnect_host_nord || true
        held=0
      fi
    }
    trap release_nord EXIT
    connect_host_nord
    held=1
    run_destroy
    release_nord
    trap - EXIT
    ;;
  s-destroy-vps)
    login_vm_nordvpn
    held=0
    release_nord() {
      if [ "$held" -eq 1 ]; then
        disconnect_host_nord || true
        held=0
      fi
    }
    trap release_nord EXIT
    connect_host_nord
    held=1
    set +e
    run_destroy
    status=$?
    set -e
    docker compose down
    release_nord
    trap - EXIT
    exit "$status"
    ;;
  s0)
    login_vm_nordvpn
    export GATEWAY_FROM=s1
    unset GATEWAY_STEP
    docker compose up --build
    ;;
  s2|s3)
    login_vm_nordvpn
    export GATEWAY_FROM=$step
    unset GATEWAY_STEP
    docker compose up --build
    ;;
  s1|s4|s5|s6)
    export GATEWAY_FROM=$step
    unset GATEWAY_STEP
    docker compose up --build
    ;;
esac
