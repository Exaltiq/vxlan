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

Clone this repository on the VM. `init.sh` installs the USB adapter modules and Docker, then starts the gateway. The first run creates `.env` and stops so the secrets can be filled in. Run it again after that.

`VM_NEED_TUNNEL=true` installs NordVPN on the VM from the bundled package, or skips that install when the same version or a newer one is already there. The VM connects only while BitLaunch or the VPS setup needs it. `VM_NORDVPN_CONNECT` is the country or server, such as `Netherlands` or `uk715`. It tries NordWhisper, then OpenVPN TCP, switching after every 10 failures, and stops after 20 failures so the country can be changed. NordVPN is disconnected before Wi-Fi starts. Leave the flag false and the VM does not start NordVPN.

```bash
sudo ./init.sh
```

Set `BITLAUNCH_TOKEN`, `BITLAUNCH_REGION`, `WIFI_PASSWORD`, and `NORDVPN_TOKEN`. `BITLAUNCH_HOST_ID=4` is BitLaunch's own host. Use `0`, `1`, or `2` for DigitalOcean, Vultr, or Linode.

`NORDVPN_TOKEN` is an access token from Nord Account, under NordVPN. It is shown once. Only the VPS logs in with it. `NORDVPN_CONNECT` is optional: a country or server such as `Netherlands` or `uk715`. Leave it empty and NordVPN picks a recommended server. `logout` without `--persist-token` expires the token.

`VPS_NEED_TUNNEL=false` means the VPS connects to neither NordVPN nor Oxylabs, and a website sees the BitLaunch address. When the flag is not false, set both `OXYLABS_USERNAME` and `OXYLABS_PASSWORD` and the VPS sends phone traffic out through that Oxylabs proxy instead of NordVPN. The username is the proxy user from the Oxylabs dashboard, such as `customer-USERNAME` or `customer-USERNAME-cc-US`. `OXYLABS_HOST` and `OXYLABS_PORT` default to the residential endpoint `pr.oxylabs.io:7777`. Leave the Oxylabs username and password empty and the VPS logs in to NordVPN with `NORDVPN_TOKEN`. The VPS installs that client from Nord's online repository. If it is already installed, the VPS updates it or keeps the current package. Oxylabs is the online proxy in the sing-box config, so there is no Oxylabs package. The VPS NordVPN client starts on NordWhisper. After every 10 failed attempts it switches protocol, in order: NordWhisper, OpenVPN TCP, OpenVPN UDP, then back to NordWhisper.

On first boot the VPS applies the exit chosen above, then opens the tunnel. A later start updates an existing VPS over SSH.

A phone joins the Wi-Fi. The VM sends that traffic through the Reality tunnel over its normal NAT uplink. The VPS accepts them on its public address. From there the phone's traffic goes out through Oxylabs, through the VPS NordVPN connection, or straight from the VPS address, following the env choice.

When the VPS itself uses NordVPN, it keeps a separate route for packets from its public address. SSH and the tunnel port stay on that address, while connections the VPS opens itself follow the NordVPN default route. Reverse-path filtering is set to loose, because a strict check drops packets that arrive on the public interface once the default route has moved to NordLynx. Ports 22 and 443 are allowlisted so the NordVPN firewall does not close them.

## Use your own VPS instead of BitLaunch

Create an Ubuntu 22.04/24.04 VPS yourself (DigitalOcean, Hetzner, Vultr, …) and give its address. The gateway then only connects to that ready server over SSH — no `app.bitlaunch.io` call, no server is created, and `s-stop-vm` / `s-destroy-vps` never destroy it:

```bash
sudo ./init.sh s2 --vps-ip 203.0.113.10 --vps-password 'your-password' -d
# or, with a key already on this VM:
sudo ./init.sh s2 --vps-ip 203.0.113.10 --vps-key /home/user/id_ed25519 -d
```

`--vps-user` (default `root`) and `--vps-port` (default `22`) are optional. The flags are saved to `.env` as `VPS_MODE=external`, `VPS_IP`, and `VPS_SSH_*`, so later steps and restarts keep using the same VPS; remove `VPS_IP` from `.env` to return to BitLaunch. In this mode `s2` only records the address and `s3` pushes the same sing-box setup over SSH. `BITLAUNCH_TOKEN` / `BITLAUNCH_REGION` are not required. `VM_NEED_TUNNEL=true` still makes the VM connect to NordVPN for `s2`/`s3`; leave it `false` and the VM goes straight to the VPS on its normal uplink. Requirements: SSH access to the VPS (password or key), `systemd`, and ports 22 and 443 open.

`s-stop-vm` / `s-destroy-vps` never delete your VPS, but they do remove the gateway setup from it over SSH — sing-box (stopped, disabled, uninstalled), the NordVPN client and connection, the `gateway-uplink` route and `rp_filter` change, and the gateway config files — then clear the local gateway state. The next `s2` treats the server as fresh, exactly as with a newly created BitLaunch VPS.

The first start spends BitLaunch balance and waits until the new server has an address. Later starts reuse `BITLAUNCH_SERVER_NAME`. Change that name when you want a second server. The tunnel keys live in the `gateway-state` volume; removing that volume makes an existing VPS unusable until it is rebuilt.

When the log prints `GO`, join the printed Wi-Fi name from the phone and use `WIFI_PASSWORD`.

`REALITY_SNI` is the public site name the tunnel presents. Pick a large site that still answers ordinary HTTPS, and that the VPS can reach. The tunnel endpoint is the BitLaunch address. The address a website sees is the Oxylabs exit, the VPS NordVPN exit, or the BitLaunch address, depending on the VPS exit.
# vxlan
