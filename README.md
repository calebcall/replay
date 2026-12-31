# Replay

Replay creates live MPEG-TS channels from XMLTV schedules and files in a Silo library. It can match files directly or use the Silo v2 Requests and Catalog endpoints. There is no server plugin. This is an experimental implementation targeting Silo Server revision 878cd81.

## Try the demo

Run `docker compose up -d --build` with Docker Compose 2.24 or later. Without a .env file the monitor is at http://127.0.0.1:8787/. Signal Lab loops a generated one-minute test file. Relay Two alternates that file with an off-air slate. Both use silent AAC audio. Open /channels.m3u in VLC. The dashboard's stream links are direct continuous MPEG-TS URLs for media players. Stop with `docker compose down`. Leave the state volume intact to retain request history.

## Connect one channel

1. Copy .env.example to .env, restrict its permissions with `chmod 600 .env`, and edit it. Set BIND to an IP on the Docker host that Silo can reach. BASE_URL must include the same address and published port. Use a trusted network. **Playback endpoints are unauthenticated.** Anyone with access can play the channels outside Silo. Restrict network access and use only libraries approved for every viewer. Replay cannot enforce individual profile restrictions. Keep it off the public internet.
2. Set XMLTV to a trusted HTTP(S) feed or put a guide in config and set XMLTV=/app/config/guide.xml.gz. Plain XML also works. Limit is 128 MiB uncompressed. Set CHANNELS to one exact XMLTV channel ID. Multiple IDs use commas. An empty selection processes all supported channels and disables submission. Start small to limit API calls. Use single quotes around URLs with dollar signs in Compose.
3. Choose a matcher. For read-only coverage set MATCH_MODE=files and MEDIA_DIR to the directory containing TVShows and Movies. Skip step 4. This mode uses show directories with SxxEyy filenames and movie titles with years. Filename matching itself requires no credentials. Leave automatic requests and cleanup disabled for read-only use. Use /coverage.json for matched listings and scheduled seconds, including any time left over after playback.

   For Silo matching use MATCH_MODE=silo. Set SILO_URL to the server origin and SILO_KEY to a key with catalog:read and requests scopes. An account key needs PROFILE_ID. Enable Silo Requests and its search provider. The key's viewer must see file paths. Check mount means Silo listed media but Replay could not read a corresponding file. Verify path permissions before changing any request settings.
4. Map a common parent once. For a host file /mnt/nas/TV/show.mkv that Silo sees as /library/TV/show.mkv, set MEDIA_DIR=/mnt/nas and SILO_MEDIA_ROOT=/library. Compose mounts that directory read-only at /media. Container UID 10001 needs read and directory traversal permissions. Keep AUTO_REQUEST=false.
5. Run `docker compose up -d --build`. Check the monitor and `docker compose logs --tail 50`. Confirm a Ready listing in VLC. On Silo enable TV and Live TV, add BASE_URL/channels.m3u as a playlist source and BASE_URL/guide.xml as an XMLTV guide source, allowing private network addresses on both. Enable the desired channels, match by ID, configure refreshes and grant profile access. Use a separate LAN address or port from Silo, never loopback for Silo imports.
6. Check the monitor after refresh. Replay scans the next 48 hours every 30 minutes by default. A failed refresh retains the previous in-memory schedule until restart. Restart after changing environment settings with `docker compose up -d --force-recreate`.

## Requests and storage

Open Requests at `/requests` or Settings at `/settings`. The original `/manage` link still opens Requests. The initial deployment has both providers off, request submission off and cleanup in dry run. The missing-media preview groups unfilled, identifiable slots by movie or season, or by episode for Sonarr. It is a planning estimate. Missing file matches can reflect naming differences. Smart playback can read configured library catalogs independently of requests.

### Personal preferences

Choose an accent under Settings → Appearance. It applies across Replay. Star channels in Live to filter by Favorites, or use the compact rows button to fit more stations. Replay stores these choices in SQLite by authentication mode and username. Use the same identity on another device to see your settings. Changing your proxy username starts a separate set of preferences.

Guide tiles use blue for series and purple for movies. Open a listing to check what will play, or filter by availability. Channel logos load directly in the browser over HTTPS from the XMLTV feed’s image hosts. Initials appear when a logo is unavailable.

### Management access

Use HTTPS and restrict the service to trusted networks. The M3U playlist, XMLTV guide and live streams remain accessible without signing in so Silo can play them. Replay requires authentication for the UI, previews, reports and changes.

