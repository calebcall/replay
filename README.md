<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/replay.png">
    <img src="docs/brand/replay-on-light.png" alt="Replay — Channel Surfing for Silo" width="428">
  </picture>
</h1>

Replay turns a broadcast TV schedule into live channels for [Silo](https://github.com/Silo-Server/silo-server). It reads an XMLTV guide, matches listings to your movies and episodes, and streams your files on a shared timeline. Everyone tuning in sees the same point in the program.

![Replay TV guide with sample channels, a bonus episode and an upcoming substitute](docs/images/guide.png)

Replay runs as a separate Docker service. You can get your first channel playing with just a media library and an XMLTV feed. Requests and cleanup are optional.

## Get your first channel playing

### 1. Prepare your library

You need Docker with Compose v2, an XMLTV URL or file, and a folder containing both `Movies` and `TVShows`. The default file matcher uses a title and release year for movies, or a show title, season and episode number for TV. See [supported filenames](docs/configuration.md#filename-matching) for more layouts.

```text
/srv/media/
├── Movies/
│   └── Arrival (2016)/Arrival (2016).mkv
└── TVShows/
    └── Community/Season 01/Community S01E01.mkv
```

Replay mounts this folder read-only. Container user `10001` needs permission to read the files and traverse the directories. If your library uses symlinks to a FUSE mount, see [Symlinked libraries](docs/configuration.md#symlinked-libraries).

### 2. Choose an installation method

**Option A · Docker Hub**

Use the prebuilt [calebcall/replay](https://hub.docker.com/r/calebcall/replay) image without cloning the repository. Create a folder for Replay, open a terminal there and save the following as `compose.yaml`.

```yaml
services:
  replay:
    image: calebcall/replay:stable
    restart: unless-stopped
    init: true
    ports:
      - "${BIND:-127.0.0.1}:${PORT:-8787}:8080"
    environment:
      HOST: 0.0.0.0
      HTTP_PORT: "8080"
      SILO_MEDIA_ROOT: ${SILO_MEDIA_ROOT:-/media}
      ALLOW_SYMLINKS: "${ALLOW_SYMLINKS:-false}"
      SYMLINK_ROOTS: "${SYMLINK_ROOTS:-}"
      BASE_URL: ${BASE_URL:-http://127.0.0.1:8787}
    volumes:
      - state:/app/data
      - ${TEMP_MEDIA_DIR:-./empty}:/replay:ro
      - ./config:/app/config:ro
      - ${MEDIA_DIR:-./empty}:/media:ro
volumes:
  state:
```

Use `stable` for the latest tested release or replace it with a full commit SHA to pin a build.

**Option B · Build from source**

Clone this repository or download and extract its ZIP. Open a terminal in the folder containing the included `compose.yaml` and copy `.env.example` to `.env`.

### 3. Configure and start Replay

For either method, create or edit `.env` beside `compose.yaml`. Replace the example address with the Docker host’s LAN address and set the path to your media folder.

```dotenv
BIND=192.168.1.20
PORT=8787
BASE_URL=http://192.168.1.20:8787
MEDIA_DIR=/srv/media
```

On Linux or macOS, run `chmod 600 .env` to restrict access to the file.

Silo must be able to reach `BASE_URL`. Inside a separate container, `127.0.0.1` points to that container. Leave the other settings unchanged for file matching.

> [!IMPORTANT]
> Keep Replay on a trusted network. Restrict access to yourself during setup. The first person to register becomes the administrator. The playlist, guide and streams are accessible without signing in and cannot enforce Silo profile restrictions.

Run the command for your installation method from the folder containing `compose.yaml`.

| Method | Start Replay | Update Replay |
| --- | --- | --- |
| Docker Hub | `docker compose up -d` | `docker compose pull && docker compose up -d` |
| Source | `docker compose up -d --build` | Update the source files, then run `docker compose up -d --build` again. |

Open your `BASE_URL` in a browser and create an administrator account with a password of at least 12 characters. An empty guide is expected.

### 4. Connect your program guide

Replay has successfully read schedules and recognized episode or movie metadata from **Schedules Direct**, **EPGShare**, **NZXMLTV**, and **Australian Freeview**. See [tested XMLTV providers](docs/configuration.md#tested-xmltv-providers) for the exact feeds, trial restrictions, and limitations of EPG.pw.

1. Open **Settings → Connections → XMLTV**.
2. Enter your guide provider’s HTTP or HTTPS URL. For a local file, place it in the `config/` folder beside `compose.yaml` and enter `/app/config/guide.xml` or `/app/config/guide.xml.gz`.
3. Select **Test connection**. Check the 48-hour coverage and the number of listings with usable episode or movie metadata, then select **Save**. The default refresh interval is 1,800 seconds (30 minutes).

![XMLTV connection form with the guide location and refresh interval](docs/images/xmltv.png)

### 5. Choose a channel

1. Open **Settings → Channels → Add channels**. Browse or search by station name or XMLTV ID.
2. Check the stations you want and choose **Add selected**. Replay saves the stations immediately and queues a guide refresh.
3. Open **TV guide**. Select a matched listing to preview it. The first refresh can take several minutes while Replay measures file runtimes. The page shows its progress and updates when the guide is ready.

![Choosing Cinema channels from the XMLTV guide](docs/images/channels.png)

### 6. Connect Silo Live TV

In Replay, select **Connect to Silo** and copy the two URLs. Add them to Silo’s Live TV configuration.

![Connect to Silo dialog showing the M3U playlist and XMLTV guide URLs](docs/images/connect.png)

For LAN addresses, enable **Allow private network addresses** on both sources. Refresh the sources, match channels by ID, grant the intended profiles access, and tune in. The default setup does not require a Silo API key.

For [automatic guide sync](docs/configuration.md#sync-replays-guide-to-silo), save your API key under **Settings → Connections → Silo**. In **Settings → Channels**, select the XMLTV source that reads Replay’s `guide.xml` and choose **Save changes**. Replay will ask Silo to refresh listings after each guide build.

## Customize playback

Under **Settings → Playback**, Replay defaults to playing consecutive episodes back to back. Four 22-minute episodes in a two-hour block leave room for a fifth episode and ten minutes off air. On Smart channels, Replay also checks for whole programs from your library that fit after a movie or series block. The next show starts on schedule. The exported guide reflects actual playback.

Choose **Daily resync** to carry saved time across show changes until a local time you choose. Select a channel name in the guide to configure substitutes for missing programs.

## Optional requests

Connect Sonarr, Radarr, Seerr or Silo under **Settings → Connections**, then choose TV and movie providers in **Settings → Requests**. Check **Requests → Missing media** before enabling automation. Sonarr defaults to individual episodes. Choose **Full seasons** to request every episode in a season. Seerr and Silo request entire seasons.

Sonarr and Radarr choose the folders and filenames for new titles. Replay records ownership in SQLite. Set **Request tag** to `replay` to label every new series Replay adds to Sonarr and every new movie it adds to Radarr. Stopping Replay leaves those titles usable in your library.

New channels start in preview in **Settings → Channels**. Check the channels you want to download for, or choose your Replay playlist in Silo to follow its enabled channels. Manual selection works without a Silo API key.

Automatic requests start off. Uncheck **No daily limit** and set a positive cap before enabling automation if you want to limit the initial queue. Cleanup starts in preview mode and never blocks searches. Choose **No storage limit** to remove the storage cap or **Disable retention** to keep files indefinitely. You can select both.

[Configuration guide](docs/configuration.md) · [Playback timing](docs/configuration.md#playback-timing) · [Request providers](docs/configuration.md#provider-setup) · [Retention](docs/configuration.md#retention) · [Proxy sign-in](docs/configuration.md#reverse-proxy-sign-in)

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| No stations in search | Test the XMLTV source, save it and wait for the refresh. The feed must contain current or upcoming listings. |
| Check mount | Verify `SILO_MEDIA_ROOT`, the container mounts and link targets. Choose **Requests → Refresh guide and imports** after fixing them. |
| Everything is off air | Verify the media mount, directory names, file permissions and episode numbering. Try a station with a known match. |
| Silo cannot open a stream | Check that Silo can reach the address in the playlist. After changing `.env`, run `docker compose up -d` again. |
| New files appear in Replay but not in Silo | Check Silo’s library scan history. For network storage, consider [Silo’s Sonarr and Radarr webhooks](docs/configuration.md#notify-silo-about-imports). |

Run `docker compose logs --tail=100 replay` for diagnostics. To stop, run `docker compose down`. Back up the `state` volume and keep it when upgrading. It contains your settings, credentials and request history.
