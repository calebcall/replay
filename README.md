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

## Requests and storage

Open `/manage` from the monitor. The initial deployment has both providers off, request submission off and cleanup in dry run. The missing-media preview groups unfilled, identifiable slots by movie or season, or by episode for Sonarr. It is a planning estimate. Missing file matches can reflect naming differences. No provider is contacted by the preview in file mode.

### Management access

Use HTTPS on a trusted network. Anyone who can reach the service can read the guide and history and play channels. Saving preferences or pinning requires the management key with each submission. Generate a private key outside the project and copy only the digest to ADMIN_SHA256 in .env.

```sh
umask 077
mkdir -p ~/.config/rewind
openssl rand -hex 32 > ~/.config/rewind/admin-new.txt
tr -d '\n' < ~/.config/rewind/admin-new.txt | sha256sum
```

SQLite state lives in /app/data/rewind.db. Keep the state volume across redeployments, use a single replica and back it up. Dashboard settings supersede initial environment defaults after saving. The monitor and guide use the same lookahead as requests. Source coverage can be shorter than the configured window. Set an explicit list of channel IDs. A channel missing from the feed, a gap, a failed refresh or a truncated horizon blocks cleanup.

### Provider setup

Choose TV and movie providers independently. Credentials go in environment variables, never in the dashboard. Set each provider's URL to the server base URL without the API suffix. Only enable AUTO_REQUEST=true after verifying mappings, quality profiles, the guide and the daily limit. Each attempted submission counts once. An interrupted or refused write stays in Review for manual reconciliation. There is no automatic retry of an ambiguous write.

- Silo uses SILO_URL, SILO_KEY and optional PROFILE_ID. The profile must have request permission. The provider rechecks Silo eligibility and sends explicit seasons.
- Seerr uses SEERR_URL and SEERR_KEY. It sends a movie or one season through the configured approval workflow. Shared-provider records are protected indefinitely. Rewind never removes their media.
- For an existing Sonarr or Radarr server, set SONARR_SHARED=true or RADARR_SHARED=true, leave the corresponding DEDICATED flag false and supply its URL and KEY. Set SONARR_ROOT and RADARR_ROOT to the exact provider paths corresponding to Rewind's /media/TVShows and /media/Movies. SONARR_PROFILE and RADARR_PROFILE are numeric quality profile IDs used until settings are saved. Check the shared connection status on /manage after a refresh. Only titles approved by ID can be added. Existing provider titles are never adopted or changed. New unmonitored entries use a rewind tag and a unique subfolder under the selected root. Removing the tag, adding another tag, moving the title or monitoring it stops Rewind management. File deletion is blocked on shared instances, including when AUTO_CLEANUP is true. Plan for manual cleanup. Shared roots may also appear in your regular media library.
- For automatic deletion, use dedicated instances reserved exclusively for Rewind. Set SONARR_URL, SONARR_KEY, SONARR_DEDICATED=true and/or the equivalent RADARR variables. Keep your normal instances and any other request clients separate. Configure the corresponding writable root folders /rewind/TVShows and /rewind/Movies in the dedicated instances. Set TEMP_MEDIA_DIR to their shared host parent for Rewind's read-only mount. New titles use isolated paths and explicit searches with monitoring off. Sonarr targets one episode. Radarr targets one movie. Configure the quality profile IDs on the dashboard. The manager refuses an existing title outside its ownership records. Allow for indexing delay when a new series is first added. Check Review records before retrying manually.

Approve an exact title by entering mappings such as `{"series:The Office":{"tmdb":2316,"tvdb":73244},"movie:Heat:1995":{"tmdb":949}}`. Sonarr uses TVDB, other adapters use TMDB. The older config/mapping.json can still guide Silo matches, but dashboard approval is required for automation. Rewind checks for acquired files each refresh. The budget stops new submissions once recorded managed bytes reach the threshold. Pending downloads, season packs, shared-provider media and recycle bins can consume additional space. Use a filesystem quota for a hard limit.

### Retention

A matching grab and import history is required before adopting a file. The recorded provider instance, title ID, random directory, file ID, path, size and local file identity must remain consistent. Only unmonitored, single-episode files or movies in a dedicated instance qualify. A repeat extends retention. Keep forever excludes a recorded file from cleanup. There is no automatic watchlist, watch-progress or external user-request detection. Never share a dedicated instance with other users or point it at permanent libraries.

Dry run displays Would remove. With AUTO_CLEANUP=true, after grace and two complete eligible scans at least an hour apart, Rewind calls the dedicated provider's file deletion endpoint. This can permanently delete the file. Configure and verify the provider's recycle bin first. Rewind does not empty it. The unmonitored title remains available for later searches. Removing the database loses ownership records and cannot be used to reclaim those files. To stop writes, set both AUTO_REQUEST and AUTO_CLEANUP false and recreate the container.

## First version limits

