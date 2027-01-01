#!/usr/bin/env python3
"""Phone Wi-Fi gateway. Client traffic leaves through a VPS, then NordVPN.

The VPS is either created by BitLaunch (the default) or supplied by the user
(VPS_MODE=external / VPS_IP). In external mode no BitLaunch API call is made:
the gateway only connects to the ready VPS over SSH and installs the tunnel.
"""

import hashlib
import http.client
import json
import os
import secrets
import signal
import socket
import ssl
import struct
import subprocess
import sys
import time
from pathlib import Path

STATE_DIR = Path("/var/lib/gateway")
RUN_DIR = Path("/run/gateway")
LAN_CIDR = "10.200.0.0/24"
LAN_IP = "10.200.0.1"
TABLE = "100"
SING_BOX_VERSION = "1.14.6"
# No multiplex: h2mux shared one HTTP/2 connection across all phone traffic,
# so a single drop killed every stream (Cursor's long-lived socket included).
# Each app now gets its own VLESS connection, so failures stay local.
# Private/CGNAT destinations bypass the tunnel: the modem (192.168.0.1) and
# LAN devices are only reachable on the local network, and sending them to
# the VPS made every retry burn a full dial timeout.
TUNNEL_REVISION = "nomux-lan-bypass"
HOST_NAMES = {0: "DigitalOcean", 1: "Vultr", 2: "Linode", 4: "BitLaunch"}
PENDING = {"", "launching", "pending", "provisioning", "creating", "new", "installing", "starting"}
CHILDREN = []


class ApiError(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def say(message):
    print(message, flush=True)


def fail(message):
    say(message)
    raise SystemExit(1)


def run(args, check=True, input_text=None, timeout=None):
    return subprocess.run(
        args,
        check=check,
        input=input_text,
        text=True,
        timeout=timeout,
        capture_output=True,
    )


def env(name, default=""):
    return os.environ.get(name, default).strip()


def require_env(name):
    value = env(name)
    if not value:
        fail(f"{name} is empty. Set it in .env.")
    return value


def load_vps_mode():
    """Return (mode, external) where mode is 'bitlaunch' or 'external'.

    External mode is selected by VPS_MODE=external or by setting VPS_IP (as
    ./init.sh --vps-ip does). It never touches the BitLaunch API.
    """
    mode = env("VPS_MODE", "bitlaunch").lower()
    if mode not in {"bitlaunch", "external"}:
        fail("VPS_MODE must be 'bitlaunch' or 'external'.")
    if env("VPS_IP"):
        mode = "external"
    if mode == "bitlaunch":
        return mode, None
    address = require_env("VPS_IP")
    if not ipv4_address(address):
        fail(f"VPS_IP={address!r} is not an IPv4 address, such as 203.0.113.10.")
    user = env("VPS_SSH_USER", "root") or "root"
    if any(ch.isspace() or ch in "@:" for ch in user):
        fail("VPS_SSH_USER must be a single SSH user name, such as root.")
    port_text = env("VPS_SSH_PORT", "22") or "22"
    try:
        port = int(port_text)
    except ValueError:
        fail("VPS_SSH_PORT must be a number.")
    if port < 1 or port > 65535:
        fail("VPS_SSH_PORT must be from 1 to 65535.")
    ssh_key = env("VPS_SSH_KEY")
    ssh_password = env("VPS_SSH_PASSWORD")
    if ssh_key and not Path(ssh_key).is_file():
        fail(f"VPS_SSH_KEY={ssh_key!r} does not exist on the VM.")
    if any(ord(ch) < 32 for ch in ssh_password):
        fail("VPS_SSH_PASSWORD must be a single line.")
    if not ssh_key and not ssh_password:
        fail("External VPS mode needs SSH access: set VPS_SSH_KEY or VPS_SSH_PASSWORD.")
    return mode, {
        "address": address,
        "user": user,
        "port": port,
        "ssh_key": ssh_key,
        "ssh_password": ssh_password,
    }


def load_settings():
    password = require_env("WIFI_PASSWORD")
    if password == "change-me-now" or len(password) < 8 or len(password) > 63:
        fail("WIFI_PASSWORD must be 8 to 63 characters, and not the example value.")
    if any(ord(ch) < 32 for ch in password):
        fail("WIFI_PASSWORD cannot contain a line break or control character.")
    ssid = env("WIFI_SSID", "phone-gateway")
    if not ssid or len(ssid.encode()) > 32 or any(ord(ch) < 32 for ch in ssid):
        fail("WIFI_SSID must be 1 to 32 bytes and a single line.")
    channel = int(env("WIFI_CHANNEL", "6") or "6")
    if channel < 1 or channel > 13:
        fail("WIFI_CHANNEL must be from 1 to 13.")
    sni = env("REALITY_SNI", "www.microsoft.com")
    if not sni or any(ch in sni for ch in " /\\") or "." not in sni:
        fail("REALITY_SNI must be a hostname, such as www.microsoft.com.")
    nord_target = env("NORDVPN_CONNECT")
    if any(ord(ch) < 32 for ch in nord_target):
        fail("NORDVPN_CONNECT must be a single line.")
    if nord_target and not all(ch.isalnum() or ch in " _-" for ch in nord_target):
        fail("NORDVPN_CONNECT must be a country or server name, such as Netherlands or uk715.")
    vps_mode, external = load_vps_mode()
    if vps_mode == "external":
        # No BitLaunch account is used; the values below are unused in this mode.
        host_id = int(env("BITLAUNCH_HOST_ID", "4") or "4")
        token = region_query = ""
    else:
        host_id = int(env("BITLAUNCH_HOST_ID", "4") or "4")
        token = require_env("BITLAUNCH_TOKEN")
        region_query = require_env("BITLAUNCH_REGION")
    vm_tunnel = env_enabled("VM_NEED_TUNNEL", False)
    vm_nord_target = env("VM_NORDVPN_CONNECT")
    if any(ord(ch) < 32 for ch in vm_nord_target):
        fail("VM_NORDVPN_CONNECT must be a single line.")
    if vm_nord_target and not all(ch.isalnum() or ch in " _-" for ch in vm_nord_target):
        fail("VM_NORDVPN_CONNECT must be a country or server name, such as Netherlands or uk715.")
    vps_exit, oxylabs, nord_token = select_vps_exit()
    dns = parse_dns(env("WIFI_DNS", "8.8.8.8") or "8.8.8.8")
    if vm_tunnel and not nord_token:
        fail("VM_NEED_TUNNEL needs NORDVPN_TOKEN in .env.")
    return {
        "vps_mode": vps_mode,
        "external": external,
        "token": token,
        "region_query": region_query,
        "host_id": host_id,
        "size_query": env("BITLAUNCH_SIZE"),
        "server_name": env("BITLAUNCH_SERVER_NAME", "phone-gateway"),
        "wifi_interface": env("WIFI_INTERFACE"),
        "ssid": ssid,
        "password": password,
        "channel": channel,
        "sni": sni,
        "nord_token": nord_token,
        "nord_target": nord_target,
        "vm_tunnel": vm_tunnel,
        "vm_nord_target": vm_nord_target,
        "vps_exit": vps_exit,
        "oxylabs": oxylabs,
        "dns": dns,
    }


def ipv4_address(value):
    parts = value.split(".")
    if len(parts) != 4 or any(not part.isdigit() or int(part) > 255 for part in parts):
        return False
    return True


def parse_dns(raw):
    addresses = [part.strip() for part in raw.split(",") if part.strip()]
    if not addresses or len(addresses) > 2 or any(not ipv4_address(item) for item in addresses):
        fail("WIFI_DNS must be one or two IPv4 addresses, separated by a comma. Example: 8.8.8.8,8.8.4.4")
    if len(addresses) == 2 and addresses[0] == addresses[1]:
        fail("WIFI_DNS addresses must be different.")
    return addresses


def env_enabled(name, default=True):
    raw = env(name)
    if not raw:
        return default
    return raw.lower() not in {"0", "false", "no", "off"}


def select_vps_exit():
    username = env("OXYLABS_USERNAME")
    password = env("OXYLABS_PASSWORD")
    host = env("OXYLABS_HOST", "pr.oxylabs.io") or "pr.oxylabs.io"
    port_text = env("OXYLABS_PORT", "7777") or "7777"
    if bool(username) != bool(password):
        fail("Set both OXYLABS_USERNAME and OXYLABS_PASSWORD, or leave both empty.")
    oxylabs = None
    if username:
        if any(ord(ch) < 32 for ch in username + password):
            fail("OXYLABS_USERNAME and OXYLABS_PASSWORD must be a single line.")
        if any(ch in host for ch in " /\\"):
            fail("OXYLABS_HOST must be a hostname, such as pr.oxylabs.io.")
        try:
            port = int(port_text)
        except ValueError:
            fail("OXYLABS_PORT must be a number.")
        if port < 1 or port > 65535:
            fail("OXYLABS_PORT must be from 1 to 65535.")
        oxylabs = {"username": username, "password": password, "host": host, "port": port}
    if not env_enabled("VPS_NEED_TUNNEL", True):
        return "direct", None, env("NORDVPN_TOKEN")
    if oxylabs:
        return "oxylabs", oxylabs, env("NORDVPN_TOKEN")
    return "nordvpn", None, require_env("NORDVPN_TOKEN")


def dns_ipv4(server, host):
    query_id = secrets.token_bytes(2)
    question = b"".join(bytes([len(label)]) + label.encode() for label in host.split(".")) + b"\x00"
    packet = query_id + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + question + b"\x00\x01\x00\x01"
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(3)
    try:
        sock.sendto(packet, (server, 53))
        data, _ = sock.recvfrom(2048)
    finally:
        sock.close()
    if data[:2] != query_id or data[3] & 0x0F:
        return []
    index = 12
    while data[index]:
        index += data[index] + 1
    index += 5
    addresses = []
    for _ in range(int.from_bytes(data[6:8], "big")):
        if data[index] & 0xC0 == 0xC0:
            index += 2
        else:
            while data[index]:
                index += data[index] + 1
            index += 1
        record_type, _, _, length = struct.unpack("!HHIH", data[index : index + 10])
        index += 10
        record = data[index : index + length]
        index += length
        if record_type == 1 and length == 4:
            addresses.append(socket.inet_ntoa(record))
    return addresses


def api_addresses(host):
    found = []
    for resolver in ("1.1.1.1", "8.8.8.8"):
        try:
            found.extend(dns_ipv4(resolver, host))
        except OSError:
            continue
    if not found:
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
        except socket.gaierror as error:
            fail(f"Could not resolve {host} ({error}).")
        found.extend(item[4][0] for item in infos)
    addresses = []
    for address in found:
        if address not in addresses:
            addresses.append(address)
    return addresses


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, address, timeout):
        super().__init__(host, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self):
        raw = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def api(token, method, path, body=None):
    host = "app.bitlaunch.io"
    payload = None if body is None else json.dumps(body).encode()
    failures = []
    unauthorized = False
    for address in api_addresses(host):
        for header in (f"Bearer {token}", f"Bearer: {token}"):
            connection = PinnedHTTPSConnection(host, address, 90)
            try:
                headers = {
                    "Authorization": header,
                    "Accept": "application/json",
                    "User-Agent": "phone-gateway",
                    "Connection": "close",
                }
                if payload is not None:
                    headers["Content-Type"] = "application/json"
                connection.request(method, "/api" + path, body=payload, headers=headers)
                response = connection.getresponse()
                raw = response.read().decode("utf-8", "replace")
                if 200 <= response.status < 300:
                    return json.loads(raw) if raw else {}
                if response.status == 401:
                    unauthorized = True
                    continue
                failures.append(f"{address} returned {response.status}: {raw[:180].strip()}")
                if response.status != 404:
                    raise ApiError(response.status, failures[-1])
            except ApiError:
                raise
            except OSError as error:
                failures.append(f"{address} unreachable ({error})")
            finally:
                connection.close()
        if any(item.startswith(f"{address} returned 404") for item in failures):
            break
    if unauthorized and not failures:
        raise ApiError(401, "rejected token")
    detail = "; ".join(failures) or "no response"
    raise ApiError(404 if any("returned 404" in item for item in failures) else 0, detail)


