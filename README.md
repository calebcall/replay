# Replay

Replay turns a broadcast TV schedule into live channels for [Silo](https://github.com/Silo-Server/silo-server). It reads an XMLTV guide, matches listings to your movies and episodes, and streams your files on a shared timeline. Everyone tuning in sees the same point in the programme.

![Replay TV guide with sample channels, a bonus episode and an upcoming substitute](docs/images/guide.png)

Replay runs as a separate Docker service. You can get your first channel playing with just a media library and an XMLTV feed. Requests and cleanup are optional.

## Get your first channel playing

### 1. Prepare your library

You need Docker with Compose v2, an XMLTV URL or file, and a folder containing both `Movies` and `TVShows`. The default file matcher looks for a movie year or an episode number.

```text
/srv/media/
├── Movies/
│   └── Arrival (2016)/Arrival (2016).mkv
└── TVShows/
    └── Community/Season 01/Community S01E01.mkv
```

Replay mounts this folder read-only. Container user `10001` needs permission to read the files and traverse the directories.

### 2. Configure Docker

Clone this repository or download and extract its ZIP. Open a terminal in the folder containing `compose.yaml` and run the following once.

```sh
cp .env.example .env
chmod 600 .env
```

Edit `.env`. Replace the example address with the Docker host’s LAN address and set the path to your media folder.

```dotenv
BIND=192.168.1.20
PORT=8787
BASE_URL=http://192.168.1.20:8787
MEDIA_DIR=/srv/media
```

Silo must be able to reach `BASE_URL`. Inside a separate container, `127.0.0.1` points to that container. Leave the other settings unchanged for file matching.

> [!IMPORTANT]
> Keep Replay on a trusted network. Restrict access to yourself during setup. The first person to register becomes the administrator. The playlist, guide and streams are accessible without signing in and cannot enforce Silo profile restrictions.

### 3. Start Replay

```sh
docker compose up -d --build
```

Open your `BASE_URL` in a browser and create an administrator account with a password of at least 12 characters. An empty guide is expected.

### 4. Connect your programme guide

1. Open **Providers → XMLTV**.
2. Enter your guide provider’s HTTP or HTTPS URL. For a local file, place it in the repository’s `config/` folder and enter `/app/config/guide.xml` or `/app/config/guide.xml.gz`.
3. Select **Test connection**, then **Save**. The default refresh interval is 1,800 seconds (30 minutes).

![XMLTV connection form with the guide location and refresh interval](docs/images/xmltv.png)

### 5. Choose a channel

1. Open **Settings → Guide channels**. Search for a station that airs something in your library.
2. Select **Add** beside the station, then **Save & refresh**.
3. Open **TV guide**. Select a matched listing to preview it. The first refresh can take several minutes while Replay measures file runtimes.

![Searching for Cinema with one channel already selected](docs/images/channels.png)

### 6. Connect Silo Live TV

In Replay, select **Connect to Silo** and copy the two URLs. Add them to Silo’s Live TV configuration.

![Connect to Silo dialog showing the M3U playlist and XMLTV guide URLs](docs/images/connect.png)

For LAN addresses, enable **Allow private network addresses** on both sources. Refresh the sources, match channels by ID, grant the intended profiles access, and tune in. The default setup does not require a Silo API key.

## Customize playback

Under **Settings → Playback timing**, Replay defaults to playing consecutive episodes back to back. Four 22-minute episodes in a two-hour block leave room for a fifth episode and ten minutes off air. The next show starts on schedule. The exported guide reflects actual playback.

Choose **Daily resync** to carry saved time across show changes until a local time you choose. Select a channel name in the guide to configure substitutes for missing programmes.

## Optional requests

Connect Sonarr, Radarr, Seerr or Silo under **Providers**, then choose TV and movie providers in **Settings → Request providers**. Check **Requests → Missing media** before enabling automation. Sonarr targets individual episodes. Seerr and Silo request entire seasons.

Automatic requests start off. **Zero means no daily limit.** Set a positive cap before enabling automation if you want to limit the initial queue. Cleanup starts in dry run.

[Configuration guide](docs/configuration.md) · [Playback timing](docs/configuration.md#playback-timing) · [Request providers](docs/configuration.md#provider-setup) · [Retention](docs/configuration.md#retention) · [Proxy sign-in](docs/configuration.md#reverse-proxy-sign-in)

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| No stations in search | Test the XMLTV source, save it and wait for the refresh. The feed must contain current or upcoming listings. |
| Everything is off air | Verify the media mount, directory names, file permissions and episode numbering. Try a station with a known match. |
| Silo cannot open a stream | Check that Silo can reach the address in the playlist. After changing `.env`, run `docker compose up -d` again. |
| New files appear in Replay but not in Silo | Check Silo’s library scan history. For network storage, consider [Silo’s Sonarr and Radarr webhooks](docs/configuration.md#notify-silo-about-imports). |

Run `docker compose logs --tail=100 replay` for diagnostics. To update, pull the latest source and run `docker compose up -d --build`. To stop, run `docker compose down`. Back up the `state` volume and keep it when upgrading. It contains your settings, credentials and request history.
