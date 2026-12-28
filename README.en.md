# Stremio Kai Timeworn

[Português](README.md) · **English**

The look and features of [Stremio Kai](https://github.com/allecsc/Stremio-Kai) on **older LG TVs running webOS 3.x**, which can't run the official Stremio app.

Kai's AI plugins (SVP, VapourSynth, Anime4K) are left out because the TV can't handle them. Everything else was rebuilt for the TV's old browser, Chromium 38.

> **Unofficial** project, not affiliated with Stremio, Stremio Kai or LG. The app hosts no content: it only shows what the add-ons in **your** Stremio account provide.

> [!IMPORTANT]
> **For torrents you need a PC on the same network running [stremio-service](https://github.com/Stremio/stremio-service/releases).**
> The TV can't run Stremio's torrent engine: it only has ~200 MB of free storage and ~180 MB of spare memory, and its system is too old for the Stremio server. The PC downloads and the TV plays, so the PC has to stay on while you watch.
> Direct links (for example from a debrid service in your account) play without the PC.

![Home screen on the TV](docs/screenshot-home.png)

## Features

- **Your Stremio account:** sign in with a code (on your phone, at link.stremio.com) or with e-mail. Add-ons, library and "Continue watching" come from the account, and progress syncs back to it.
- **Kai look and feel:**
  - rotating Hero Banner, sourced from Cinemeta or MDBList;
  - dark or OLED theme;
  - Montserrat font;
  - ratings from several sources (IMDb, AniList; Rotten Tomatoes and Metacritic with an MDBList key);
  - synopses in the app's language and cast photos (with a TMDB key).
- **Source list like Kai on PC:**
  - direct (debrid) links first, then the other add-ons;
  - filter by add-on;
  - counter of add-ons still loading;
  - 4K, HDR, Dolby Vision and REMUX tags, plus a Mbps estimate.
- **Player:**
  - uses the TV's native player, with hardware decoding of H.264, HEVC and HDR10;
  - skips intros and outros (IntroDB and AniSkip);
  - automatic subtitles in your language, in Kai's style (Nata Sans), configurable;
  - audio track switching;
  - clock with "ends at";
  - next episode from the same source;
  - automatic reconnection if the video stalls.
- **Profiles:** a "Who's watching?" screen, each profile with its own Stremio account (separate history, library and preferences).
- **English and Portuguese:** follows the TV's language or can be picked in Settings → Idioma / Language.
- **Weekly anime calendar** (AniList).
- **Built for the TV:** remote and Magic Remote pointer navigation, and care for the little memory available (small images, lazy loading).
- **Updates from inside the app:** Settings → Check for update. On TVs with Homebrew Channel it installs by itself.

## Compatibility

| | |
|---|---|
| Tested | LG 43UJ6565 (2017), webOS 3.5, firmware 06.10.55 |
| Should work | other LG TVs with webOS 3.x or newer (untested) |
| Video | MP4/MKV with H.264 or HEVC. HDR10 yes; Dolby Vision only if the TV supports it |
| Network | Prefer Ethernet. The UJ6565's Wi-Fi measured ~30 Mbps: 4K REMUX won't play smoothly, 4K WEB-DL and 1080p will |

## How videos reach the TV

| Source type | Needs the PC? | How it works |
|---|---|---|
| **Torrent** | **Yes** | [stremio-service](https://github.com/Stremio/stremio-service/releases) runs on a PC on the same network, downloads the video and streams it to the TV. On the TV, use **Settings → Streaming server → Scan network**. The PC must stay on. |
| **Direct link** (debrid or HTTP) | No | If your account uses a debrid service (cloud download), the add-ons return direct HTTP links that the TV plays on its own. |

**Why can't the TV handle torrents by itself?** It has ~200 MB of free storage and ~180 MB of spare memory. A torrent needs room to store pieces of the video, and Stremio's engine needs a modern Node.js that webOS 3.x doesn't have. Trivial on a PC, impossible on the TV.

### Always-on server on a PC (optional)

[`tools/pc-server/`](tools/pc-server/) holds the PC side: the Stremio server running windowless and always on, with fixes for the TV, plus two optional services. One installer sets everything up.

**You need:** a Linux PC with systemd (Fedora, Ubuntu, Debian…), on the same network as the TV, with `python3` (3.8+), `ffmpeg`, `curl` and the [`stremio-service`](https://www.stremio.com/downloads) package installed.

```sh
git clone https://github.com/creachec/Stremio-Kai-Timeworn.git
cd Stremio-Kai-Timeworn
tools/pc-server/install.sh
```

Run it as your own user (not as root). It asks for the `sudo` password only for the system tweaks. To update, get the new version and run the installer again: changed files get a `.bak-<date>` copy before being replaced.

At the end the installer shows the PC's IP. Enter that IP in the TV app under **Settings → Streaming server**, or use **Scan network** there. Reserve that IP for the PC in your router (static DHCP) so it doesn't change.

What gets installed:

| Service | Port | What it does |
| --- | --- | --- |
| `stremio-server` | 11470 | The Stremio server, with TV fixes applied on every start (they survive package updates): a paused conversion lasts 1 h, subtitles keep their accents, every embedded subtitle track shows up, and top-of-screen lines stay at the top. |
| `kai-downloads` | 11481 | Downloads movies and shows to the PC to watch later. It has a page to request downloads from your phone (`http://PC-IP:11481/`), a "Downloaded on PC" addon for Stremio on PC and phone (`http://PC-IP:11481/manifest.json`), and adjusts each downloaded file so the TV plays it without conversion. It also measures the speed of several sources at once for the TV (how many: Settings > Sources). |
| `legendas-ia` | 11480 | Subtitle addon with AI translation (to Brazilian Portuguese). Installed only if [Ollama](https://ollama.com/) is on the PC (or with `--com-legendas`). |

System tweaks (with `sudo`; skip with `--sem-sudo`):

- **Home internet guard.** Torrents run with no connection limit, because films start much sooner that way. But many connections can fill the (NAT) table of the router or ISP and stall the whole home internet. So, with `nftables`, the `kai-net-guard` service watches the internet: if it fails for about 20 s while a torrent is open, it holds new connections until the internet is back and goes down one step (no limit → 55 → 24 → 24 with filter → 8 with filter). After 24 h without an outage it goes up one step. The log is in `~/.stremio-server/net-guard/guarda.log`. Without `sudo` or `nftables`, a fixed limit of 8 connections per torrent applies. To turn it off: `systemctl --user disable --now kai-net-guard` (goes back to 24 with filter).
- **Automatic shutdown.** If the PC was turned on remotely for a download and then sat unused for 30 min, it shuts down. If you turned it on yourself, never.
- **Firewall.** Opens the ports above for the TV if `firewalld` or `ufw` is active.

Other installer options: `--sem-downloads` (Stremio server only) and `--sem-legendas`. Optional `kai-downloads` settings (video folder, maximum space) live in `~/.config/kai-downloads.env`, which the installer creates with explanations.

Logs: `journalctl --user -u stremio-server -u kai-downloads -f`.

#### On Windows 10/11

The Windows installer does the same: it downloads the official [Stremio Service](https://github.com/Stremio/stremio-service/releases) (checked by SHA256), applies the same TV fixes and installs the downloads service. Python and ffmpeg are installed with `winget` if missing. In PowerShell, from the project folder:

```powershell
powershell -ExecutionPolicy Bypass -File tools\pc-server\windows\install-windows.ps1
```

- Everything goes to `%LOCALAPPDATA%\StremioKai` and starts by itself when you **sign in to Windows** (scheduled task "Stremio Kai", no window). Unlike Linux, the server only runs while someone is signed in.
- Windows asks for administrator permission once, to open the TV ports in the firewall (on **Private** networks only; if your network is set to Public, the TV can't find the PC).
- If the PC goes to sleep, the TV loses the server. To never sleep on AC power: `powercfg /change standby-timeout-ac 0`.
- Optional settings: `%LOCALAPPDATA%\StremioKai\dados\kai.env`. Logs: `%LOCALAPPDATA%\StremioKai\logs`.
- Options: `-SemDownloads`, `-ComLegendas`, `-SemLegendas`, `-SemAdmin` (leaves the firewall alone) and `-Desinstalar` (keeps your videos and the `dados` folder).
- Not available on Windows: the automatic home internet guard (Windows keeps the fixed limit of 8 connections per torrent).

## Installing on the TV

You'll need a PC on the same network as the TV and the `.ipk` file from the [latest release](https://github.com/creachec/Stremio-Kai-Timeworn/releases/latest).

Pick **one** of the paths:

### Option 1: LG Developer Mode (no root)

This is LG's official path and works on any TV. One catch: **the developer session expires every 50 hours**, and apps installed through it are removed if you don't renew it.

1. On the PC, create a free account at [webostv.developer.lge.com](https://webostv.developer.lge.com/) and confirm your e-mail.
2. On the TV, open the **LG Content Store**, then find and install the **Developer Mode** app.
3. Open Developer Mode and sign in with the account from step 1.
4. Turn on **Dev Mode Status**. The TV restarts.
5. Open Developer Mode again and turn on **Key Server**. Write down the **IP** and **Passphrase** shown on screen.
6. On the PC, install [webOS Dev Manager](https://github.com/webosbrew/dev-manager-desktop/releases).
7. In Dev Manager, add the TV: *Developer Mode* type, with the IP and passphrase from step 5.
8. Under **Apps**, click install and choose the `com.kai.stremio_X.Y.Z_all.ipk` file you downloaded.
9. **Stremio Kai Timeworn** shows up in the TV's app list.

**To keep the app:** open Developer Mode on the TV every now and then and press **Extend** to renew the 50 hours. Dev Manager can also renew it from the PC.

### Option 2: Rooted TV (webOS Homebrew Channel)

This path is permanent: nothing expires, and the app updates itself from Settings.

1. Check whether your TV's firmware can be rooted at [cani.rootmy.tv](https://cani.rootmy.tv/) and follow the method it lists (RootMyTV, DejaVuln, faultmanager…). **Do it at your own risk.**
2. Once rooted, the **Homebrew Channel** app shows up on the TV ([project](https://github.com/webosbrew/webos-homebrew-channel)).
3. On the PC, use [webOS Dev Manager](https://github.com/webosbrew/dev-manager-desktop/releases) and add the TV. In Homebrew Channel → Settings, turn on **SSH Server** and restart the TV (the default root password is `alpine`; change it or use an SSH key).
4. Install the `.ipk` with Dev Manager, as in step 8 of option 1.

Later versions install from the TV itself, under **Settings → Check for update**.

### First run

1. Open the app. A wizard asks for a profile name, has you sign in to Stremio (easiest with the phone code) and scans for the PC server. It also asks for your subtitle language.
2. On the PC, keep **stremio-service** running whenever you want to watch torrents.
3. In **Settings**, adjust subtitle font and size, the Hero Banner and the OLED theme. From inside the app you can install **Anime Kitsu** and **OpenSubtitles**, and paste optional (free) TMDB and MDBList keys.

> The app is available in English and Brazilian Portuguese (Settings → Idioma / Language).

## Privacy and security

- Your account, keys and preferences stay **on the TV only** (the app's local storage). The app only talks to Stremio, to the add-ons you installed and to public metadata APIs (Cinemeta, TMDB/MDBList if you set them up, AniList, IntroDB, AniSkip).
- Data coming from add-ons never becomes code. The app has a Content Security Policy that only lets its own code run.
- Remote logging (for development) is **off** by default and only sends to an address you type in. Debrid and API keys are redacted from logs.
- Updating through Homebrew Channel verifies the file's **SHA-256** before installing.

## Development

Requires Node.js 20 or newer.

```bash
npm install
npm run build      # builds dist/ (ES5 JavaScript for Chromium 38)
npm run serve      # test in a desktop browser at http://localhost:5173 (1920x1080)
npm run release    # builds release/: .ipk + manifest with SHA-256
npm run ship -- 1.0.1   # publishes the version on GitHub (needs an authenticated gh)
```

To install straight onto a rooted TV over SSH (key at `~/.ssh/webos_tv`):

```bash
TV_IP=192.168.x.y KAI_DEVLOG=http://PC-IP:8099/log npm run deploy
```

With `npm run logs` running on the PC, you see the TV's log live.

Code layout:
- `src/js/lib/`: remote navigation, networking, Luna, images, subtitles.
- `src/js/api/`: Stremio account, add-on protocol, streaming server, ratings, intro skipping, updates.
- `src/js/views/`: the screens.
- `src/static/`: HTML, CSS (Kai theme) and icons.
- `tools/`: build, deploy, release, remote log, diagnostic proxy.

## Credits

- [Stremio Kai](https://github.com/allecsc/Stremio-Kai) by allecsc: look, ideas and the subtitle style.
- [Stremio](https://github.com/Stremio): account API, add-on protocol, stremio-service and `stremio-video` (reference for the webOS player).
- [webOS Homebrew](https://www.webosbrew.org/): Homebrew Channel, Dev Manager and documentation.
- Data: [IntroDB](https://introdb.app), [AniSkip](https://aniskip.com), [AniList](https://anilist.co), [arm-server](https://arm.haglund.dev), Cinemeta, TMDB and MDBList.
- Fonts [Montserrat](https://fonts.google.com/specimen/Montserrat) and [Nata Sans](https://fonts.google.com/specimen/Nata+Sans) (SIL Open Font License).

## License

[GPL-3.0](LICENSE), same as Stremio Kai.