Local login is the default. On first visit, create one administrator with a password of at least 12 characters. Existing installations use their previous management key once for setup. Without ADMIN_SHA256, Replay generates a private setup key on first visit. Read it with `docker compose exec rewind cat /app/data/setup-key`. After setup the key cannot sign in or authorize requests. Sessions expire after 12 hours or a restart. Change the password under Settings to invalidate other sessions.

### Reverse proxy sign-in

Use this mode with any authenticating reverse proxy. Keep local login until your proxy requires sign-in, authorizes **only Replay administrators** and removes any client-supplied identity and group headers before writing its own. Anyone the proxy admits has full administrator privileges by default. Restrict backend access to the proxy.

For a Compose proxy service named `gateway` on a private network, put these settings in the Replay environment and recreate the service.

```dotenv
AUTH_MODE=proxy
TRUSTED_PROXIES=gateway
PROXY_USER_HEADER=X-Forwarded-User
```

Use the header your proxy actually sets. Examples include `X-Authentik-Username`, `Remote-User` and `X-Auth-Request-User`. TRUSTED_PROXIES accepts comma-separated IP addresses, CIDRs or DNS names. Trust only controlled addresses or private DNS names. Replay matches the direct connection and ignores forwarded client addresses. Do not trust the entire LAN or a shared container subnet.

Optionally set PROXY_USERS to exact usernames or PROXY_GROUPS to allowed groups. With both configured the user must pass both checks. Set PROXY_GROUP_HEADER and PROXY_GROUP_SEPARATOR to match the upstream format. Both restrictions are optional. Keep `/channels.m3u`, `/guide.xml` and `/live/<channel>.ts` outside the interactive login on a trusted network. Confirm anonymous UI access is denied and check the signed-in identity under Settings. To recover, restore AUTH_MODE=local and recreate the container. Local account data is preserved.

SQLite state lives in /app/data/rewind.db. Keep the state volume across redeployments, use a single replica and back it up. Dashboard settings supersede initial environment defaults after saving. The monitor and guide use the same lookahead as requests. Source coverage can be shorter than the configured window. Set an explicit list of channel IDs. A channel missing from the feed, a gap, a failed refresh or a truncated horizon blocks cleanup.

### Provider setup

Choose TV and movie providers independently. Open Providers to test and save connections. Replay refreshes root folders and quality profiles when you open Providers and keeps the last known options in SQLite for each configured Sonarr and Radarr server. Use Test connection for a new address or API key. Save checks both selections against the live server. Saved connections override environment defaults. Saved values persist across restarts. Only use Manage saved connection → Remove saved connection to deliberately discard the saved provider settings. Replay then uses the deployment connection if one exists. API keys and XMLTV URLs stay hidden. Keep the encrypted SQLite settings and the private connections.key file in the state volume together when backing up. A copy of both can decrypt the credentials. Dedicated instances and migrations of tracked titles stay deployment-managed. Set each provider's URL to the server base URL without the API suffix. Only enable AUTO_REQUEST=true after verifying mappings, quality profiles, the guide and the daily limit. Each attempted submission counts once. An interrupted or refused write stays in Review for manual reconciliation. There is no automatic retry of an ambiguous write.

- Silo uses SILO_URL, SILO_KEY and optional PROFILE_ID. The profile must have request permission. The provider rechecks Silo eligibility and sends explicit seasons.
- Seerr uses SEERR_URL and SEERR_KEY. It sends a movie or one season through the configured approval workflow. Shared-provider records are protected indefinitely. Replay never removes their media.
- For an existing Sonarr or Radarr server, set SONARR_SHARED=true or RADARR_SHARED=true, leave the corresponding DEDICATED flag false and supply its URL and KEY. Set SONARR_ROOT and RADARR_ROOT to the exact provider paths corresponding to Replay's /media/TVShows and /media/Movies. SONARR_PROFILE and RADARR_PROFILE are numeric quality profile IDs used until settings are saved. Check the shared connection status on /manage after a refresh. Only titles approved by ID can be added. Existing provider titles are never adopted or changed. New unmonitored entries use a rewind tag and a unique subfolder under the selected root. Removing the tag, adding another tag, moving the title or monitoring it stops Replay management. File deletion is blocked on shared instances, including when AUTO_CLEANUP is true. Plan for manual cleanup. Shared roots may also appear in your regular media library.
- For automatic deletion, use dedicated instances reserved exclusively for Replay. Set SONARR_URL, SONARR_KEY, SONARR_DEDICATED=true and/or the equivalent RADARR variables. Keep your normal instances and any other request clients separate. Configure the corresponding writable root folders /rewind/TVShows and /rewind/Movies in the dedicated instances. Set TEMP_MEDIA_DIR to their shared host parent for Replay's read-only mount. New titles use isolated paths and explicit searches with monitoring off. Sonarr targets one episode. Radarr targets one movie. Configure the quality profile IDs on the dashboard. The manager refuses an existing title outside its ownership records. Allow for indexing delay when a new series is first added. Check Review records before retrying manually.