- Supports XMLTV timestamps with numeric offsets or UTC, explicit stop times, xmltv_ns or onscreen S01E02, and movies tagged Movie, Movies or Film. Missing or invalid times are skipped. Overlaps reject the refresh. Channel IDs accept letters, digits, underscores, dots, colons and dashes. Unmapped search requires a unique exact match on a single results page and movie year. Check numbering for remakes, specials and alternate episode orders.
- Silo mode uses the first readable version under the mapped root. Combined episodes are skipped. Use ordinary single-file videos. The guide lists unavailable slots as Off air. Long files are cut at the next slot. Short files fall back to the station card. Reconnect after newly acquired media becomes available mid-slot.
- Four concurrent streams maximum. Each viewer starts an FFmpeg software transcode to 960×540 H.264 with the first audio track as stereo AAC or silent fallback. No subtitles, HDR tone mapping, or commercial insertion. Slot transitions restart the encoder and may briefly interrupt playback.
- Run tests with Python 3.13+, `python -m pip install -r requirements.txt` and `python -m unittest`. The tests use a local simulated Silo API. Live server interoperability still needs validation.

For a playback smoke test run `docker compose exec -T rewind python smoke.py`. It generates a temporary clip, streams three short slots and checks audio and video timestamps.

## Container releases

[Forgejo Actions](https://git.spammyhagar.com/caleb/rewind/actions) builds every push to main and accepts manual runs on main. The trusted host runner needs Git, Docker and the Forgejo Actions secret `REGISTRY_TOKEN` for caleb with `write:package`. The workflow fetches the public repository at the triggering revision. It runs the unit and playback tests in the built image before publishing.

Pull `git.spammyhagar.com/caleb/rewind:stable` for the latest successful main build or replace `stable` with the full Git commit SHA to pin a release. Publishing does not automatically deploy to Komodo.

### One-time episode test

With Sonarr selected and a complete guide, open a missing episode on the management page and choose **Request once**. Enter the show's exact TVDB ID and management key. The action verifies the title and applies the daily limit, storage limit and duplicate checks. It can add an unmonitored show and issue one episode search even when automatic requests are off. It never saves a recurring title approval. Use **Refresh guide and imports** to check progress. Review an uncertain result in Sonarr before taking further action.

Rewind checks pending imports every minute during the first 24 hours. These checks update in-memory slots without submitting requests or running retention. Refresh the guide in Silo to pick up changes to previously unavailable listings.

### Moving a shared provider

When the same shared Sonarr or Radarr changes address, set `SONARR_PREVIOUS_URL` or `RADARR_PREVIOUS_URL` to the exact former URL during migration. Rewind updates a stored address only after verifying the provider ID, external ID, original path, managed root, tag and monitoring settings. Remove the previous URL once all affected titles have reconciled. Dedicated instances cannot use this override.

Failed downloads remain in acquisition history. Rewind checks for later retries and imports without submitting another search. A completed search alone does not establish that a download succeeded. An unrelated episode in the same series can be requested independently.

## Interactive guide and playback rules

Open the guide at the service root. Select a programme for its original listing, substitute details, a short preview from the beginning of the file, or a one-time request for an eligible missing episode or movie. Requests require a management key and a verified provider ID. Search and availability filters show upcoming listings across the current guide. Coverage is based on scheduled slot duration, including any off-air tail after a short file.

In file mode, select a channel name to set its fallback rule. By default a missing episode can use another local episode of the same series. The optional channel rule also allows reruns from that channel's matched listings of the same type and scheduled duration. Choose the off-air rule to disable substitutions. Unidentified and ambiguous listings stay off air. Playback returns to the guide at the slot boundary. The XMLTV export describes what plays. Substitutes never count as exact coverage or remove the original from request planning.

Settings lets you search the current XMLTV catalog, select channels and change the refresh interval. The feed location and credentials remain deployment settings. Saving changes requires the management key. Preview and playback share the four-encoder limit.

## Channel Studio

Open `/studio` with the existing management key. Browse TV shows and movies on the read-only media mounts. Choose episodes individually or add an entire series, mix titles, reorder the playlist and choose sequential or shuffled playback. Clear **Publish in guide and M3U** to keep a draft. Published channels use stable IDs. Refresh Silo's playlist and XMLTV guide to discover them.

Rewind measures video runtimes with FFprobe, then repeats the playlist on a shared clock. A shuffle repeats the same shuffled order until the playlist changes. Editing the content, order or break length starts a new cycle. Renaming, changing filler or restarting Rewind preserves the current cycle. Up to 20 channels with 500 items each are supported. Programmes must be at least a minute long.

For pre-rolls and intermissions, mount a directory of approved video clips read-only at `/app/data/filler` (or `filler` under DATA_DIR). Select up to 40 in **Filler library**. Choose station IDs, looping clips or the off-air card for each channel. Clip mode falls back to station IDs when clips are unavailable. Guide channels play substitutes before filler. Custom channels can insert a break of 15 seconds to five minutes after each programme. Changes apply to new streams. XMLTV lists scheduled breaks separately. Early endings use filler until the next boundary.

Only the editor can browse the library. Published media is visible to everyone who can reach the stream or preview endpoints. Removing a channel never removes files. Custom playlists do not generate acquisition or cleanup jobs.
