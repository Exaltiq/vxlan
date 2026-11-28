#!/bin/sh
# Log the VM into NordVPN and stay in the connect loop until it is up.
# Run this on the VM, before docker compose. NordVPN is a host service.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
ENV_FILE=${ENV_FILE:-$ROOT/.env}
PHONE_SUBNET=10.200.0.0/24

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

if [ ! -f "$ENV_FILE" ]; then
  echo "Missing $ENV_FILE. Copy .env.example to .env and set NORDVPN_TOKEN." >&2
  exit 1
fi

token=$(read_env NORDVPN_TOKEN)
target=$(read_env NORDVPN_CONNECT)
if [ -z "$token" ]; then
  echo "NORDVPN_TOKEN is empty in $ENV_FILE." >&2
  exit 1
fi

if ! command -v nordvpn >/dev/null 2>&1; then
  arch=$(dpkg --print-architecture)
  deb="$ROOT/third_party/nordvpn_6.1.1_${arch}.deb"
  if [ ! -f "$deb" ]; then
    echo "NordVPN package is not in the project: $deb" >&2
    exit 1
  fi
  echo "Installing NordVPN from $deb."
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y "$deb"
fi

if ! command -v nordvpn >/dev/null 2>&1; then
  echo "The NordVPN CLI is still missing after install." >&2
  exit 1
fi

if command -v systemctl >/dev/null 2>&1; then
  systemctl enable --now nordvpnd
fi

echo "Waiting for nordvpnd."
ready=0
attempt=0
while [ "$attempt" -lt 30 ]; do
  attempt=$((attempt + 1))
  if nordvpn status >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 2
done
if [ "$ready" != 1 ]; then
  echo "nordvpnd did not answer. Check: systemctl status nordvpnd" >&2
  exit 1
fi

if nordvpn account >/dev/null 2>&1; then
  echo "NordVPN is already logged in."
else
  echo "Logging in with NORDVPN_TOKEN."
  if ! nordvpn login --token "$token"; then
    echo "NordVPN rejected the token. Generate a new one in Nord Account and put it in NORDVPN_TOKEN." >&2
    exit 1
  fi
fi

# The phone subnet has to stay reachable: NordVPN blocks LAN forwarding
# unless LAN discovery or an allowlist permits it.
nordvpn set lan-discovery enable >/dev/null 2>&1 || nordvpn set lan-discovery on >/dev/null 2>&1 || true
nordvpn allowlist add subnet "$PHONE_SUBNET" >/dev/null 2>&1 || true

echo "Connecting. This keeps retrying until NordVPN reports Connected."
echo "After every 10 failures the protocol changes: NordWhisper, OpenVPN TCP, OpenVPN UDP."
attempt=0
protocol=nordwhisper
while true; do
  attempt=$((attempt + 1))
  if [ $((attempt % 10)) -eq 1 ]; then
    slot=$(( (attempt - 1) / 10 % 3 ))
    case "$slot" in
      0) protocol=nordwhisper ;;
      1) protocol=openvpn_tcp ;;
      2) protocol=openvpn_udp ;;
    esac
    echo "Switching protocol to ${protocol}."
    nordvpn disconnect >/dev/null 2>&1 || true
    nordvpn set protocol "$protocol" || echo "Could not set protocol ${protocol}."
  fi
  if [ -n "$target" ]; then
    echo "Attempt ${attempt}: nordvpn connect ${target} (${protocol})"
    nordvpn connect "$target" || true
  else
    echo "Attempt ${attempt}: nordvpn connect (${protocol})"
    nordvpn connect || true
  fi
  status=$(nordvpn status 2>/dev/null || true)
  if printf '%s\n' "$status" | grep -q "Status: Connected"; then
    printf '%s\n' "$status"
    echo "NordVPN is up on ${protocol}. The VM uplink now leaves through that connection."
    exit 0
  fi
  echo "Not connected yet. Retrying in 10 seconds."
  sleep 10
done
