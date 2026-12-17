# Wii + GL.iNet Router + Tailscale FTP Setup Guide

This guide documents how to configure a Nintendo Wii running **Slippi Nintendont**, a **GL.iNet travel/venue router** (e.g., GL-BE3600, GL-AX1800), **Tailscale**, and **`slippi-replay-hosting-server`** so replays stream live over FTP to a local or remote server.

---

## Architecture & Traffic Flow

```text
┌──────────────────────┐
│     Nintendo Wii     │  2.4 GHz Wi-Fi (802.11b/g, WPA2-PSK AES)
│  192.168.x.x (DHCP)  │  Connects to FTP server's Tailscale IP (100.x.y.z:2121)
└──────────┬───────────┘
           │ LAN (br-lan)
           ▼
┌──────────────────────┐
│    GL.iNet Router    │  <router-lan-ip> (LAN) / 100.a.b.c (tailscale0)
│ (GL-BE3600/GL-AX1800)│  Forwards br-lan -> tailscale0 WITH MASQUERADE (SNAT)
└──────────┬───────────┘
           │ Tailscale tunnel (src = 100.a.b.c)
           │ Tailscale ACL allows ONLY ports 2121 & 22100-22199
           ▼
┌──────────────────────┐
│ Replay Hosting Server│  100.x.y.z (tailscale0)
│  Docker `ftp` service│  Control: 0.0.0.0:2121
│                      │  Passive: 0.0.0.0:22100-22199
│                      │  FTP_MASQUERADE_ADDRESS=100.x.y.z
└──────────────────────┘
```