Approve an exact title by entering mappings such as `{"series:The Office":{"tmdb":2316,"tvdb":73244},"movie:Heat:1995":{"tmdb":949}}`. Sonarr uses TVDB, other adapters use TMDB. The older config/mapping.json can still guide Silo matches, but dashboard approval is required for automation. Replay checks for acquired files each refresh. The budget stops new submissions once recorded managed bytes reach the threshold. Pending downloads, season packs, shared-provider media and recycle bins can consume additional space. Use a filesystem quota for a hard limit.

### Retention

A matching grab and import history is required before adopting a file. The recorded provider instance, title ID, random directory, file ID, path, size and local file identity must remain consistent. Only unmonitored, single-episode files or movies in a dedicated instance qualify. A repeat extends retention. Keep forever excludes a recorded file from cleanup. There is no automatic watchlist, watch-progress or external user-request detection. Never share a dedicated instance with other users or point it at permanent libraries.

Dry run displays Would remove. With AUTO_CLEANUP=true, after grace and two complete eligible scans at least an hour apart, Replay calls the dedicated provider's file deletion endpoint. This can permanently delete the file. Configure and verify the provider's recycle bin first. Replay does not empty it. The unmonitored title remains available for later searches. Removing the database loses ownership records and cannot be used to reclaim those files. To stop writes, set both AUTO_REQUEST and AUTO_CLEANUP false and recreate the container.

## First version limits

- Supports XMLTV timestamps with numeric offsets or UTC, explicit stop times, xmltv_ns or onscreen S01E02, and movies tagged Movie, Movies or Film. Missing or invalid times are skipped. Overlaps reject the refresh. Channel IDs accept letters, digits, underscores, dots, colons and dashes. Unmapped search requires a unique exact match on a single results page and movie year. Check numbering for remakes, specials and alternate episode orders.
- Silo mode uses the first readable version under the mapped root. Combined episodes are skipped. Use ordinary single-file videos. The guide lists unavailable slots as Off air. Long files are cut at the next slot. Short files fall back to the station card. Reconnect after newly acquired media becomes available mid-slot.
- Four concurrent streams maximum. Each viewer starts an FFmpeg software transcode to 960×540 H.264 with the first audio track as stereo AAC or silent fallback. No subtitles, HDR tone mapping, or commercial insertion. Slot transitions restart the encoder and may briefly interrupt playback.
- Run tests with Python 3.13+, `python -m pip install -r requirements.txt` and `python -m unittest`. The tests use a local simulated Silo API. Live server interoperability still needs validation.

For a playback smoke test run `docker compose exec -T rewind python smoke.py`. It generates a temporary clip, streams three short slots and checks audio and video timestamps.

## Container releases