def bl(token, method, path, body=None):
    try:
        return api(token, method, path, body)
    except ApiError as error:
        if error.status == 401:
            fail("BitLaunch rejected BITLAUNCH_TOKEN.")
        fail(f"BitLaunch {method} {path} returned {error.status}: {error.detail}")


def unwrap_list(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("servers", "keys", "data", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def subregions_of(region):
    found = list(region.get("subregions") or [])
    single = region.get("subregion")
    if isinstance(single, dict):
        found.append(single)
    return found


def region_haystack(region, sub):
    return " ".join(
        str(part or "")
        for part in (
            region.get("name"),
            region.get("iso"),
            sub.get("id"),
            sub.get("slug"),
            sub.get("description"),
        )
    ).lower()


def select_subregion(regions, query):
    wanted = query.strip().lower()
    pairs = [(region, sub) for region in regions for sub in subregions_of(region)]
    exact = [
        pair
        for pair in pairs
        if wanted in {str(pair[1].get("id", "")).lower(), str(pair[1].get("slug", "")).lower()}
    ]
    if exact:
        return exact[0]
    named = [
        pair
        for pair in pairs
        if wanted in {(pair[0].get("name") or "").lower(), (pair[0].get("iso") or "").lower()}
    ]
    if named:
        return named[0]
    fuzzy = [pair for pair in pairs if wanted and wanted in region_haystack(*pair)]
    names = {(pair[0].get("name") or "") for pair in fuzzy}
    if len(names) == 1 and fuzzy:
        return fuzzy[0]
    listing = format_regions(regions)
    if len(names) > 1:
        fail(f"BITLAUNCH_REGION={query!r} matches more than one region. Use a code from this list:\n{listing}")
    fail(f"BITLAUNCH_REGION={query!r} is not on this host. Available regions:\n{listing}")


def format_regions(regions):
    lines = []
    for region in regions:
        codes = ", ".join(str(sub.get("id") or sub.get("slug")) for sub in subregions_of(region)) or "(none)"
        lines.append(f"  {region.get('name')} ({region.get('iso')}): {codes}")
    return "\n".join(lines) if lines else "  (no regions returned)"


def select_size(sizes, sub, query):
    blocked = {str(item) for item in (sub.get("unavailableSizes") or [])}
    usable = [size for size in sizes if str(size.get("id")) not in blocked and str(size.get("slug")) not in blocked]
    if not usable:
        fail(f"No server size is available in {sub.get('id')}.")
    if query:
        wanted = query.lower()
        matches = [
            size
            for size in usable
            if wanted in {str(size.get("id", "")).lower(), str(size.get("slug", "")).lower()}
        ]
        if not matches:
            choices = ", ".join(str(size.get("id")) for size in usable)
            fail(f"BITLAUNCH_SIZE={query!r} is not available here. Choices: {choices}")
        return matches[0]
    usable.sort(key=lambda size: (size.get("costPerMonth") or 10**9, size.get("memoryMB") or 0))
    for size in usable:
        if (size.get("memoryMB") or 0) >= 1024:
            return size
    return usable[0]


def select_image(images, sub_id):
    versions = []
    for image in images:
        if (image.get("type") or "image") != "image":
            continue
        if image.get("windows"):
            continue
        if str(sub_id) in {str(item) for item in (image.get("unavailableRegions") or [])}:
            continue
        name = (image.get("name") or "").lower()
        if "ubuntu" not in name:
            continue
        found = list(image.get("versions") or [])
        if isinstance(image.get("version"), dict):
            found.append(image["version"])
        for version in found:
            versions.append(version)
    if not versions:
        fail("This host has no Ubuntu image in the selected region.")

    def rank(version):
        description = (version.get("description") or "").lower()
        if "24.04" in description:
            return 0
        if "22.04" in description:
            return 1
        return 2

    versions.sort(key=rank)
    image_id = versions[0].get("id")
    if image_id is None:
        fail("Ubuntu image version did not include an id.")
    return str(image_id), versions[0].get("description") or "Ubuntu"


def server_ip(server):
    for key in ("ipv4", "ipAddress", "ip", "publicIP"):
        value = server.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def supports_user_script(options):
    host_options = options.get("hostOptions") or options.get("host_options") or {}
    if "userScripts" in host_options:
        return bool(host_options["userScripts"])
    if "userScript" in host_options:
        return bool(host_options["userScript"])
    return True


def reality_server_config(state, sni, oxylabs=None):
    outbounds = [{"type": "direct", "tag": "direct"}]
    route = None
    if oxylabs:
        outbounds = [
            {
                "type": "socks",
                "tag": "oxylabs",
                "server": oxylabs["host"],
                "server_port": oxylabs["port"],
                "version": "5",
                "username": oxylabs["username"],
                "password": oxylabs["password"],
                "network": "tcp",
            },
            {"type": "direct", "tag": "direct"},
        ]
        route = {"final": "oxylabs"}
    config = {
        "log": {"level": "warn", "timestamp": True},
        "inbounds": [
            {
                "type": "vless",
                "tag": "vless-in",
                "listen": "0.0.0.0",
                "listen_port": 443,
                "users": [{"uuid": state["uuid"]}],
                "tls": {
                    "enabled": True,
                    "server_name": sni,
                    "reality": {
                        "enabled": True,
                        "handshake": {"server": sni, "server_port": 443},
                        "private_key": state["private_key"],
                        "short_id": [state["short_id"]],
                    },
                },
            }
        ],
        "outbounds": outbounds,
    }
    # Cap the dial timeout: a dead/stale destination (e.g. a removed upstream
    # IP) otherwise burns the 5s default on every retry before failing over.
    # sing-box 1.14.6 names this connect_timeout on outbounds.
    for outbound in config["outbounds"]:
        outbound["connect_timeout"] = "3s"
    if route:
        config["route"] = route
    return config


def reality_client_config(state, sni, address, dns):
    servers = []
    for index, address_dns in enumerate(dns):
        servers.append(
            {
                "type": "udp",
                "tag": f"dns{index}",
                "server": address_dns,
                "server_port": 53,
                "detour": "proxy",
            }
        )
    return {
        "log": {"level": "info", "timestamp": True},
        "dns": {
            "servers": servers,
            "final": "dns0",
            "strategy": "ipv4_only",
        },
        "inbounds": [
            {
                "type": "tun",
                "tag": "tun-in",
                "interface_name": "gw0",
                "address": ["172.16.0.1/30"],
                "mtu": 1280,
                "auto_route": False,
                "strict_route": False,
                "stack": "mixed",
            }
        ],
        "outbounds": [
            {
                # Safety net for private destinations that still reach the
                # tun: go out the VM's normal uplink, never the VPS.
                # sing-box 1.14 requires a domain resolver on outbounds.
                "type": "direct",
                "tag": "direct",
                "domain_resolver": "dns0",
            },
            {
                "type": "vless",
                "tag": "proxy",
                "server": address,
                "server_port": 443,
                "uuid": state["uuid"],
                "connect_timeout": "8s",
                "tls": {
                    "enabled": True,
                    "server_name": sni,
                    "utls": {"enabled": True, "fingerprint": "chrome"},
                    "reality": {
                        "enabled": True,
                        "public_key": state["public_key"],
                        "short_id": state["short_id"],
                    },
                },
            }
        ],
        "route": {
            "rules": [
                {"action": "sniff"},
                {"protocol": "dns", "action": "hijack-dns"},
                # Modem, LAN devices, VPN subnets and CGNAT are only reachable
                # on the local network. Never tunnel them to the VPS.
                {
                    "ip_cidr": [
                        "10.0.0.0/8",
                        "172.16.0.0/12",
                        "192.168.0.0/16",
                        "100.64.0.0/10",
                        "127.0.0.0/8",
                        "169.254.0.0/16",
                    ],
                    "outbound": "direct",
                },
            ],
            "final": "proxy",
            "auto_detect_interface": True,
        },
    }


def shell_quote(value):
    return "'" + value.replace("'", "'\\''") + "'"


def install_script(config, vps_exit, nord_token, nord_target):
    blob = json.dumps(config, indent=2)
    url = (
        "https://github.com/SagerNet/sing-box/releases/download/"
        f"v{SING_BOX_VERSION}/sing-box-{SING_BOX_VERSION}-linux-amd64.tar.gz"
    )
    script = r"""#!/bin/sh
set -eu
LOG=/var/log/gateway-init.log
touch "$LOG"
exec >>"$LOG" 2>&1
echo "gateway init start"
if ! command -v curl >/dev/null 2>&1 || ! command -v tar >/dev/null 2>&1 || ! command -v flock >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y curl ca-certificates tar util-linux
fi
mkdir -p /var/lock
exec 9>/var/lock/gateway-init.lock
if ! flock -w 180 9; then
  echo "gateway init lock is still held"
  exit 1
fi
tmpdir=$(mktemp -d)
ok=0
attempt=0
while [ "$attempt" -lt 10 ]; do
  attempt=$((attempt + 1))
  if curl -fL --retry 3 --retry-delay 2 -o "$tmpdir/sb.tgz" "@@URL@@"; then
    ok=1
    break
  fi
  sleep 8
done
test "$ok" = 1
tar -xzf "$tmpdir/sb.tgz" -C "$tmpdir"
bin=$(find "$tmpdir" -type f -name sing-box | head -n 1)
test -n "$bin"
install -m 755 "$bin" /usr/local/bin/sing-box
mkdir -p /etc/sing-box
cat > /etc/sing-box/config.json << 'ENDCONFIG'
@@CONFIG@@
ENDCONFIG
chmod 600 /etc/sing-box/config.json
/usr/local/bin/sing-box check -c /etc/sing-box/config.json
cat > /etc/systemd/system/sing-box.service << 'ENDUNIT'
[Unit]
Description=sing-box gateway
After=network-online.target gateway-uplink.service
Wants=network-online.target gateway-uplink.service

[Service]
ExecStart=/usr/local/bin/sing-box run -c /etc/sing-box/config.json
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
ENDUNIT

if [ "@@VPS_EXIT@@" = "oxylabs" ]; then
  echo "VPS exit is Oxylabs. sing-box uses the online proxy. There is no Oxylabs package to install."
fi
if [ "@@VPS_EXIT@@" = "nordvpn" ]; then
NORD_TOKEN=@@NORD_TOKEN@@
NORD_TARGET=@@NORD_TARGET@@
export DEBIAN_FRONTEND=noninteractive
if command -v nordvpn >/dev/null 2>&1; then
  echo "NordVPN is already installed. Updating from the official repository when a newer package is available."
  if ! apt-get update || ! apt-get install -y nordvpn; then
    echo "Leaving the installed NordVPN in place."
  fi
else
  echo "Installing NordVPN from the official repository."
  pkg=$(mktemp)
  curl -fsSL -o "$pkg" https://downloads.nordcdn.com/apps/linux/install.sh
  sh "$pkg"
  rm -f "$pkg"
fi
command -v nordvpn >/dev/null 2>&1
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
test "$ready" = 1
if nordvpn account >/dev/null 2>&1; then
  echo "NordVPN already logged in."
else
  echo "Logging in to NordVPN."
  nordvpn login --token "$NORD_TOKEN"
fi
nordvpn set killswitch off >/dev/null 2>&1 || true
nordvpn allowlist add port 22 >/dev/null 2>&1 || true
nordvpn allowlist add port 443 >/dev/null 2>&1 || true
iptables -C INPUT -p tcp --dport 22 -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p tcp --dport 22 -j ACCEPT || true
iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p tcp --dport 443 -j ACCEPT || true

if [ ! -s /etc/gateway-uplink ]; then
  uplink=$(ip -4 route show default | head -n 1)
  pub_gw=$(printf '%s\n' "$uplink" | awk '{for (i = 1; i <= NF; i++) if ($i == "via") print $(i + 1)}')
  pub_if=$(printf '%s\n' "$uplink" | awk '{for (i = 1; i <= NF; i++) if ($i == "dev") print $(i + 1)}')
  pub_ip=$(ip -4 -o addr show dev "$pub_if" scope global | awk '{print $4}' | cut -d/ -f1 | head -n 1)
  test -n "$pub_gw"
  test -n "$pub_if"
  test -n "$pub_ip"
  umask 077
  cat > /etc/gateway-uplink << EOF
PUB_GW=$pub_gw
PUB_IF=$pub_if
PUB_IP=$pub_ip
EOF
  chmod 600 /etc/gateway-uplink
fi
cat > /usr/local/sbin/gateway-uplink-route << 'ENDROUTE'
#!/bin/sh
set -eu
. /etc/gateway-uplink
sysctl -w net.ipv4.conf.all.rp_filter=2
sysctl -w net.ipv4.conf.default.rp_filter=2
if [ -e "/proc/sys/net/ipv4/conf/$PUB_IF/rp_filter" ]; then
  sysctl -w "net.ipv4.conf.$PUB_IF.rp_filter=2"
fi
mkdir -p /etc/sysctl.d
cat > /etc/sysctl.d/99-gateway-uplink.conf << EOF
net.ipv4.conf.all.rp_filter=2
net.ipv4.conf.default.rp_filter=2
net.ipv4.conf.$PUB_IF.rp_filter=2
EOF
touch /etc/iproute2/rt_tables
grep -q '^183 gatewayuplink$' /etc/iproute2/rt_tables || echo '183 gatewayuplink' >> /etc/iproute2/rt_tables
ip route replace default via "$PUB_GW" dev "$PUB_IF" table gatewayuplink
while ip rule del from "$PUB_IP" lookup gatewayuplink 2>/dev/null; do
  :
done
ip rule add from "$PUB_IP" lookup gatewayuplink priority 50
ENDROUTE
chmod 755 /usr/local/sbin/gateway-uplink-route
cat > /etc/systemd/system/gateway-uplink.service << 'ENDUPLINK'
[Unit]
Description=Keep the VPS public address reachable beside NordVPN
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/gateway-uplink-route
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
ENDUPLINK
/usr/local/sbin/gateway-uplink-route
systemctl daemon-reload
systemctl enable gateway-uplink.service

echo "Connecting the VPS to NordVPN. This retries until it is up."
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
    echo "Switching protocol to $protocol."
    nordvpn disconnect >/dev/null 2>&1 || true
    nordvpn set protocol "$protocol" || echo "Could not set protocol $protocol."
  fi
  if [ -n "$NORD_TARGET" ]; then
    echo "Attempt $attempt: nordvpn connect $NORD_TARGET ($protocol)"
    nordvpn connect "$NORD_TARGET" || true
  else
    echo "Attempt $attempt: nordvpn connect ($protocol)"
    nordvpn connect || true
  fi
  if nordvpn status 2>/dev/null | grep -q "Status: Connected"; then
    break
  fi
  echo "NordVPN is not connected yet. Retrying in 10 seconds."
  sleep 10
done
if [ -n "$NORD_TARGET" ]; then
  nordvpn set autoconnect on "$NORD_TARGET" >/dev/null 2>&1 || nordvpn set autoconnect on >/dev/null 2>&1 || true
else
  nordvpn set autoconnect on >/dev/null 2>&1 || true
fi
/usr/local/sbin/gateway-uplink-route
nordvpn status || true
fi
if [ "@@VPS_EXIT@@" != "nordvpn" ]; then
  echo "VPS exit is @@VPS_EXIT@@. NordVPN is not connected on this VPS."
  if command -v nordvpn >/dev/null 2>&1; then
    nordvpn set autoconnect off >/dev/null 2>&1 || true
    nordvpn disconnect >/dev/null 2>&1 || true
    systemctl disable --now nordvpnd >/dev/null 2>&1 || true
  fi
fi
systemctl daemon-reload
systemctl enable sing-box
systemctl restart sing-box
pid=$(systemctl show -p MainPID --value sing-box)
test -n "$pid"
test "$pid" != 0
/proc/"$pid"/exe version
if command -v ufw >/dev/null 2>&1; then
  ufw allow 443/tcp || true
  ufw allow 22/tcp || true
fi
echo "gateway init done"
"""
    if vps_exit not in {"nordvpn", "oxylabs", "direct"}:
        fail(f"Unknown VPS exit {vps_exit}.")
    return (
        script.replace("@@URL@@", url)
        .replace("@@CONFIG@@", blob)
        .replace("@@VPS_EXIT@@", vps_exit)
        .replace("@@NORD_TOKEN@@", shell_quote(nord_token if vps_exit == "nordvpn" else ""))
        .replace("@@NORD_TARGET@@", shell_quote(nord_target if vps_exit == "nordvpn" else ""))
    )


def teardown_script():
    """Reverse install_script() on the VPS. Idempotent; leaves the server itself."""
    return r"""#!/bin/sh
# Remove the gateway tunnel setup. Safe to run on a never-configured VPS.
systemctl disable --now sing-box >/dev/null 2>&1 || true
if command -v nordvpn >/dev/null 2>&1; then
  nordvpn set autoconnect off >/dev/null 2>&1 || true
  nordvpn disconnect >/dev/null 2>&1 || true
fi
# install_script installs NordVPN from Nord's repo when the VPS exit is
# NordVPN. Remove the package and its repo so the server is clean again.
if dpkg-query -W -f='${Status}' nordvpn 2>/dev/null | grep -q 'install ok installed'; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get remove -y nordvpn >/dev/null 2>&1 || true
fi
rm -f /etc/apt/sources.list.d/nordvpn.list /etc/apt/sources.list.d/nordvpn.sources
rm -f /etc/apt/keyrings/nordvpn.gpg /usr/share/keyrings/nordvpn.gpg
# The iptables/ufw ACCEPT rules for 22/443 that install_script adds are left
# in place on purpose: deleting them could cut SSH off mid-teardown.
if [ -s /etc/gateway-uplink ] && . /etc/gateway-uplink 2>/dev/null; then
  if [ -n "${PUB_IP:-}" ]; then
    while ip rule del from "$PUB_IP" lookup gatewayuplink 2>/dev/null; do
      :
    done
    ip route flush table gatewayuplink 2>/dev/null || true
  fi
  sysctl -w net.ipv4.conf.all.rp_filter=0 >/dev/null 2>&1 || true
  sysctl -w net.ipv4.conf.default.rp_filter=0 >/dev/null 2>&1 || true
  if [ -n "${PUB_IF:-}" ] && [ -e "/proc/sys/net/ipv4/conf/$PUB_IF/rp_filter" ]; then
    sysctl -w "net.ipv4.conf.$PUB_IF.rp_filter=0" >/dev/null 2>&1 || true
  fi
fi
systemctl disable --now gateway-uplink >/dev/null 2>&1 || true
systemctl disable --now nordvpnd >/dev/null 2>&1 || true
rm -f /etc/systemd/system/sing-box.service /etc/systemd/system/gateway-uplink.service
rm -rf /etc/sing-box
rm -f /usr/local/bin/sing-box /etc/gateway-uplink /usr/local/sbin/gateway-uplink-route
rm -f /etc/sysctl.d/99-gateway-uplink.conf /var/log/gateway-init.log /var/lock/gateway-init.lock
if [ -f /etc/iproute2/rt_tables ]; then
  sed -i '/^183 gatewayuplink$/d' /etc/iproute2/rt_tables || true
fi
systemctl daemon-reload >/dev/null 2>&1 || true
echo "gateway teardown done"
"""


def load_state():
    path = STATE_DIR / "state.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    target = STATE_DIR / "state.json"
    temporary = STATE_DIR / "state.json.tmp"
    temporary.write_text(json.dumps(state, indent=2) + "\n")
    os.chmod(temporary, 0o600)
    temporary.replace(target)


def ensure_identity(state, sni):
    key_path = STATE_DIR / "id_ed25519"
    if not key_path.exists():
        run(["ssh-keygen", "-q", "-t", "ed25519", "-f", str(key_path), "-N", "", "-C", "phone-gateway"])
        os.chmod(key_path, 0o600)
    if not state.get("uuid"):
        state["uuid"] = run(["sing-box", "generate", "uuid"]).stdout.strip()
    if not state.get("private_key") or not state.get("public_key"):
        generated = run(["sing-box", "generate", "reality-keypair"]).stdout
        for line in generated.splitlines():
            if line.startswith("PrivateKey:"):
                state["private_key"] = line.split(":", 1)[1].strip()
            if line.startswith("PublicKey:"):
                state["public_key"] = line.split(":", 1)[1].strip()
        if not state.get("private_key") or not state.get("public_key"):
            fail(f"Could not read a Reality keypair from sing-box:\n{generated}")
    if not state.get("short_id"):
        state["short_id"] = secrets.token_hex(8)
    if not state.get("password"):
        state["password"] = secrets.token_urlsafe(18)
    state["sni"] = sni
    save_state(state)
    return state


def ensure_ssh_key(token, state, server_name):
    public_key = (STATE_DIR / "id_ed25519.pub").read_text().strip()
    listed = unwrap_list(bl(token, "GET", "/ssh-keys"))
    for key in listed:
        if (key.get("content") or "").strip() == public_key:
            state["ssh_key_id"] = key["id"]
            save_state(state)
            return key["id"]
    created = bl(token, "POST", "/ssh-keys", {"name": f"gateway-{server_name}"[:32], "content": public_key})
    key_id = created.get("id") or (created.get("key") or {}).get("id")
    if not key_id:
        fail(f"BitLaunch accepted the SSH key but returned no id: {created}")
    state["ssh_key_id"] = key_id
    save_state(state)
    return key_id


def list_servers(token):
    return unwrap_list(bl(token, "GET", "/servers"))


def show_server(token, server_id):
    payload = api(token, "GET", f"/servers/{server_id}")
    if isinstance(payload, dict) and isinstance(payload.get("server"), dict):
        return payload["server"]
    return payload


def wait_until_ready(token, server_id):
    deadline = time.time() + 600
    last = ""
    while time.time() < deadline:
        try:
            server = show_server(token, server_id)
        except ApiError as error:
            say(f"VPS status check returned {error.status}. Retrying.")
            time.sleep(10)
            continue
        status = str(server.get("status") or "").lower()
        address = server_ip(server)
        summary = f"status={status or 'unknown'} ip={address or '-'}"
        if summary != last:
            say(f"VPS {server_id}: {summary}")
            last = summary
        if status in {"error", "failed", "stopped", "deleted"}:
            fail(f"VPS entered {status}: {server.get('errorText') or server}")
        if address and status not in PENDING:
            return address, server
        time.sleep(10)
    fail("The VPS did not receive an address within 10 minutes.")


def ssh_args(address, remote, key, settings=None):
    args = ["ssh"]
    external = (settings or {}).get("external")
    if external:
        user, port = external["user"], external["port"]
        if external["ssh_key"]:
            args += ["-i", external["ssh_key"], "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes"]
        else:
            args += ["-o", "PreferredAuthentications=password", "-o", "PubkeyAuthentication=no"]
    else:
        user, port = "root", 22
        if key:
            args += ["-i", str(STATE_DIR / "id_ed25519"), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes"]
        else:
            args += ["-o", "PreferredAuthentications=password", "-o", "PubkeyAuthentication=no"]
    args += [
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"UserKnownHostsFile={STATE_DIR / 'known_hosts'}",
        "-o",
        "ConnectTimeout=15",
    ]
    if port != 22:
        args += ["-p", str(port)]
    args += [f"{user}@{address}", remote]
    return args


def password_env(password):
    path = STATE_DIR / "askpass"
    path.write_text("#!/bin/sh\nprintf '%s\\n' " + shell_quote(password) + "\n")
    os.chmod(path, 0o700)
    env = os.environ.copy()
    env["SSH_ASKPASS"] = str(path)
    env["SSH_ASKPASS_REQUIRE"] = "force"
    env["DISPLAY"] = "none"
    return env


def external_ssh_credentials(settings, state):
    """Password to fall back to in external mode, or '' to use the key only."""
    external = settings["external"]
    if external["ssh_key"]:
        return ""
    return external["ssh_password"]


def run_ssh(args, timeout, input_text=None, env=None):
    try:
        return subprocess.run(
            args,
            check=False,
            input=input_text,
            text=True,
            timeout=timeout,
            capture_output=True,
            env=env,
            start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        return None


def ssh_ok(completed, marker):
    if completed is None or completed.returncode != 0:
        return False
    return marker in (completed.stdout or "") if marker else True


def ssh_auth_failed(completed):
    if completed is None:
        return False
    text = ((completed.stderr or "") + (completed.stdout or "")).lower()
    return "permission denied" in text or "authentication failed" in text


def ssh_reason(completed):
    if completed is None:
        return "timed out"
    lines = [line.strip() for line in f"{completed.stderr or ''}\n{completed.stdout or ''}".splitlines() if line.strip()]
    return (lines[-1] if lines else "connection failed")[:200]


def host_key_changed(completed):
    if completed is None:
        return False
    text = ((completed.stderr or "") + (completed.stdout or "")).lower()
    return "host key verification failed" in text or "remote host identification has changed" in text


def forget_host_key(address):
    known_hosts = STATE_DIR / "known_hosts"
    if known_hosts.exists():
        run(["ssh-keygen", "-f", str(known_hosts), "-R", address], check=False)
    say(f"Removed the old host key for {address}. This address belongs to a rebuilt VPS.")


def ssh_once(address, remote, state, timeout, input_text, marker, settings=None):
    fallback_password = ""
    if settings and settings["vps_mode"] == "external":
        fallback_password = external_ssh_credentials(settings, state)
        if fallback_password:
            return run_ssh(
                ssh_args(address, remote, False, settings),
                timeout,
                input_text,
                password_env(fallback_password),
            )
        return run_ssh(ssh_args(address, remote, True, settings), timeout, input_text)
    if not state.get("use_password"):
        completed = run_ssh(ssh_args(address, remote, True, settings), timeout, input_text)
        if ssh_ok(completed, marker) or not ssh_auth_failed(completed) or not state.get("password"):
            return completed
        state["use_password"] = True
        say("The VPS rejected the saved SSH key. Trying the server password.")
    return run_ssh(
        ssh_args(address, remote, False, settings),
        timeout,
        input_text,
        password_env(state["password"]),
    )


def ssh_command(address, remote, state, timeout=40, input_text=None, marker="", settings=None):
    completed = ssh_once(address, remote, state, timeout, input_text, marker, settings)
    if host_key_changed(completed):
        forget_host_key(address)
        completed = ssh_once(address, remote, state, timeout, input_text, marker, settings)
    return completed


def tunnel_is_serving(address, sni):
    if not sni:
        return False
    probe_name = "example.org" if sni != "example.org" else "example.net"
    try:
        raw = socket.create_connection((address, 443), 8)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        sock = context.wrap_socket(raw, server_hostname=probe_name)
        certificate = sock.getpeercert(binary_form=True) or b""
        sock.close()
    except (OSError, ssl.SSLError):
        return False
    return sni.encode() in certificate


def wait_until_ssh(address, sni, state, seconds, accept_tunnel, settings=None):
    say(f"Waiting until {address} is usable. The tunnel can be ready before an SSH login succeeds.")
    deadline = time.time() + seconds
    while time.time() < deadline:
        if accept_tunnel and tunnel_is_serving(address, sni):
            say(f"{address} is serving the tunnel.")
            return "tunnel"
        completed = ssh_command(
            address, "echo gateway-ssh-ok", state, timeout=25, marker="gateway-ssh-ok", settings=settings
        )
        if ssh_ok(completed, "gateway-ssh-ok"):
            say(f"SSH to {address} is ready.")
            return "ssh"
        say(f"SSH to {address} is not ready yet: {ssh_reason(completed)}")
        time.sleep(10)
    return ""


def remote_singbox_version(address, state, settings=None):
    completed = ssh_command(
        address,
        "pid=$(systemctl show -p MainPID --value sing-box); "
        "test -n \"$pid\" && test \"$pid\" != 0 && /proc/$pid/exe version",
        state,
        timeout=25,
        settings=settings,
    )
    if completed is None or completed.returncode != 0:
        return ""
    for line in (completed.stdout or "").splitlines():
        if "sing-box version" in line:
            return line.strip()
    return ""


def singbox_current(address, state, settings=None):
    return SING_BOX_VERSION in remote_singbox_version(address, state, settings)


def setup_log(address, state, settings=None):
    completed = ssh_command(
        address, "tail -n 20 /var/log/gateway-init.log 2>/dev/null || true", state, timeout=25, settings=settings
    )
    if completed is None:
        return ""
    return completed.stdout or ""


def wait_until_tunnel(address, state, seconds, settings=None):
    say(f"Waiting until the tunnel service is running on {address}.")
    deadline = time.time() + seconds
    last = ""
    while time.time() < deadline:
        version = remote_singbox_version(address, state, settings)
        if SING_BOX_VERSION in version:
            say(f"Tunnel service is active on {address} ({version}).")
            return True
        log = setup_log(address, state, settings).strip().splitlines()
        summary = log[-1] if log else "setup has not written a log yet"
        if summary != last:
            say(f"VPS setup: {summary}")
            last = summary
        time.sleep(10)
    return False


def push_over_ssh(address, script, state, settings=None):
    say(f"Configuring {address} over SSH.")
    completed = ssh_command(address, "sh -s", state, timeout=900, input_text=script, settings=settings)
    if not ssh_ok(completed, ""):
        fail(f"SSH setup failed on {address}.\n{ssh_reason(completed)}")
    say("SSH setup finished.")


def create_server(token, settings, state, script):
    options = bl(token, "GET", f"/hosts-create-options/{settings['host_id']}")
    if options.get("available") is False:
        fail(f"{HOST_NAMES.get(settings['host_id'], settings['host_id'])} is marked unavailable.")
    region, sub = select_subregion(options.get("region") or [], settings["region_query"])
    size = select_size(options.get("size") or [], sub, settings["size_query"])
    image_id, image_name = select_image(options.get("image") or [], sub.get("id"))
    say(
        f"Creating {settings['server_name']} on {HOST_NAMES.get(settings['host_id'], settings['host_id'])} "
        f"in {region.get('name')} ({sub.get('id')}), image {image_name}, size {size.get('id')}."
    )
    body = {
        "server": {
            "name": settings["server_name"],
            "hostID": settings["host_id"],
            "hostImageID": image_id,
            "sizeID": size["id"],
            "regionID": str(sub.get("id")),
            "sshKeys": [state["ssh_key_id"]],
            "password": state["password"],
        }
    }
    if supports_user_script(options):
        body["server"]["initscript"] = script
    else:
        say("This host does not accept an init script. Setup will continue over SSH.")
    try:
        created = api(token, "POST", "/servers", body)
    except ApiError as error:
        if "initscript" in body["server"] and "init" in error.detail.lower():
            say("The init script was rejected. Setup will continue over SSH.")
            del body["server"]["initscript"]
            created = bl(token, "POST", "/servers", body)
        else:
            fail(f"BitLaunch POST /servers returned {error.status}: {error.detail}")
    server = created.get("server") if isinstance(created.get("server"), dict) else created
    server_id = server.get("id")
    if not server_id:
        fail(f"Create server returned no id: {created}")
    state["server_id"] = server_id
    state["host_id"] = settings["host_id"]
    state["region_id"] = str(sub.get("id"))
    state["region_name"] = region.get("name")
    state["deployed"] = ""
    save_state(state)
    return server_id


def deployment_id(state, settings):
    parts = [
        SING_BOX_VERSION,
        TUNNEL_REVISION,
        state["uuid"],
        state["short_id"],
        state["public_key"],
        settings["sni"],
        settings["vps_exit"],
    ]
    if settings["vps_exit"] == "nordvpn":
        parts.append(settings["nord_target"])
        parts.append(hashlib.sha256(settings["nord_token"].encode()).hexdigest()[:12])
    elif settings["vps_exit"] == "oxylabs":
        oxy = settings["oxylabs"]
        parts.append(oxy["host"])
        parts.append(str(oxy["port"]))
        parts.append(hashlib.sha256(f"{oxy['username']}\n{oxy['password']}".encode()).hexdigest()[:12])
    return "|".join(parts)


def server_is_gone(error):
    detail = (error.detail or "").lower()
    return error.status == 404 or (error.status == 400 and "not found" in detail)


def find_server(token, settings, state):
    if state.get("server_id"):
        try:
            return show_server(token, state["server_id"])
        except ApiError as error:
            if not server_is_gone(error):
                fail(f"BitLaunch GET /servers/{state['server_id']} returned {error.status}: {error.detail}")
            say(f"Saved VPS {state['server_id']} no longer exists. Creating a new one.")
            state["server_id"] = ""
            state["address"] = ""
            state["deployed"] = ""
            save_state(state)
    for candidate in list_servers(token):
        if candidate.get("name") == settings["server_name"]:
            state["server_id"] = candidate.get("id")
            save_state(state)
            return candidate
    return None


def require_tunnel(address, script, state, settings, created):
    current = deployment_id(state, settings)
    notes = {
        "nordvpn": "The VPS connects to NordVPN before it opens the tunnel.",
        "oxylabs": "The VPS sends phone traffic through Oxylabs and does not connect to NordVPN.",
        "direct": "The VPS opens the tunnel without NordVPN or Oxylabs.",
    }
    mode = wait_until_ssh(address, settings["sni"], state, 600, False, settings)
    if mode != "ssh":
        fail(
            f"{address} did not accept SSH within 10 minutes, and it is not serving the tunnel yet. "
            "The same server is reused when this starts again."
        )
    say(notes[settings["vps_exit"]])
    if state.get("deployed") == current and singbox_current(address, state, settings):
        say(f"Tunnel on {address} is already running ({remote_singbox_version(address, state, settings)}).")
        return
    if created and settings["vps_mode"] != "external":
        say("The server accepted SSH. Waiting for its first-boot setup to install the tunnel.")
        deadline = time.time() + 180
        while time.time() < deadline:
            version = remote_singbox_version(address, state, settings)
            if SING_BOX_VERSION in version:
                say(f"Tunnel service is active on {address} ({version}).")
                state["deployed"] = current
                save_state(state)
                return
            if "gateway init start" in setup_log(address, state, settings):
                say("First-boot setup is running.")
                if not wait_until_tunnel(address, state, 900, settings):
                    fail(
                        f"First-boot setup did not leave sing-box running on {address}. "
                        "Check /var/log/gateway-init.log on the VPS."
                    )
                state["deployed"] = current
                save_state(state)
                return
            time.sleep(10)
        say("First-boot setup did not start. Sending the setup over SSH.")
    else:
        if settings["vps_mode"] == "external":
            say("External VPS: no first-boot script was run, so setup is sent over SSH.")
        say("Sending the tunnel setup over SSH.")
    push_over_ssh(address, script, state, settings)
    if not wait_until_tunnel(address, state, 900, settings):
        fail(f"Setup ran, but sing-box is not active on {address}. Check /var/log/gateway-init.log on the VPS.")
    state["deployed"] = current
    save_state(state)


def host_shell(args, timeout=90):
    try:
        return run(["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "--", *args], check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None


def vm_nordvpn(args, timeout=90):
    return host_shell(["/usr/bin/nordvpn", *args], timeout=timeout)


def vm_nordvpn_connected():
    completed = vm_nordvpn(["status"], timeout=30)
    if completed is None:
        return False
    return "Status: Connected" in (completed.stdout or "")


def nord_output(completed):
    if completed is None:
        return ""
    return f"{completed.stdout or ''}\n{completed.stderr or ''}"


def nord_already_logged_in(completed):
    return "already logged in" in nord_output(completed).lower()


def restore_vm_nord_reachability():
    vm_nordvpn(["set", "killswitch", "off"])
    vm_nordvpn(["set", "dns", "off"])
    probe = host_shell(["getent", "hosts", "api.nordvpn.com"], timeout=20)
    if probe is not None and probe.returncode == 0 and (probe.stdout or "").strip():
        return
    say("The VM cannot resolve NordVPN. Restoring DNS, then restarting nordvpnd.")
    host_shell(
        [
            "sh",
            "-c",
            "if [ -e /run/systemd/resolve/stub-resolv.conf ]; then "
            "ln -sf /run/systemd/resolve/stub-resolv.conf /etc/resolv.conf; "
            "systemctl restart systemd-resolved || true; "
            "fi; "
            "if ! getent hosts api.nordvpn.com >/dev/null 2>&1; then "
            "printf 'nameserver 10.0.2.3\\nnameserver 8.8.8.8\\n' > /etc/resolv.conf; "
            "fi",
        ],
        timeout=40,
    )
    host_shell(["systemctl", "restart", "nordvpnd"], timeout=60)
    time.sleep(2)


def connect_vm_nordvpn(settings):
    target = settings["vm_nord_target"]
    if not target:
        fail("Set VM_NORDVPN_CONNECT in .env. BitLaunch is reached through NordVPN.")
    reason = "BitLaunch" if settings["vps_mode"] == "bitlaunch" else "the external VPS"
    say(f"Connecting the VM to NordVPN ({target}) for {reason}. Wi-Fi stays down until this disconnects.")
    restore_vm_nord_reachability()
    started = host_shell(["systemctl", "enable", "--now", "nordvpnd"], timeout=60)
    if started is None or started.returncode != 0:
        detail = "" if started is None else (started.stderr or started.stdout or "").strip()
        fail(
            "nordvpnd is not running on the VM. Install the bundled NordVPN package with ./init.sh.\n"
            + detail
        )
    vm_nordvpn(["set", "killswitch", "off"])
    vm_nordvpn(["set", "autoconnect", "off"])
    vm_nordvpn(["set", "lan-discovery", "on"])
    account = vm_nordvpn(["account"], timeout=30)
    if account is None or account.returncode != 0:
        logged_in = vm_nordvpn(["login", "--token", settings["nord_token"]], timeout=60)
        if nord_already_logged_in(logged_in):
            say("NordVPN is already logged in.")
        elif logged_in is None or logged_in.returncode != 0:
            detail = nord_output(logged_in).strip()
            fail("NordVPN rejected NORDVPN_TOKEN on the VM.\n" + detail)
    protocols = ("nordwhisper", "openvpn_tcp", "openvpn_udp")
    for attempt in range(1, 21):
        if (attempt - 1) % 10 == 0:
            protocol = protocols[((attempt - 1) // 10) % 3]
            say(f"VM NordVPN protocol: {protocol}.")
            vm_nordvpn(["disconnect"], timeout=30)
            changed = vm_nordvpn(["set", "protocol", protocol], timeout=30)
            if changed is None or changed.returncode != 0:
                detail = "" if changed is None else (changed.stderr or changed.stdout or "").strip()
                say(f"Could not set protocol {protocol}. {detail}")
        say(f"VM NordVPN attempt {attempt} of 20.")
        vm_nordvpn(["connect", target], timeout=90)
        if vm_nordvpn_connected():
            say("VM NordVPN is connected.")
            return
        say("VM NordVPN is not connected yet.")
        time.sleep(10)
    fail(
        f"VM NordVPN did not connect to {target} after 20 attempts. "
        "Change VM_NORDVPN_CONNECT in .env and start again."
    )


def disconnect_vm_nordvpn():
    probe = host_shell(["test", "-x", "/usr/bin/nordvpn"], timeout=15)
    if probe is None or probe.returncode != 0:
        return
    say("Disconnecting VM NordVPN before Wi-Fi.")
    vm_nordvpn(["set", "autoconnect", "off"], timeout=30)
    vm_nordvpn(["set", "killswitch", "off"], timeout=30)
    vm_nordvpn(["set", "dns", "off"], timeout=30)
    vm_nordvpn(["disconnect"], timeout=60)
    if vm_nordvpn_connected():
        fail("NordVPN is still connected on the VM. Wi-Fi will not start while that uplink is inside NordVPN.")


def exit_script(settings, state):
    oxylabs = settings["oxylabs"] if settings["vps_exit"] == "oxylabs" else None
    if settings["vps_exit"] == "oxylabs":
        say(f"VPS exit: Oxylabs {oxylabs['host']}:{oxylabs['port']}.")
    elif settings["vps_exit"] == "nordvpn":
        say(f"VPS exit: NordVPN ({settings['nord_target'] or 'a recommended server'}).")
    else:
        say("VPS exit: direct. NordVPN and Oxylabs stay off on the VPS.")
    return install_script(
        reality_server_config(state, settings["sni"], oxylabs),
        settings["vps_exit"],
        settings["nord_token"],
        settings["nord_target"],
    )


def adopt_external_vps(settings, state):
    """Adopt a user-supplied VPS: no BitLaunch call, only record its address."""
    external = settings["external"]
    say(f"s2: using the supplied VPS {external['address']} (external mode). No server is created.")
    # A stale BitLaunch id must never be destroyed later; this VPS is the user's.
    if state.get("server_id") or state.get("address") != external["address"]:
        state["server_id"] = ""
        state["fresh_server"] = True
    state["address"] = external["address"]
    state["region_name"] = settings["region_query"] or state.get("region_name") or external["address"]
    save_state(state)
    say(f"s2: VPS {external['address']} adopted. s3 will configure it over SSH.")
    return external["address"]


def acquire_vps(settings, state):
    if settings["vps_mode"] == "external":
        return adopt_external_vps(settings, state)
    say("s2: creating the VPS and waiting until it is up.")
    token = settings["token"]
    script = exit_script(settings, state)
    try:
        api(token, "GET", "/ssh-keys")
    except ApiError as error:
        fail(
            "BitLaunch is not reachable, so no VPS was created. "
            f"GET /ssh-keys returned {error.status}: {error.detail}"
        )
    ensure_ssh_key(token, state, settings["server_name"])
    server = find_server(token, settings, state)
    if server is None:
        server_id = create_server(token, settings, state, script)
        state["fresh_server"] = True
    else:
        server_id = server.get("id") or state["server_id"]
        state["server_id"] = server_id
        state["fresh_server"] = False
        save_state(state)
        say(f"Reusing VPS {server_id} ({settings['server_name']}).")
    address, live = wait_until_ready(token, server_id)
    state["address"] = address
    state["region_name"] = live.get("region") or state.get("region_name") or live.get("regionID")
    save_state(state)
    say(f"s2: VPS {address} is up.")
    return address


def configure_vps(settings, state):
    address = state.get("address") or ""
    if not address or not state.get("private_key") or not state.get("uuid"):
        fail("There is no VPS address to configure. Run ./init.sh s2.")
    say(f"s3: configuring {address} over SSH.")
    script = exit_script(settings, state)
    require_tunnel(address, script, state, settings, bool(state.get("fresh_server")))
    state["fresh_server"] = False
    save_state(state)
    say(f"s3: {address} is ready for the tunnel.")
    return address


def destroy_vps():
    settings = load_settings()
    state = load_state()
    if settings["vps_mode"] == "external":
        # The user created and owns this VPS. Never destroy it, but remove
        # the gateway setup so the next s2 starts from a clean server.
        address = state.get("address") or settings["external"]["address"]
        if address:
            say(f"Removing the gateway setup from {address} over SSH.")
            completed = ssh_command(
                address, "sh -s", state, timeout=300, input_text=teardown_script(), settings=settings
            )
            if ssh_ok(completed, "gateway teardown done"):
                say(f"Gateway setup removed from {address}.")
            else:
                say(
                    f"Could not reach {address} to remove the gateway setup "
                    f"({ssh_reason(completed)}). The VPS keeps sing-box/NordVPN until it is reachable again."
                )
        state["server_id"] = ""
        state["address"] = ""
        state["deployed"] = ""
        state["fresh_server"] = False
        state.pop("use_password", None)
        save_state(state)
        say("External VPS mode: the VPS itself was not destroyed. It belongs to you.")
        return
    token = settings["token"]
    server_id = str(state.get("server_id") or "")
    if not server_id:
        try:
            servers = list_servers(token)
        except SystemExit:
            raise
        for candidate in servers:
            if candidate.get("name") == settings["server_name"]:
                server_id = str(candidate.get("id") or "")
                break
    if not server_id:
        say("No BitLaunch VPS is recorded. Nothing was destroyed.")
    else:
        say(f"Destroying BitLaunch VPS {server_id}.")
        try:
            api(token, "DELETE", f"/servers/{server_id}")
        except ApiError as error:
            if not server_is_gone(error):
                fail(f"BitLaunch DELETE /servers/{server_id} returned {error.status}: {error.detail}")
            say(f"VPS {server_id} was already gone.")
        else:
            say(f"BitLaunch destroyed VPS {server_id}.")
    state["server_id"] = ""
    state["address"] = ""
    state["deployed"] = ""
    state["fresh_server"] = False
    state.pop("use_password", None)
    save_state(state)


def default_interface():
    completed = run(["ip", "-4", "route", "show", "default"], check=False)
    for line in (completed.stdout or "").splitlines():
        parts = line.split()
        if "dev" in parts:
            return parts[parts.index("dev") + 1]
    return ""


def wireless_interfaces():
    found = []
    root = Path("/sys/class/net")
    if not root.exists():
        return found
    for entry in root.iterdir():
        if (entry / "wireless").exists() or (entry / "phy80211").exists():
            found.append(entry.name)
    return sorted(found)


def supports_ap(interface):
    info = run(["iw", "dev", interface, "info"], check=False)
    phy_index = ""
    for line in (info.stdout or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("wiphy "):
            phy_index = stripped.split()[1]
    if not phy_index:
        return False
    listing = run(["iw", "phy", f"phy{phy_index}", "info"], check=False)
    in_modes = False
    for line in (listing.stdout or "").splitlines():
        if "Supported interface modes" in line:
            in_modes = True
            continue
        if in_modes and line and not line.startswith((" ", "\t")):
            break
        if in_modes and line.strip() == "* AP":
            return True
    return False


def choose_interface(requested):
    if requested:
        if not Path(f"/sys/class/net/{requested}").exists():
            fail(
                f"WIFI_INTERFACE={requested} is not in this VM. "
                "Pass the USB adapter through to the VM, then check `ip link`."
            )
        return requested
    uplink = default_interface()
    choices = [name for name in wireless_interfaces() if name != uplink]
    if not choices:
        visible = ", ".join(wireless_interfaces()) or "none"
        fail(
            "No USB wireless interface is visible in the VM. "
            f"Wireless interfaces seen: {visible}. Uplink interface: {uplink or 'none'}. "
            "The adapter has to be attached to the VM, and the VM kernel needs its driver."
        )
    if len(choices) > 1:
        fail("More than one wireless interface is available. Set WIFI_INTERFACE to one of: " + ", ".join(choices))
    return choices[0]


def write_hostapd(interface, settings):
    config = "\n".join(
        [
            f"interface={interface}",
            "driver=nl80211",
            f"ssid={settings['ssid']}",
            "hw_mode=g",
            f"channel={settings['channel']}",
            "ieee80211n=1",
            "wmm_enabled=1",
            "auth_algs=1",
            "wpa=2",
            f"wpa_passphrase={settings['password']}",
            "wpa_key_mgmt=WPA-PSK",
            "rsn_pairwise=CCMP",
            "",
        ]
    )
    path = RUN_DIR / "hostapd.conf"
    path.write_text(config)
    os.chmod(path, 0o600)
    return path


def write_dnsmasq(interface, dns):
    config = "\n".join(
        [
            f"interface={interface}",
            "bind-interfaces",
            "except-interface=lo",
            "dhcp-range=10.200.0.50,10.200.0.150,255.255.255.0,12h",
            f"dhcp-option=option:router,{LAN_IP}",
            f"dhcp-option=option:dns-server,{','.join(dns)}",
            "dhcp-option=option:mtu,1280",
            "port=0",
            "dhcp-authoritative",
            "",
        ]
    )
    path = RUN_DIR / "dnsmasq.conf"
    path.write_text(config)
    return path


def delete_rules():
    while True:
        completed = run(["ip", "rule", "del", "from", LAN_CIDR, "lookup", TABLE], check=False)
        if completed.returncode != 0:
            break


def ensure_chain(command, table, chain, jump_chain):
    run([command, "-t", table, "-N", chain], check=False)
    run([command, "-t", table, "-F", chain], check=False)
    probe = run([command, "-t", table, "-C", jump_chain, "-j", chain], check=False)
    if probe.returncode != 0:
        run([command, "-t", table, "-I", jump_chain, "1", "-j", chain])


def install_firewall(interface):
    run(["sysctl", "-w", "net.ipv4.ip_forward=1"])
    run(["sysctl", "-w", f"net.ipv6.conf.{interface}.disable_ipv6=1"], check=False)
    delete_rules()
    # LAN/private destinations (modem 192.168.0.1, other LAN hosts) go out the
    # normal uplink, never the tunnel: the VPS cannot reach them, and every
    # attempt burned a full dial timeout. Priority 90 beats the tunnel rule.
    for network in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "100.64.0.0/10", "169.254.0.0/16"):
        run(["ip", "rule", "add", "from", LAN_CIDR, "to", network, "lookup", "main", "priority", "90"])
    run(["ip", "rule", "add", "from", LAN_CIDR, "lookup", TABLE, "priority", "100"])
    run(["ip", "route", "replace", "blackhole", "default", "table", TABLE])
    ensure_chain("iptables", "filter", "GATEWAY", "FORWARD")
    run(["iptables", "-A", "GATEWAY", "-i", interface, "-o", "gw0", "-j", "ACCEPT"])
    run(
        [
            "iptables",
            "-A",
            "GATEWAY",
            "-i",
            "gw0",
            "-o",
            interface,
            "-m",
            "conntrack",
            "--ctstate",
            "RELATED,ESTABLISHED",
            "-j",
            "ACCEPT",
        ]
    )
    run(["iptables", "-A", "GATEWAY", "-i", interface, "-j", "REJECT", "--reject-with", "icmp-net-unreachable"])
    ensure_chain("iptables", "mangle", "GATEWAY_MSS", "FORWARD")
    run(
        [
            "iptables",
            "-t",
            "mangle",
            "-A",
            "GATEWAY_MSS",
            "-p",
            "tcp",
            "--tcp-flags",
            "SYN,RST",
            "SYN",
            "-j",
            "TCPMSS",
            "--clamp-mss-to-pmtu",
        ]
    )
    run(["ip6tables", "-N", "GATEWAY6"], check=False)
    run(["ip6tables", "-F", "GATEWAY6"], check=False)
    probe = run(["ip6tables", "-C", "FORWARD", "-j", "GATEWAY6"], check=False)
    if probe.returncode != 0:
        run(["ip6tables", "-I", "FORWARD", "1", "-j", "GATEWAY6"], check=False)
    run(["ip6tables", "-A", "GATEWAY6", "-i", interface, "-j", "REJECT"], check=False)


def open_route():
    run(["ip", "route", "replace", "default", "dev", "gw0", "table", TABLE])


def close_route():
    run(["ip", "route", "replace", "blackhole", "default", "table", TABLE], check=False)


def ensure_address(interface):
    run(["ip", "addr", "replace", f"{LAN_IP}/24", "dev", interface], check=False)
    run(["ip", "link", "set", interface, "up"], check=False)


def spawn(args):
    process = subprocess.Popen(args)
    CHILDREN.append(process)
    return process


def stop_children():
    for process in CHILDREN:
        if process.poll() is None:
            process.terminate()
    deadline = time.time() + 5
    for process in CHILDREN:
        remaining = max(0, deadline - time.time())
        try:
            process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            process.kill()


def cleanup(interface):
    stop_children()
    close_route()
    delete_rules()
    for network in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "100.64.0.0/10", "169.254.0.0/16"):
        while True:
            completed = run(["ip", "rule", "del", "from", LAN_CIDR, "to", network, "lookup", "main", "priority", "90"], check=False)
            if completed.returncode != 0:
                break
    for command, table, chain, parent in (
        ("iptables", "filter", "GATEWAY", "FORWARD"),
        ("iptables", "mangle", "GATEWAY_MSS", "FORWARD"),
        ("ip6tables", "filter", "GATEWAY6", "FORWARD"),
    ):
        run([command, "-t", table, "-D", parent, "-j", chain], check=False)
        run([command, "-t", table, "-F", chain], check=False)
        run([command, "-t", table, "-X", chain], check=False)
    if interface:
        run(["ip", "link", "set", interface, "down"], check=False)


def wait_for_interface(name, process, seconds=20):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if Path(f"/sys/class/net/{name}").exists():
            return
        if process.poll() is not None:
            fail(f"{name} did not appear because the process exited.")
        time.sleep(0.5)
    fail(f"{name} did not appear.")


def tcp_reachable(host, port, seconds=8):
    try:
        with socket.create_connection((host, int(port)), seconds):
            return ""
    except OSError as exc:
        return str(exc)


def prove_tunnel(address):
    say("s5: checking that the VM and the VPS exchange packets.")
    blocked = tcp_reachable(address, 443)
    if blocked:
        fail(
            "s5: the VM cannot open TCP to "
            f"{address}:443 after NordVPN disconnects. {blocked}. "
            "The tunnel has no path to the VPS on the normal uplink."
        )
    completed = run(
        [
            "curl",
            "-4",
            "--interface",
            LAN_IP,
            "--max-time",
            "25",
            "-o",
            "/dev/null",
            "-sS",
            "-w",
            "%{http_code}",
            "https://example.com/",
        ],
        check=False,
        timeout=40,
    )
    code = (completed.stdout or "").strip()
    detail = (completed.stderr or "").strip()
    if completed.returncode == 0 and code.isdigit() and 200 <= int(code) < 400:
        say(f"s5: the tunnel exchanged packets. The probe returned HTTP {code}.")
        return
    fail(
        "s5: the VM and VPS did not exchange packets. "
        f"The probe returned {code or 'no status'}."
        + (f" {detail}" if detail else "")
    )


def supervise(interface, client_config, hostapd_config, dnsmasq_config, on_ready):
    sing = spawn(["sing-box", "run", "-c", str(client_config)])
    wait_for_interface("gw0", sing)
    open_route()
    run(["ip", "link", "set", interface, "down"], check=False)
    hostapd = spawn(["hostapd", str(hostapd_config)])
    time.sleep(1)
    if hostapd.poll() is not None:
        fail("hostapd exited. The USB adapter may not be in AP mode, or the VM does not own it.")
    ensure_address(interface)
    dnsmasq = spawn(["dnsmasq", "-k", "-C", str(dnsmasq_config)])
    time.sleep(1)
    if dnsmasq.poll() is not None:
        fail("dnsmasq exited. Another DHCP server may already be bound to the adapter.")
    on_ready()
    failures = 0
    healthy = 0
    while True:
        failed = False
        if sing.poll() is not None:
            failed = True
            say("Tunnel process stopped. Phone traffic is blocked until it returns.")
            close_route()
            sing = spawn(["sing-box", "run", "-c", str(client_config)])
            wait_for_interface("gw0", sing)
            open_route()
        if hostapd.poll() is not None:
            failed = True
            say("Access point stopped. Starting it again.")
            hostapd = spawn(["hostapd", str(hostapd_config)])
        if dnsmasq.poll() is not None:
            failed = True
            ensure_address(interface)
            dnsmasq = spawn(["dnsmasq", "-k", "-C", str(dnsmasq_config)])
        if failed:
            healthy = 0
            failures += 1
            if failures > 5:
                fail("The access point or tunnel stopped repeatedly.")
        else:
            healthy += 1
            if healthy >= 3:
                failures = 0
        ensure_address(interface)
        time.sleep(2)


def step_index(name):
    order = ["s1", "s2", "s3", "s4", "s5", "s6"]
    if name not in order:
        fail("Unknown step. Use s0, s1, s2, s3, s4, s5, s6, s-stop-vm, or s-destroy-vps.")
    return order.index(name)


def prepare_vm(settings):
    interface = choose_interface(settings["wifi_interface"])
    if not supports_ap(interface):
        fail(f"{interface} has no AP mode in this VM. The kernel driver is missing or the adapter cannot host an access point.")
    say(f"s1: USB access point interface is {interface}.")
    run(["rfkill", "unblock", "all"], check=False)
    return interface


def saved_address(state):
    address = state.get("address") or ""
    if not address or not state.get("private_key") or not state.get("uuid"):
        fail("There is no saved VPS. Run ./init.sh s2 before starting the tunnel.")
    return address


def main():
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        fail("Run this container as root so it can configure the adapter and routing.")
    if env("GATEWAY_STEP").lower() in {"destroy", "s-destroy-vps"}:
        destroy_vps()
        return
    start = env("GATEWAY_FROM", "s1").lower() or "s1"
    if start == "s0":
        start = "s1"
    begin = step_index(start)
    settings = load_settings()
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    state = ensure_identity(load_state(), settings["sni"])
    interface = prepare_vm(settings)
    if begin <= step_index("s1"):
        say("s1: the VM is ready for tunneling.")
    nord_held = False
    data_plane = False
    # BitLaunch needs the VM inside NordVPN to reach its API. A user-supplied
    # VPS needs it only when VM_NEED_TUNNEL=true (VM_NEED_TUNNEL is then also
    # honoured for s0/s2/s3 in init.sh). Tunnel data plane is unaffected.
    need_vm_nord = settings["vps_mode"] == "bitlaunch" or settings["vm_tunnel"]
    try:
        if need_vm_nord and begin <= step_index("s3"):
            connect_vm_nordvpn(settings)
            nord_held = True
        if begin <= step_index("s2"):
            acquire_vps(settings, state)
        elif begin <= step_index("s3"):
            saved_address(state)
        if begin <= step_index("s3"):
            configure_vps(settings, state)
        if need_vm_nord:
            disconnect_vm_nordvpn()
        nord_held = False
        address = saved_address(state)
        say("s4: NordVPN is disconnected. Starting the tunnel.")
        client = reality_client_config(state, settings["sni"], address, settings["dns"])
        client_path = RUN_DIR / "client.json"
        client_path.write_text(json.dumps(client, indent=2) + "\n")
        os.chmod(client_path, 0o600)
        checked = run(["sing-box", "check", "-c", str(client_path)], check=False)
        if checked.returncode != 0:
            fail("Local tunnel config is invalid.\n" + (checked.stderr or checked.stdout or ""))
        data_plane = True
        install_firewall(interface)
        hostapd_config = write_hostapd(interface, settings)
        dnsmasq_config = write_dnsmasq(interface, settings["dns"])
        region = state.get("region_name") or state.get("region_id") or settings["region_query"] or address
        summary = "\n".join(
            [
                "",
                "GO",
                f"Wi-Fi name: {settings['ssid']}",
                "Wi-Fi password: value of WIFI_PASSWORD in .env",
                f"DNS: {', '.join(settings['dns'])}",
                f"VPS address: {address}",
                f"Region: {region}",
                {
                    "nordvpn": "A phone that joins this Wi-Fi reaches the internet from the VPS NordVPN exit.",
                    "oxylabs": "A phone that joins this Wi-Fi reaches the internet from the VPS Oxylabs exit.",
                    "direct": "A phone that joins this Wi-Fi reaches the internet from the VPS address.",
                }[settings["vps_exit"]],
                "The phone tunnel uses the VM's normal uplink.",
                "",
            ]
        )

        def on_ready():
            if begin <= step_index("s5"):
                prove_tunnel(address)
            say("s6: tunnel is up.")
            say(summary)

        stopping = {"interface": interface}

        def handle_stop(signum, _frame):
            say("Stopping.")
            cleanup(stopping["interface"])
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, handle_stop)
        signal.signal(signal.SIGINT, handle_stop)
        supervise(interface, client_path, hostapd_config, dnsmasq_config, on_ready)
    finally:
        if nord_held:
            disconnect_vm_nordvpn()
        if data_plane:
            cleanup(interface)


if __name__ == "__main__":
    main()
