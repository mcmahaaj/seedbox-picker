<p align="center"><img src="pix.svg" width="180" alt="Pix the Plex Wizard"></p>

<h1 align="center">Seedbox Picker</h1>
<p align="center"><b>Pick it on your seedbox. Pix puts it in Plex.</b></p>

<p align="center">
  <a href="https://github.com/mcmahaaj/seedbox-picker/archive/refs/heads/main.zip"><b>⬇ Download Seedbox Picker (ZIP)</b></a>
</p>

> **New here? You don't need a GitHub account.** Three steps, on the Windows PC that runs Plex:
>
> 1. Click **[⬇ Download Seedbox Picker](https://github.com/mcmahaaj/seedbox-picker/archive/refs/heads/main.zip)**. A ZIP file lands in your Downloads folder.
> 2. Right-click the ZIP, choose **Extract All…**, and extract it to `C:\SeedboxPicker`.
> 3. Open that folder and double-click **start.bat**. Your browser opens and Pix walks you through the rest.
>
> Ignore the rest of this page (and the green **Code** button) unless you're curious. Stuck? See [If something goes wrong](#if-something-goes-wrong).

Seedbox Picker is a small web app for the Windows PC that runs Plex. You pick finished
downloads on your seedbox, and it copies **only those** into the right Plex folder.
Nothing is synced, and nothing you didn't choose gets copied. You use it from any browser
at home, including your phone.

<p align="center"><img src="docs/hero.png" alt="Seedbox Picker: Discover and Seedbox on the left, the Plex PC on the right" width="900"></p>

- **Discover:** see what's trending on your trackers and search them all at once (through Prowlarr).
  Click **Get** and it downloads on the seedbox, then lands in Plex by itself when it finishes.
- **Seedbox:** browse your seedbox, tick what you want, and press the big button.
  You can also drop `.torrent` files onto the page.
- **TV made easy:** shows and seasons go into `Show/Season 01` folders automatically.
- **Find what you have:** type a name in the Plex PC search box to see which drive a show or movie is on, even when a show's seasons are split across drives. Click a result (or a season) to send new downloads there.
- **Find missing episodes:** click 📺 Find missing episodes (or "missing eps?" on a show in the Plex PC search). It compares every show you have with its full list of aired episodes from TVmaze and lists the gaps by show and season. Click an episode or a season to search your trackers for it.
- **Find missing movies:** click 🎬 Missing movies in the Plex PC panel. Search for a film series, franchise, director or actor to see every one of their films and which you have, or click Check my collections: for every movie you have, it finds the rest of its series and its direct sequels and prequels, and lists what's missing. Film lists come from Wikidata (free, no account). Click Find on a movie to search your trackers for it.
- **Want list:** paste a Letterboxd or IMDb list to see what you don't have yet.
- **Your layout:** drag the ⠿ handle (or tap ↑ ↓) to stack the left panels in the order you like.
- **Updates itself:** a glowing button appears when there's a new version.
- **Keeps Plex running:** if Plex Media Server crashes, closes or freezes, it starts it again by itself (switch it off in ⚙ Settings).

**Safe by design:** it never deletes or changes anything on your seedbox, never overwrites
anything on your PC (files that already exist are skipped), only copies into the folders you
choose, and keeps your passwords in Windows Credential Manager, never in a file.

## See it in action

**Copy from your seedbox to Plex:** tick a file, press the button in the middle, and watch it land.

<p align="center"><img src="docs/transfer.gif" alt="Picking a file on the seedbox and copying it into the Movies library" width="820"></p>

**Get something new:** click **Get**, it downloads on your seedbox, then moves into Plex by itself when it's done.

<p align="center"><img src="docs/get.gif" alt="Getting a title from Discover; it downloads on the seedbox and then copies into Plex" width="820"></p>

**Setup takes a few minutes:** Pix walks you through it, and finds your Plex libraries for you.

<p align="center">
  <img src="docs/wiz_welcome.png" alt="Setup wizard welcome screen with Pix" width="410">
  <img src="docs/wiz_plex.png" alt="Setup wizard finding Plex libraries" width="410">
</p>

<sub>Screenshots use demo data with public-domain films.</sub>

## Works with

| | |
|---|---|
| **Seedbox connection** | FTPS, SFTP or FTP (any provider; Pix works out which one) |
| **Torrent app (optional)** | ruTorrent, qBittorrent, Deluge or Transmission, or none at all |
| **Search (optional)** | Any indexer you've added to Prowlarr |
| **Plex** | Any libraries: Movies, TV, Anime, Music, AudioBooks... |

## What you need

- A **Windows 10 or 11 PC that runs Plex Media Server** (Seedbox Picker runs on that PC).
- A **seedbox** account, with its server address, username and password (usually in your provider's welcome email),
  **or** a NAS or other computer at home running qBittorrent, Deluge or Transmission ([see below](#no-seedbox-using-qbittorrent-deluge-or-transmission-at-home)).
- That's all. Python gets installed for you if it's missing.

## No seedbox? Using qBittorrent, Deluge or Transmission at home

Seedbox Picker also works when your downloads happen on **another computer at home**, like a NAS
(Synology, QNAP, Unraid) or a spare PC or Raspberry Pi running qBittorrent, Deluge or Transmission.
It treats that computer as your "seedbox" and copies from it the same way.

> **Not supported yet:** a torrent app on the **same PC as Plex**. Seedbox Picker copies over
> SFTP or FTP, so the downloads need to be on a different machine.

**1. Turn on SFTP on the downloads computer** (this is how Seedbox Picker reads its files):

| Downloads computer | How to turn it on |
|---|---|
| **Synology** | Control Panel → **File Services** → **FTP** tab → tick **Enable SFTP service** (port 22). |
| **QNAP** | Control Panel → **Telnet / SSH** → tick **Allow SSH connection** and **Enable SFTP**. |
| **Unraid, Linux, Raspberry Pi** | Usually already on (it's SSH). If not: `sudo apt install openssh-server`. |
| **Windows PC** | Settings → Apps → Optional features → **Add a feature** → **OpenSSH Server**, then start the "OpenSSH SSH Server" service. |

**2. Turn on your torrent app's web page** (optional, needed for **Get** and auto-copy):

| App | Where | Usual address |
|---|---|---|
| **qBittorrent** | Tools → Options → **Web UI** → tick **Web User Interface**, set a username and password | `http://192.168.1.20:8080` |
| **Deluge** | Preferences → **Plugins** → tick **WebUi** (default password `deluge`) | `http://192.168.1.20:8112` |
| **Transmission** | Edit → Preferences → **Remote** → tick **Allow remote access** | `http://192.168.1.20:9091` |

Swap `192.168.1.20` for the downloads computer's own address (on Windows run `ipconfig`; on a NAS
it's on the NAS's info page or your router's device list).

**3. In Pix's setup:**
- **Seedbox step:** server = that address (like `192.168.1.20`), protocol **SFTP**, port **22**, and the
  username and password you sign in to that computer with.
- **Torrent app step:** pick your app and paste the address from step 2.
- If Pix finds your torrent app but says it can't find finished downloads, open **Advanced: where things go on the seedbox** and set
  **Seedbox home folder** to the start of the path your app saves to that SFTP hides.
  On Synology that's usually `/volume1` (the app saves to `/volume1/downloads`, SFTP shows `/downloads`).

## Install (about 3 minutes)

> **Install it on the PC that runs Plex, not on your everyday PC.** That PC is always on, the
> copies go straight onto its drives, and Seedbox Picker can restart Plex if it crashes. Your other
> PCs and your phone just open it in a browser, so they can be off or away.

1. On the PC that runs Plex, **[download the ZIP](https://github.com/mcmahaaj/seedbox-picker/archive/refs/heads/main.zip)**.
2. Open your Downloads folder, **right-click the ZIP → Extract All…**, and extract it somewhere permanent,
   such as `C:\SeedboxPicker` (not inside Downloads). Don't run it from inside the ZIP without extracting.
3. Double-click **start.bat**.
   - If Windows says "Windows protected your PC", click **More info → Run anyway**.
   - If Python isn't installed, it offers to install it for you. Press **Y**.
4. Your browser opens, and **Pix the Plex Wizard** walks you through setup:
   1. **Seedbox:** paste your provider's welcome email (or type the server, username and password).
      Pix fills in the boxes and tests the connection.
   2. **Torrent app:** pick yours (or "Not sure") and paste its web address. You can skip this.
   3. **Plex:** if Plex runs on this PC, Pix finds your libraries and their folders by itself.
   4. **Search:** one click installs and connects Prowlarr on this same PC (recommended), or skip.
5. That's it. Seedbox Picker now runs in the background and starts with Windows.
   Open **http://localhost:8765**, or the address the last setup screen shows on your phone.

## If something goes wrong

- **The window says Python is missing, or the install fails:** install Python from
  [python.org/downloads](https://www.python.org/downloads/). On the first installer screen, tick
  **Add python.exe to PATH**, then double-click `start.bat` again.
- **"Windows protected your PC":** click **More info → Run anyway**. It shows because the app isn't from the Microsoft Store.
- **The browser didn't open:** go to **http://localhost:8765** yourself.
- **Still stuck:** open an [issue](https://github.com/mcmahaaj/seedbox-picker/issues) and attach `app.log` from the app folder
  (it never contains your passwords).

## Use it from your phone or another computer

**At home only:** open the address from the last setup screen (like `http://192.168.1.50:8765`).
If it doesn't load, allow Python through Windows Firewall on **Private networks** on the Plex PC.

**Anywhere (recommended), with Tailscale.** Tailscale is a free app that links your own devices
privately. Nothing is opened to the internet: never forward a router port and never turn on
Tailscale Funnel.

1. **Set a PIN.** On the Plex PC, open Seedbox Picker → **⚙ Settings → Phone & remote access**,
   type a PIN (6+ characters) and click **Save**. Tailscale devices are locked out until you do.
2. **Install Tailscale on the Plex PC** from [tailscale.com/download](https://tailscale.com/download)
   and sign in. Then right-click its tray icon → **Preferences → Run unattended** (keeps it on after a restart).
3. **Stop it from expiring:** at [login.tailscale.com/admin/machines](https://login.tailscale.com/admin/machines),
   click **…** next to the Plex PC → **Disable key expiry**.
4. **Let Tailscale devices in.** On the Plex PC, right-click Start → **Terminal (Admin)** and paste:
   ```
   New-NetFirewallRule -DisplayName "Seedbox Picker (Tailscale)" -Direction Inbound -Protocol TCP -LocalPort 8765 -RemoteAddress 100.64.0.0/10 -Action Allow
   ```
   This allows only your Tailscale devices, on this one port.
5. **Install Tailscale on your phone and other PCs**, signed in to the same account.
6. **One bookmark for everything:** find the Plex PC's Tailscale address (starts with `100.`, shown in
   the Tailscale app). Bookmark `http://<that address>:8765` on every device. It works at home and away.
   On a phone, choose **Add to Home Screen**. Enter your PIN once per device.

Doesn't load? Check Tailscale says Connected on both devices. A VPN app on the Plex PC
(Surfshark, NordVPN...) can block Tailscale: turn it off there, or use its split tunneling for Tailscale.

**Who can reach it:** the app only answers the Plex PC itself, your home network and your
Tailscale devices. Anything from the public internet is refused, even if a router port is
forwarded by mistake. With a PIN set, every device except the Plex PC must enter it (once a
month per device), and 5 wrong PINs lock that device out for 15 minutes.

## Search (Prowlarr)

Keep Prowlarr **on the Plex PC too**, so search works when your other PCs are off.

1. In **⚙ Settings**, click **⚡ Set up Prowlarr for me**. It installs Prowlarr (or finds it) and connects it.
2. Open Prowlarr at http://localhost:9696 on the Plex PC, go to **Indexers → Add Indexer**
   and add the sites you use. They show up in Seedbox Picker by themselves.

Already have Prowlarr on another PC? Move it: in that Prowlarr, **System → Backup → Backup Now**
and download the file. Then in the new Prowlarr on the Plex PC, **System → Backup → Restore**.
Afterwards, copy the API key from **Settings → General** into Seedbox Picker's ⚙ Settings, with the
address `http://127.0.0.1:9696`. (The restore changes the key.)

Prowlarr only talks to the sites you add to it, over HTTPS. Downloads always happen on your
seedbox, not on your PC.

## Everyday stuff

- **Stop it:** run `stop.bat`. **Start it again:** run `start.bat`.
- **Password changed:** run `start.bat --reset-password`.
- **Settings:** most are in **⚙ Settings** on the page. Everything else is in `config.json`
  in the app folder (stop the app, edit, start it again). To redo setup, stop the app and delete `config.json`.
- **Updates:** click the glowing **Update** button when it appears. Updates only replace the app's
  own files, never your settings or passwords. If a copy is running, the update waits until it finishes.
- **Log:** `app.log` in the app folder.
- Copies run one at a time and show as `name.partial` until complete, so Plex never sees a half-copied
  file. A copy won't start unless the drive has room plus 1 GB to spare.

## Responsible use

Seedbox Picker is a file manager for your own seedbox and your own media library. It doesn't
come with, point to, or recommend any content or sites. You're responsible for what you download
and copy with it: use it only for media you have the right to, and follow the laws where you live
and the terms of your seedbox provider and any site you use.

## License

[MIT](LICENSE). Pix the Plex Wizard is an original mascot made for this project.