[Forgejo Actions](https://git.spammyhagar.com/caleb/rewind/actions) builds every push to main and accepts manual runs on main. The trusted host runner needs Git, Docker and the Forgejo Actions secret `REGISTRY_TOKEN` for caleb with `write:package`. The workflow fetches the public repository at the triggering revision. It runs the unit and playback tests in the built image before publishing.

Pull `git.spammyhagar.com/caleb/rewind:stable` for the latest successful main build or replace `stable` with the full Git commit SHA to pin a release. Publishing does not automatically deploy to Komodo.

### Seerr setup

1. Open **Providers → Seerr**. Enter the URL reachable from Replay and the API key from Seerr’s General settings, or set SEERR_URL and SEERR_KEY in the deployment. Test connection checks both authentication and read access to requests. Save the connection.
2. Under **Settings → Request providers**, choose Seerr for TV, movies or both. Save and let the guide refresh. This selection is independent of library matching and Smart playback.
3. Under **Requests → Missing media** or in the TV guide, select a title and enter its TMDB ID. Confirm the movie or **entire season**. A manual request works with automation disabled. For individual episodes, use Sonarr.
4. Replay checks the title, movie year or TV season and existing activity before submitting. A different season can be requested when another season already exists. Seerr handles approvals and download settings. API key privileges can allow immediate approval.

Replay checks its own active Seerr requests on the guide refresh and minute polling cycle. The history shows the remote request number, approval and availability. Ambiguous responses require review. Failed or declined requests stay recorded to prevent resubmission. Seerr media is never eligible for Replay cleanup. Resolve requests in Seerr before changing servers.

### One-time episode test

With Sonarr selected and a complete guide, open a missing episode on the management page and choose **Request once**. Enter the show's exact TVDB ID when prompted. The action verifies the title and applies the daily limit, storage limit and duplicate checks. It can add an unmonitored show and issue one episode search even when automatic requests are off. It never saves a recurring title approval. Use **Refresh guide and imports** to check progress. Review an uncertain result in Sonarr before taking further action.

Replay checks pending imports every minute during the first 24 hours. These checks update in-memory slots without submitting requests or running retention. Refresh the guide in Silo to pick up changes to previously unavailable listings.

### Moving a shared provider

When the same shared Sonarr or Radarr changes address, set `SONARR_PREVIOUS_URL` or `RADARR_PREVIOUS_URL` to the exact former URL during migration. Replay updates a stored address only after verifying the provider ID, external ID, original path, managed root, tag and monitoring settings. Remove the previous URL once all affected titles have reconciled. Dedicated instances cannot use this override.

Failed downloads remain in acquisition history. Replay checks for later retries and imports without submitting another search. A completed search alone does not establish that a download succeeded. An unrelated episode in the same series can be requested independently.

## Interactive guide and playback rules

Open the guide at the service root. Select a programme for its original listing, substitute details, a short preview from the beginning of the file, or a one-time request for an eligible missing episode or movie. Requests require a verified provider ID. Search and availability filters show upcoming listings across the current guide. Coverage is based on scheduled slot duration, including any off-air tail after a short file.

In file mode, select a channel name to set its fallback rule. By default a missing episode can use another local episode of the same series. The optional channel rule also allows reruns from that channel's matched listings of the same type and scheduled duration. Choose No substitute to disable substitutions. Unidentified and ambiguous listings use the selected filler. Playback returns to the guide at the slot boundary. The XMLTV export describes what plays. Substitutes never count as exact coverage or remove the original from request planning.

Select channels in Settings. Configure the XMLTV URL and refresh interval in Providers. Preview and playback share the four-encoder limit.

## Broadcast filler

Replay follows the configured XMLTV feed. Each broadcast time stays fixed, even when an episode is missing or ends early. Select a station name in the guide to choose the substitution rule and what fills any remaining time. Options include an off-air card, a station ID with the next playable title, and a rotation of local clips. Each selected clip can play once per break when it fits, with a one-second margin. The station ID fills any time left. An empty clip selection falls back to the station ID.

Mount approved clips read-only under DATA_DIR/filler (normally /app/data/filler). Open Settings → Broadcast filler to choose up to 40 shared clips or a separate selection for each station. Clear a station’s selection to inherit the shared clips. Save the per-channel rule from the guide. The next refresh applies changes. Filler never triggers a media request or changes the original schedule.


### Smart fallback and on-screen graphics

In file mode, choose **Smart** on a station to try the same season first, then other seasons. If those fail, Replay considers exact matches across stations and the mounted libraries indexed by shared Sonarr and Radarr instances. It reads their catalogs only for missing Smart slots, even when automatic requests are disabled. This uses the existing provider URL, key, root and shared settings. A provider outage leaves guide matches available. A title does not have to appear anywhere in the guide.

Candidates must share a programme type and genre. XMLTV sitcoms can also use Sonarr comedies, filtering out animation and children’s programming for live-action slots. It favors genre overlap, episodes aired least recently, similar years and a close runtime. When the scheduled US rating is recognized, cross-show picks need a recognized rating at or below it. Same-show episodes from filenames lack ratings, so this feature cannot enforce parental controls.

Each smart pick must run for 60–100% of its slot. Replay uses measured file runtimes from Sonarr or Radarr where available. It checks the mounted path and file size before selection. Missing measurements use FFprobe, cached by path, size and modification time. Files outside the configured roots, symlinks, specials and combined episode files are excluded from the expanded pool. It checks up to eight new candidates per slot and 128 per refresh. An unknown duration disqualifies a file. A two-hour gap protects against repeats on the station, including upcoming exact matches. Recent history is held in memory and resets on restart. If no candidate qualifies, the station uses its break setting.

Choose **Station name** for a corner label or **Station name and Now / Next** for a six-second banner when playback starts or viewers tune in. The banner uses what actually plays and only names the next programme when the adjacent slot has playable media. Preview a programme in the guide to check the graphics.