### Why Router SNAT (`MASQUERADE`) Is Required
1. The Wii cannot run Tailscale natively; it sends packets destined for `100.x.y.z` to its default LAN gateway (the router's LAN IP).
2. Tailscale ACLs lock the venue router down so **only the router's own `100.a.b.c` Tailscale IP** is permitted to reach the FTP ports (`2121` and `22100-22199`).
3. Therefore, the GL.iNet router **must** both forward `br-lan -> tailscale0` and apply `MASQUERADE` (SNAT) on `tailscale0` so traffic arrives at the server from the router's `100.a.b.c` address.

---

## 1. GL.iNet Router Wi-Fi Settings (Wii Compatibility)

The Wii's 2006 wireless hardware only supports legacy 2.4 GHz standards. In the GL.iNet Admin Panel (`http://<router-lan-ip>` -> **Wireless**), configure the 2.4 GHz network as follows:

| Setting | Required Value | Notes |
| :--- | :--- | :--- |
| **Band** | **2.4 GHz** | Disable Smart Connect / Band Steering, or give 2.4 GHz a dedicated SSID. |
| **Wi-Fi Mode** | **`802.11b/g/n` mixed** | Must include `802.11b/g` (`n`-only or `ax`-only will not work). |
| **Wi-Fi Security** | **`WPA2-PSK` (AES)** | **Do not use `WPA2-PSK/WPA3-SAE` mixed mode** — disable WPA3 and PMF (`802.11w`). |
| **Channel Width** | **`20 MHz`** | Avoid `40 MHz` or `20/40 MHz` auto on crowded venue spectrum. |
| **Channel** | **`1`–`11`** | North American / Japanese Wiis cannot see channels `12`–`14`. |
| **SSID Visibility** | **Shown (Visible)** | Avoid hidden SSIDs; use standard ASCII characters and an 8–63 char password. |
| **AP Isolation** | **OFF (Disabled)** | Keep client/AP isolation off on the network used by the Wiis (if LAN debugging is needed). |
| **DHCP** | **Enabled (IPv4)** | The Wii does not support IPv6. |

---

## 2. GL.iNet Tailscale & OpenWrt Firewall Setup

1. Open the GL.iNet Admin Panel (`http://<router-lan-ip>`).
2. Go to **Applications -> Tailscale**, enable Tailscale, and bind/authenticate the router to your tailnet.
3. Note the router's assigned Tailscale IP (`100.a.b.c`).

> **Firmware Difference (`GL-BE3600` vs. `GL-AX1800`):**
> Newer GL.iNet firmware builds (such as on the GL-BE3600) automatically create `lan -> tailscale0` forwarding and masquerade rules. Older OpenWrt/QSDK firmware builds (such as on the GL-AX1800) often **do not** forward or masquerade outbound `br-lan -> tailscale0` traffic by default, causing Wii FTP connections to silently time out.

Configure outbound LAN -> Tailscale SNAT using **Option A** (recommended) or **Option B**:

### Option A: LuCI Firewall Zones (Recommended & Persistent)
Works on both `fw3` (`iptables`) and `fw4` (`nftables`) OpenWrt builds and survives reboots and Tailscale restarts:

1. In GL.iNet Admin, go to **System -> Advanced Settings** and open **LuCI** (log in with your router admin password).
2. Navigate to **Network -> Firewall -> Zones**.
3. Edit the **`tailscale`** zone (or click **Add** to create one if missing):
   - **Name:** `tailscale`
   - **Input:** `ACCEPT` (or `REJECT`)
   - **Output:** `ACCEPT`
   - **Forward:** `REJECT`
   - **Masquerading:** **Checked (`ON`)**
   - **MSS clamping:** **Checked (`ON`)**
   - **Advanced Settings -> Covered devices:** select `tailscale0`
4. Edit the **`lan`** zone:
   - Under **Inter-Zone Forwarding -> Allow forward to destination zones**, add **`tailscale`**.
5. Click **Save**, then **Save & Apply**.

### Option B: SSH / LuCI Custom Rules (`iptables` / `fw3` Routers like GL-AX1800)
To apply immediately over SSH (`ssh root@<router-lan-ip>`) or persist via LuCI (**Network -> Firewall -> Custom Rules**):

```sh
iptables -I FORWARD -i br-lan -o tailscale0 -j ACCEPT
iptables -I FORWARD -i tailscale0 -o br-lan -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
iptables -t nat -I POSTROUTING -o tailscale0 -j MASQUERADE
```

---

## 3. Tailscale ACL Configuration

In the [Tailscale Admin Console](https://login.tailscale.com/admin/acls/file), map each router and server in `hosts` and restrict the venue routers so they can **only** reach the FTP control port (`2121`) and passive port range (`22100-22199`):

```jsonc
{
	"tagOwners": {
		"tag:trusted":    ["autogroup:admin"],
		"tag:restricted": ["autogroup:admin"],
	},

	"hosts": {
		// Add one entry per device: your FTP server(s) and each venue router.
		"ftp-server":   "100.x.y.z",  // Tailscale IP of the machine running slippi-replay-hosting-server
		"venue-router": "100.a.b.c",  // Tailscale IP of the GL.iNet router
	},

	"grants": [
		// Keep empty so grants do not override ACL port restrictions
	],

	"acls": [
		// Allow venue routers ONLY into the FTP control & passive ports.
		// List every router alias in `src`; point `dst` at each FTP server it may reach.
		{
			"action": "accept",
			"src":    ["venue-router"],
			"dst": [
				"ftp-server:2121",
				"ftp-server:22100-22199",
			],
		},

		// Allow trusted devices full access
		{
			"action": "accept",
			"src":    ["tag:trusted"],
			"dst":    ["*:*"],
		},
	],
}
```

**Checklist when adding or swapping a router:**
1. Authenticate the router in Tailscale and copy its `100.x.y.z` IP.
2. Add or update its entry in `hosts` in the Tailscale ACL policy.
3. Add its host alias to `src` in the FTP `acls` rule.

---

## 4. Replay Hosting Server Setup (`slippi-replay-hosting-server`)

### 1. Configure `.env`
Ensure the FTP settings in `.env` match the **Tailscale IP of the machine running Docker**:

```dotenv
FTP_ENABLED=true
FTP_HOST=0.0.0.0
FTP_PORT=2121
FTP_PASSIVE_PORTS=22100-22199
FTP_MASQUERADE_ADDRESS=100.x.y.z   # Set to THIS server's Tailscale IP
FTP_MAX_CONNECTIONS=256
FTP_MAX_CONNECTIONS_PER_IP=128
FTP_ACK_REPEATER_ENABLED=true
```

> **Important:** `FTP_MASQUERADE_ADDRESS` is the IP returned in FTP `227 Entering Passive Mode (...)` replies. Always update it when switching between servers (e.g., a venue server vs. a local test laptop), then recreate the `ftp` container:
> ```bash
> docker compose up -d ftp
> ```

### 2. Host Firewall Check
Ensure the server's OS firewall allows inbound TCP `2121` and `22100-22199` from `tailscale0` to Docker:
- **Fedora Workstation (`firewalld`):** Allowed out of the box when the default `FedoraWorkstation` zone permits `1025-65535/tcp` and `forward: yes`.
- **Ubuntu/Debian (`ufw`):** If UFW + `ufw-docker` is active, explicitly allow traffic arriving on `tailscale0`:
  ```bash
  sudo ufw allow in on tailscale0 to any port 2121 proto tcp
  sudo ufw allow in on tailscale0 to any port 22100:22199 proto tcp
  ```

### 3. Generate an Uploader Collection Token
1. Log into the web UI (or API) with an `uploader` or `superuser` account.
2. Generate a **collection API token** (must be **30 characters or fewer** so it fits in Nintendont's 32-byte `ftp_password` field with NUL termination).

---

## 5. Wii Configuration (`slippi_console.dat` & Nintendont)

### 1. Wii Wi-Fi Profile
In **Wii Options -> Wii Settings -> Internet -> Connection Settings**, configure Connection 1 for the GL.iNet 2.4 GHz SSID (`WPA2-PSK (AES)`).
*(Alternatively, write the Wi-Fi profile with `slippi-wiiconf`.)*

### 2. `slippi_console.dat` FTP Settings
Slippi Nintendont reads `/slippi_console.dat` from the root of the SD card or USB drive:

| Field | Required Value | Notes |
| :--- | :--- | :--- |
| `nickname` | Console label (e.g., `Station 1`) | Embedded in replay filenames and metadata. |
| `ftp_enabled` | `1` | Enables live FTP replay streaming & fallback upload. |
| `ftp_server` | **`100.x.y.z`** (Server Tailscale IP) | **Must be a dotted IPv4 address** — Nintendont parses raw IPv4 octets without DNS resolution, so MagicDNS hostnames will fail. |
| `ftp_port` | `2121` | Matches `FTP_PORT` in `.env`. |
| `ftp_username` | Your server account username | Account that owns the collection API token. |
| `ftp_password` | Raw API token string | Max 30 chars. |
| `ftp_directory` | `/` (or `<repo-dir>`) | `/` works automatically if the token is scoped to a single repository. |

You can inspect or batch-update `slippi_console.dat` across SD/USB drives using `scripts/batch_patch_wii_ftp_password.py`:

```bash
# Inspect current FTP server IP and token on mounted SD/USB card(s)
python3 scripts/batch_patch_wii_ftp_password.py \
  --root /run/media/$USER --show-ip --show-token

# Point SD/USB card(s) to a specific server Tailscale IP and token
python3 scripts/batch_patch_wii_ftp_password.py \
  --root /run/media/$USER \
  --new-ip 100.x.y.z \
  --new-token "<collection_api_token>"
```

### 3. Nintendont Loader Settings
In Slippi Nintendont's settings menu (press `B` before booting Melee), confirm:
- **Slippi Replays:** `Yes` (optional if streaming without USB, required if you want local USB backup + post-game full-file fallback)
- **Slippi Networking:** `Yes`
- **Slippi FTP:** `Yes`

---

## 6. Verification & Troubleshooting

### Step-by-Step Verification

1. **Verify the Wii is associated and Slippi Nintendont's network stack is up** (from a machine on the same LAN as the GL.iNet router):
   ```bash
   ping -c 3 <wii-lan-ip>
   nc -zv -w 3 <wii-lan-ip> 51441
   ```
   Port `51441` accepting a TCP connection confirms the Wii booted Melee with an active IP.

2. **Verify the FTP server is reachable over Tailscale** (from another Tailscale peer):
   ```bash
   nc -zv -w 3 <server-tailscale-ip> 2121
   ```
   Connecting should return `220 pyftpdlib ... ready.`.

3. **Watch live FTP ingest logs while starting a Melee match:**
   ```bash
   docker compose logs -f ftp | grep -v "127.0.0.1"
   ```
   As soon as a match starts, you should see an incoming session from the **router's Tailscale IP** (`100.a.b.c`), `USER '<username>' logged in`, the `.meta.json` controller-metadata sidecar, and a live `STOR ...slpz` stream.

### Common Symptoms & Fixes

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| Wii pings on LAN and `51441` is open, **zero lines appear in `ftp` logs** | Router isn't forwarding/SNAT-ing `br-lan -> tailscale0`, router Tailscale is offline, ACL `RULE A` doesn't list the router, or `slippi_console.dat` has the wrong `ftp_server` IP | Enable `tailscale` zone **Masquerading** + `lan -> tailscale` forward in LuCI (Section 2), check `tailscale status`, verify ACL `hosts`/`acls`, and check `--show-ip` on `slippi_console.dat`. |
| `ftp` logs show `FTP session opened` and `USER logged in`, then **`PASV` / `STOR` hangs or times out** | `FTP_MASQUERADE_ADDRESS` in `.env` still points to a different host, or passive ports `22100-22199` are blocked by Tailscale ACL / host firewall | Update `FTP_MASQUERADE_ADDRESS` in `.env` to match the server's Tailscale IP and run `docker compose up -d ftp`; verify `22100-22199` in ACLs. |
| `ftp` logs show **`530 Authentication failed`** | Collection API token expired/revoked, wrong `ftp_username`, or token >30 chars was truncated in `slippi_console.dat` | Create/verify a collection token (<=30 chars) and re-patch `slippi_console.dat`. |
| Wii fails to connect to Wi-Fi or `51441` never opens | Router using WPA2/WPA3 mixed mode, PMF (`802.11w`), 5 GHz-only SSID, channel 12–14, or Wi-Fi wasn't on at boot (on older Nintendont builds) | Set 2.4 GHz strictly to `WPA2-PSK (AES)`, `20 MHz`, channel `1`–`11` (Section 1). |
