<div align="center" markdown="1">

# Crunchyroller

**Fast Crunchyroll downloader.** Web GUI, desktop window, or CLI.
Multi-track audio, soft subs, skip chapters, auto decryption, one clean MKV.

<a href="https://github.com/Vure-sh/crunchyroller/releases/latest"><img src="readme-assets/badge-release.svg" alt="Release"></a> <a href="https://github.com/Vure-sh/crunchyroller/releases"><img src="readme-assets/badge-downloads.svg" alt="Downloads"></a> <a href="https://github.com/Vure-sh/crunchyroller/stargazers"><img src="readme-assets/badge-stars.svg" alt="Stars"></a>

<img width="720" alt="Crunchyroller dashboard" src="readme-assets/readme-dashboard.png" />

</div>

## <picture><source media="(prefers-color-scheme: dark)" srcset="readme-assets/icon-sparkles-dark.svg"><img width="22" src="readme-assets/icon-sparkles-light.svg" alt=""></picture> Features

- <picture><source media="(prefers-color-scheme: dark)" srcset="readme-assets/icon-monitor-dark.svg"><img width="16" src="readme-assets/icon-monitor-light.svg" alt=""></picture> **Web GUI, desktop window, or CLI** - same app, your pick
- <picture><source media="(prefers-color-scheme: dark)" srcset="readme-assets/icon-download-dark.svg"><img width="16" src="readme-assets/icon-download-light.svg" alt=""></picture> **Auto-Downloader** with per-series settings (audio, subs, quality, folder)
- <picture><source media="(prefers-color-scheme: dark)" srcset="readme-assets/icon-headphones-dark.svg"><img width="16" src="readme-assets/icon-headphones-light.svg" alt=""></picture> **All dubs and soft subs in one MKV**, with skip chapters for Intro/Outro
- <picture><source media="(prefers-color-scheme: dark)" srcset="readme-assets/icon-repeat-dark.svg"><img width="16" src="readme-assets/icon-repeat-light.svg" alt=""></picture> **Queue with pause/resume**, batch whole seasons or series
- <picture><source media="(prefers-color-scheme: dark)" srcset="readme-assets/icon-tv-dark.svg"><img width="16" src="readme-assets/icon-tv-light.svg" alt=""></picture> **Plex/Jellyfin-ready naming** out of the box
- **Local anime library player** with browser streaming, audio/subtitle selection, and resume progress

## Local Library Player

Open **my library** in the web GUI to browse episodes in your configured download folder. Crunchyroller prepares browser-compatible HLS streams with FFmpeg, keeps playback progress between sessions, and can load supported embedded text subtitles or matching sidecar subtitle files. The first play of a file may take a moment while its stream is prepared; generated streams are cached in Crunchyroller's data directory. FFmpeg and FFprobe must be available on the machine running Crunchyroller.

For Windows builds, download a prebuilt FFmpeg package linked from [ffmpeg.org](https://ffmpeg.org/download.html), then place `ffmpeg.exe` and `ffprobe.exe` from its `bin` folder beside `build_exe.py` before running the build script. The script bundles them when present and warns if either is missing.

## <picture><source media="(prefers-color-scheme: dark)" srcset="readme-assets/icon-download-dark.svg"><img width="22" src="readme-assets/icon-download-light.svg" alt=""></picture> Auto-Downloader

Add an anime and new episodes download themselves. Each show gets its own mode (Future Only / All Missing) and its own settings via the gear on its card. Episodes airing before their dub stay pending until the dub drops.

<div align="center" markdown="1">
<img width="49%" alt="Auto-Downloader tab" src="readme-assets/readme-autodl.png" /> <img width="49%" alt="Per-series settings" src="readme-assets/readme-series-settings.png" />
</div>

## <picture><source media="(prefers-color-scheme: dark)" srcset="readme-assets/icon-rocket-dark.svg"><img width="22" src="readme-assets/icon-rocket-light.svg" alt=""></picture> Quick Start

<details>
<summary><b>Installation</b></summary>

**Windows (easiest):** Grab the [latest release](https://github.com/Vure-sh/crunchyroller/releases/latest), drop your Widevine keys (`*.wvd`, or `client_id.bin` + `private_key.pem`) next to the exe, run it.

**From source (Python 3.10+, FFmpeg):**

```bash
git clone https://github.com/Vure-sh/crunchyroller.git && cd crunchyroller
pip install -r requirements.txt
python main.py --gui       # or --browser
```

</details>

<details>
<summary><b>Docker</b> (headless server / NAS) — contributed by <a href="https://github.com/CatChow0">@CatChow0</a></summary>

```bash
cp .env.example .env       # set PUID/PGID here if `id -u` / `id -g` are not 1000
mkdir -p data downloads    # put your Widevine keys in data/
docker compose up -d --build
```

**Set `PUID`/`PGID` to your own ids before the first start** (`id -u`, `id -g`). They default to 1000, and most NAS boxes are not 1000 (Synology 1026, Unraid 99). The container runs as that user, so if it does not own `data/` and `downloads/` it cannot write: settings look saved and vanish on restart, downloads fail, and playback says it could not prepare. Already running that way? `sudo chown -R "$(id -u):$(id -g)" data downloads`, then `docker compose up -d`.

Open `http://localhost:8000`. Episodes are saved in `DOWNLOAD_DIR`; keep the download folder empty in settings (its picker needs a desktop). To open it from another machine, set `BIND_IP` and `ALLOWED_ORIGINS` in `.env`. **The UI has no login and controls your account: never expose it to the internet without an authenticating reverse proxy.**

</details>

## <picture><source media="(prefers-color-scheme: dark)" srcset="readme-assets/icon-terminal-dark.svg"><img width="22" src="readme-assets/icon-terminal-light.svg" alt=""></picture> CLI

<details>
<summary><b>CLI usage</b></summary>

```bash
python main.py "<url>" --video-quality 1080p --audio-lang "ja-JP,en-US" --subs-lang "en-US"
python main.py "<series-url>" --season 1
python main.py --file urls.txt    # batch
```

</details>

<details>
<summary><b>Optional: N_m3u8DL-RE engine</b> — contributed by <a href="https://github.com/AnCry1596">@AnCry1596</a></summary>

**Optional:** [N_m3u8DL-RE](https://github.com/nilaoda/N_m3u8DL-RE) engine (thanks to [@AnCry1596](https://github.com/AnCry1596)): put it + `mp4decrypt` in `bin/`, set `"use_n_m3u8dl_re": true`. Logs (auto-redacted) are in `%LOCALAPPDATA%\crunchyroller\logs` / `~/.config/crunchyroller/logs` / `~/Library/Logs/crunchyroller`.

</details>

---

<div align="center" markdown="1">
<sub>For personal backup and educational purposes only. Support the official creators with an active Crunchyroll subscription.</sub>
</div>
