# Phone gateway

An Ubuntu Server VM hosts a USB Wi-Fi access point. Phones that join it reach the internet from a BitLaunch VPS in the region set in `.env`. The VM creates that VPS, installs the tunnel on first boot, and reuses it the next time the container starts.

The VM needs a normal NAT adapter. That NAT path uses the laptop's internal Wi-Fi and is only the uplink. The USB adapter is a second interface and belongs to the VM alone.

## Give the USB adapter to the VM

A USB device has one owner. Once VirtualBox attaches it to the VM, it disappears from the laptop.

1. Install the VirtualBox Extension Pack that matches your VirtualBox version. USB 2.0 and USB 3.0 filters come from that pack.
2. On a Linux laptop, add your user to the VirtualBox group and sign out once:

   ```bash
   sudo usermod -aG vboxusers "$USER"
   ```

3. Power the VM off. Open Settings → USB → Enable USB Controller → USB 3.0 (xHCI).
4. Plug in the adapter. On the laptop run `lsusb` and note the ID, for example `2357:011e`.
5. Add a USB device filter. Set it to that vendor and product ID.
6. Start the VM, then plug the adapter in if it was unplugged. If the laptop still has it, use the VM window menu Devices → USB and select the adapter so the check mark is on the VM.

Inside the VM:

```bash
lsusb
ip link
```

`lsusb` shows the adapter. `ip link` should show a wireless interface such as `wlx...`. If the device is listed by `lsusb` and no wireless interface appears:

```bash
sudo apt update
sudo apt install -y "linux-modules-extra-$(uname -r)"
sudo reboot
```

Leave the VM's virtual NIC on NAT. Do not pass the laptop's internal Wi-Fi card through.

## Run it

Clone this repository on the VM. `init.sh` installs the USB adapter modules and Docker, connects NordVPN, and starts the gateway. NordVPN on the VM stays up only while the BitLaunch VPS is created or updated. The gateway disconnects it before phones use the tunnel. The first run creates `.env` and stops so the secrets can be filled in. Run it again after that.

```bash
sudo ./init.sh
```

Set `BITLAUNCH_TOKEN`, `BITLAUNCH_REGION`, `WIFI_PASSWORD`, and `NORDVPN_TOKEN`. `BITLAUNCH_HOST_ID=4` is BitLaunch's own host. Use `0`, `1`, or `2` for DigitalOcean, Vultr, or Linode.

`NORDVPN_TOKEN` is an access token from Nord Account, under NordVPN. It is shown once. The VM uses it. `NORDVPN_CONNECT` is optional: a country or server such as `Netherlands` or `uk715`. Leave it empty and NordVPN picks a recommended server. `logout` without `--persist-token` expires the token.

The VPS exit is separate from the VM. `VPS_NEED_TUNNEL=false` means the VPS connects to neither NordVPN nor Oxylabs, and a website sees the BitLaunch address. When the flag is not false, set both `OXYLABS_USERNAME` and `OXYLABS_PASSWORD` and the VPS sends phone traffic out through that Oxylabs proxy instead of NordVPN. The username is the proxy user from the Oxylabs dashboard, such as `customer-USERNAME` or `customer-USERNAME-cc-US`. `OXYLABS_HOST` and `OXYLABS_PORT` default to the residential endpoint `pr.oxylabs.io:7777`. Leave the Oxylabs username and password empty and the VPS logs in to NordVPN with `NORDVPN_TOKEN`. Both sides on NordVPN need a plan that allows two devices.

Connect the VM to NordVPN before the gateway starts. The script installs the CLI from `third_party/nordvpn_6.1.1_amd64.deb` when it is missing, logs in with the token, and retries until the status is Connected. It starts on NordWhisper. After every 10 failed attempts it switches protocol, in order: NordWhisper, OpenVPN TCP, OpenVPN UDP, then back to NordWhisper. The VPS NordVPN exit uses that same rotation. The package is part of this project, so the VM does not download the NordVPN installer.

`sudo ./init.sh` runs that NordVPN connect, then `docker compose up --build`.

On first boot the VPS applies the exit chosen above, then opens the tunnel. A later start updates an existing VPS over SSH.

A phone joins the Wi-Fi. The VM sends that traffic through the Reality tunnel over its normal NAT uplink. The VPS accepts them on its public address. From there the phone's traffic goes out through Oxylabs, through the VPS NordVPN connection, or straight from the VPS address, following the env choice.

When the VPS itself uses NordVPN, it keeps a separate route for packets from its public address. SSH and the tunnel port stay on that address, while connections the VPS opens itself follow the NordVPN default route. Reverse-path filtering is set to loose, because a strict check drops packets that arrive on the public interface once the default route has moved to NordLynx. Ports 22 and 443 are allowlisted so the NordVPN firewall does not close them. The phone subnet `10.200.0.0/24` is allowlisted on the VM, and LAN discovery is on, so the access point still works.

The first start spends BitLaunch balance and waits until the new server has an address. Later starts reuse `BITLAUNCH_SERVER_NAME`. Change that name when you want a second server. The tunnel keys live in the `gateway-state` volume; removing that volume makes an existing VPS unusable until it is rebuilt.

When the log prints `GO`, join the printed Wi-Fi name from the phone and use `WIFI_PASSWORD`.

`REALITY_SNI` is the public site name the tunnel presents. Pick a large site that still answers ordinary HTTPS, and that the VPS can reach. The tunnel endpoint is the BitLaunch address. The address a website sees is the Oxylabs exit, the VPS NordVPN exit, or the BitLaunch address, depending on the VPS exit.
# vxlan
