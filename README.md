# Rewind

Rewind creates live MPEG-TS channels from XMLTV schedules and files in a Silo library. It can match files directly or use the Silo v2 Requests and Catalog endpoints. There is no server plugin. This is an experimental implementation targeting Silo Server revision 878cd81.

## Try the demo

Run `docker compose up -d --build` with Docker Compose 2.24 or later. Without a .env file the monitor is at http://127.0.0.1:8787/. Signal Lab loops a generated one-minute test file. Relay Two alternates that file with an off-air slate. Both use silent AAC audio. Open /channels.m3u in VLC. The dashboard's stream links are direct continuous MPEG-TS URLs for media players. Stop with `docker compose down`. Leave the state volume intact to retain request history.

## Connect one channel

1. Copy .env.example to .env, restrict its permissions with `chmod 600 .env`, and edit it. Set BIND to an IP on the Docker host that Silo can reach. BASE_URL must include the same address and published port. Use a trusted network. **All endpoints are unauthenticated.** Anyone with access can play the channels outside Silo. Restrict network access and use only libraries approved for every viewer. Rewind cannot enforce individual profile restrictions. Keep it off the public internet.
2. Set XMLTV to a trusted HTTP(S) feed or put a guide in config and set XMLTV=/app/config/guide.xml.gz. Plain XML also works. Limit is 128 MiB uncompressed. Set CHANNELS to one exact XMLTV channel ID. Multiple IDs use commas. An empty selection processes all supported channels and disables submission. Start small to limit API calls. Use single quotes around URLs with dollar signs in Compose.
3. Choose a matcher. For read-only coverage set MATCH_MODE=files and MEDIA_DIR to the directory containing TVShows and Movies. Skip step 4. This mode uses show directories with SxxEyy filenames and movie titles with years. It requires no API credentials, never submits requests and cannot delete media. Use /coverage.json for matched listings and scheduled seconds, including any time left over after playback.

   For Silo matching use MATCH_MODE=silo. Set SILO_URL to the server origin and SILO_KEY to a key with catalog:read and requests scopes. An account key needs PROFILE_ID. Enable Silo Requests and its search provider. The key's viewer must see file paths. Check mount means Silo listed media but Rewind could not read a corresponding file. Verify path permissions before changing any request settings.
4. Map a common parent once. For a host file /mnt/nas/TV/show.mkv that Silo sees as /library/TV/show.mkv, set MEDIA_DIR=/mnt/nas and SILO_MEDIA_ROOT=/library. Compose mounts that directory read-only at /media. Container UID 10001 needs read and directory traversal permissions. Keep AUTO_REQUEST=false.
5. Run `docker compose up -d --build`. Check the monitor and `docker compose logs --tail 50`. Confirm a Ready listing in VLC. On Silo enable TV and Live TV, add BASE_URL/channels.m3u as a playlist source and BASE_URL/guide.xml as an XMLTV guide source, allowing private network addresses on both. Enable the desired channels, match by ID, configure refreshes and grant profile access. Use a separate LAN address or port from Silo, never loopback for Silo imports.
6. Check the monitor after refresh. Rewind scans the next 48 hours every 30 minutes by default. A failed refresh retains the previous in-memory schedule until restart. Restart after changing environment settings with `docker compose up -d --force-recreate`.

## Requests

Proposed means Silo considers the missing movie or season requestable. Review the displayed TMDB IDs. To allow specific titles, copy only verified entries following config/mapping.example.json into config/mapping.json. Keys match exact XMLTV titles and movie years (use 0 for an absent year). Mappings override search, including for playback. Set AUTO_REQUEST=true only with an explicit CHANNELS list and a working Silo fulfillment integration. A single missing episode can request its whole season. Unmapped titles never submit.

Rewind rechecks availability, limits attempts to DAILY_LIMIT per UTC day and records each movie or season in /app/data/requests.db before sending. It will not retry an uncertain or rejected attempt automatically. Check Silo's queue and the database before clearing any individual record. An existing active request can block another season. Refreshes with lookup errors suppress submissions. Requests do not guarantee timely delivery.

## First version limits

- Supports XMLTV timestamps with numeric offsets or UTC, explicit stop times, xmltv_ns or onscreen S01E02, and movies tagged Movie, Movies or Film. Missing or invalid times are skipped. Overlaps reject the refresh. Channel IDs accept letters, digits, underscores, dots, colons and dashes. Unmapped search requires a unique exact match on a single results page and movie year. Check numbering for remakes, specials and alternate episode orders.
- Silo mode uses the first readable version under the mapped root. Combined episodes are skipped. Use ordinary single-file videos. The guide lists unavailable slots as Off air. Long files are cut at the next slot. Short files fall back to the station card. Reconnect after newly acquired media becomes available mid-slot.
- Four concurrent streams maximum. Each viewer starts an FFmpeg software transcode to 960×540 H.264 with the first audio track as stereo AAC or silent fallback. No subtitles, HDR tone mapping, or commercial insertion. Slot transitions restart the encoder and may briefly interrupt playback.
- Run tests with Python 3.13+, `python -m pip install -r requirements.txt` and `python -m unittest`. The tests use a local simulated Silo API. Live server interoperability still needs validation.

For a playback smoke test run `docker compose exec -T rewind python smoke.py`. It generates a temporary clip, streams three short slots and checks audio and video timestamps.
