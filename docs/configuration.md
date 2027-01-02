# Replay configuration

[Back to the quick start](../README.md)

## Filename matching

Mounted file matching works without a Silo API key. Use separate `TVShows` and `Movies` directories under `MEDIA_DIR`. Replay ignores case, accents, spaces and punctuation when comparing titles. A listing with a regional qualifier such as `(UK)` requires that edition. An unqualified listing can use a single regional folder such as `The Office (US)`. Competing folders are ambiguous. Common provider tags such as `{tvdb-123}` and `[tmdb-456]` are ignored, not used to identify the title.

| Example path under the media directory | Match |
| --- | --- |
| `TVShows/Example (2020) {tvdb-123}/Season 02/Example - S02E03.mkv` | Season 2, episode 3 |
| `TVShows/Example/Example.2x03.1080p.mp4` | Season 2, episode 3 |
| `TVShows/Example Season 2 Episode 3.mkv` | Season 2, episode 3 |
| `TVShows/Example/Staffel 2/Episode 03.mkv` | Season 2, episode 3 |
| `TVShows/Example/02/03 - Title.mkv` | Season 2, episode 3 |
| `TVShows/Example/Season 3/301.mkv` | Season 3, episode 1 |
| `TVShows/Example/Season 21/301.mkv` | Season 21, episode 301 |
| `Movies/Arrival.2016.1080p.mkv` | Arrival (2016) |
| `Movies/Arrival (2016)/Arrival.mkv` | Arrival (2016) |

Explicit season and episode numbers in a filename take priority over the season folder. Episode-only names need a season folder. A TV listing’s air year can differ from the show’s premiere year, so Replay leaves competing show folders and multiple file versions ambiguous. Combined episodes, disc images and supplemental clips are excluded from single-episode matching.

For air-date names, absolute numbering, or matches that depend on Silo metadata, connect **Settings → Connections → Silo** and select Silo API matching under **Settings → Requests → Title matching**. Silo must already have linked the file to the requested episode, and Replay still needs a readable mount. Set `SILO_MEDIA_ROOT` to the path Silo sees for the parent of your media folders. The guide must identify the episode by season and number. See [Silo’s naming rules](https://github.com/Silo-Server/silo-server/blob/878cd81c9c73fa17494292ac6c96f02f61e74619/docs/architecture/media-naming.md).

Silo API matching compares full titles across search pages, ignoring punctuation, spacing, accents and case. Movies require the release year. For series, Replay checks the season and episode count and uses the episode’s air year to distinguish same-name shows when dates are available. If multiple matches remain, pagination changes, or the search exceeds 32 pages, use **Settings → Requests → Title matching → Advanced mappings** to specify the TMDB ID. Replay paces API calls and retries short rate limits automatically.

## Symlinked libraries

If your library contains links to a FUSE mount, Replay can follow them for playback and matching by filename or Silo API. This is off by default. Set `ALLOW_SYMLINKS=true` in `.env` with the current Compose file. Links that resolve inside `/media` need no extra configuration.

For external targets, mount the target directory read-only and list its **container path** in `SYMLINK_ROOTS`. An absolute link to `/mnt/debrid/movies/film.mkv` must find that exact path inside Replay. Merge these lines into the existing service, keeping your other settings and volumes.

```yaml
services:
  replay:
    environment:
      ALLOW_SYMLINKS: "true"
      SYMLINK_ROOTS: /mnt/debrid
    volumes:
      - /mnt/debrid:/mnt/debrid:ro
```

Separate multiple target directories with colons. Use only trusted media directories. Replay ignores relative roots, parent traversal and the filesystem root. Provider ownership, cleanup and station clips still reject symlinks.

Start the FUSE mount first, grant container user `10001` read and directory traversal access, then run `docker compose up -d` to apply the changes. For Silo API matching, `SILO_MEDIA_ROOT` is the library prefix in Silo's file paths, which may differ from the target mount.

**Check mount** means Replay could not open the matched file. Replay retries affected listings on startup and each guide refresh, even if the XMLTV feed is unchanged. To recheck all matches immediately, select **Requests → Refresh guide and imports**. Keep your SQLite files intact.

## Interactive guide and playback rules

Open the guide at the service root. Select a program for its original listing, substitute details, a short preview from the beginning of the file, or a one-time request for an eligible missing episode or movie. Requests require a verified provider ID. Search and availability filters show upcoming listings across the current guide. Coverage uses the playback timeline, with idle time counted separately from playable files.

Select a channel name to set its fallback rule. Both mounted file and Silo API matching support substitutions, including while Silo requests are pending. By default (Smart) a missing episode uses another local episode of the same series, then similar library programming. **Another episode of this show** limits substitutes to the same series. This includes verified Sonarr downloads managed by Replay, even when those episodes have no upcoming airing of their own. Replay prefers the same season and protects scheduled substitutes from cleanup. The optional channel rule also allows reruns from that channel's matched listings of the same type and scheduled duration. Choose No substitute to disable substitutions. Unidentified and ambiguous listings use the selected filler. The XMLTV export describes what plays. The guide uses two labels for changes to the broadcast schedule.

- **Substitute** replaces a missing title. The original stays eligible for requests.
- **Bonus** uses spare airtime for another episode or movie from your library. Replay never requests a bonus program.

Both count toward playable time. Only the original scheduled program counts toward exact coverage.

Configure the XMLTV URL and refresh interval in **Settings → Connections**. Public XML file URLs and local paths are visible. Replay masks addresses with query strings, token-like paths or non-file endpoints. Choose **Show** to retrieve a masked URL or **Hide** to cover it again. Masking is a display precaution. Anyone with Replay administrator access can reveal the URL. **Delete connection** asks for confirmation before removing the saved settings.

**Test connection** checks the next 48 hours. It counts channels with usable listings, channels with continuous coverage and listings with recognizable episode numbers or movie categories. A feed with complete schedules can still lack the metadata Replay needs for matching. These counts do not check your media library. Select channels in Settings.

When a proposed XMLTV source lacks selected channel IDs, **Test connection** lists them. **Save** asks for confirmation before switching. Replay keeps the selection so you can replace missing IDs under **Settings → Channels**. Saving, and the refresh that follows, reuse a successful download of the same address for five minutes.

Replay saves parsed XMLTV listings in `guide.db` and the published schedule in `replay.db`. The first run after this upgrade builds and saves the schedule. Subsequent starts restore the station lineup, exact airtimes, substitutes and bonus episodes before serving requests. A compatible, current schedule with no pending mount errors keeps its original refresh deadline. Changes to the media path mapping or symlink policy trigger a fresh match.

A channel edit rebuilds only affected stations. Scheduled refreshes reuse unchanged matches and rebuild channels with new or changed listings, including the part of the guide that enters the lookahead. Replay rechecks missing Silo titles for external imports at the configured refresh interval. Use a manual refresh to check sooner. Changing playback timing affects the whole lineup. Replay saves changed schedules in one transaction and keeps up to 12 hours of recent playback history for repeat avoidance.

**Refresh guide and imports** downloads again if the saved copy is more than five minutes old. Local files are checked for changes on every refresh. If a download fails, Replay keeps building the guide from saved listings and pauses requests and cleanup until a download succeeds. After HTTP 429, Replay waits for the time the provider asks for, or an hour if none is given, before contacting it again. If your provider limits downloads, increase the refresh interval.

Playback reads the current and next program from SQLite. Replay looks up measured file lengths in `runtimes.db` by path, size and modification time. Sonarr file metadata is cached in `guide.db` for up to a day and refreshed sooner if the file count or total size changes. Pages show build progress while a guide refresh is running.

Preview and playback share the four-encoder limit.

## Playback timing

Choose a schedule under **Settings → Playback**. The stream, Replay guide and XMLTV export use the same timeline. Requests and retention still follow the source listings.

- **Bonus episodes** (default) plays consecutive episodes of the same scheduled show back to back, even when substitutes come from different series. After each airing, Replay checks the saved time against up to eight nearby local episodes of that series, preferring the same season and excluding scheduled files. On Smart channels, Replay also fills gaps longer than 15 minutes after movies and series blocks. It compares single programs and pairs by runtime, preferring a single program on a tie, then consecutive episodes. It verifies file lengths before scheduling them and checks again if time remains. If the original file is too long to play in full, Replay can fill that slot with shorter programs instead. It reserves time for the remaining programs and starts the next scheduled show on time.
- **Daily resync** carries unused time across series changes. Pick a time. It uses the time zone in Settings → Account (initially UTC), where your browser’s zone appears at the top of the list marked **(this device)** when available. The zone applies to all viewers. Replay follows its daylight saving rules even if the server runs in UTC. Replay realigns at the first broadcast start at or after that time. Movies play in sequence. Missing listings and guide gaps contribute time for bonuses. Replay prefers unused episodes from series already played that day on the channel, including verified Sonarr imports. It can reuse scheduled episodes with a two-hour buffer around other plays. If no full episode fits, the remaining time stays off air before resync. On Smart channels, similar library programs fill the gaps that remain.
- **Back to back** keeps the original show boundaries and skips bonus episodes.
- **Original broadcast starts** keeps each program at its listed start.

Four 22-minute episodes in two hours can fit a fifth episode and leave ten minutes off air. Replay never requests bonus files or inserts ads. Any time left after whole programs fit stays off air, even when station clips are configured. Refreshing the guide keeps an active episode in place. Restarting the service rebuilds timing from the remaining listings.

## Broadcast filler

Select a station name in the guide to choose substitutions and filler for unavailable programming. Options include an off-air card, a station ID with the next playable title, and a rotation of local clips. Each selected clip can play once per break when it fits, with a one-second margin. The station ID fills any time left. An empty clip selection falls back to the station ID.

Mount approved clips read-only under `/app/data/filler`. Open Settings → Playback → Broadcast filler to choose up to 40 shared clips or a separate selection for each station. Clear a station’s selection to inherit the shared clips. Save the per-channel rule from the guide. The next refresh applies changes. Filler never triggers a media request or changes the original schedule.


### Smart fallback and on-screen graphics

Stations use **Smart** unless you choose another rule. It tries the same season first, then other seasons. If those fail, Replay considers exact matches across stations and the mounted libraries indexed by shared Sonarr and Radarr instances. It reads their catalogs for missing Smart slots and to fill gaps in Bonus episodes and Daily resync, even when automatic requests are disabled. This uses the existing provider URL, key, root and shared settings. Silo API matching identifies the scheduled title. Substitutes and bonus programs still use the mounted library and can include titles outside the selected Silo profile. A provider outage leaves guide matches available. A title does not have to appear anywhere in the guide.

With **Daily resync** and **Bonus episodes**, Smart also fills gaps of more than 15 minutes that have no matching substitute, including sports and paid programming. It picks whole episodes and movies that share a genre with nearby listings, rotates between titles and avoids repeating a file within 12 hours. If the library has nothing suitable that fits, the time stays off air. Only Smart channels draw bonus programs from the wider library.

Candidates must share a program type and genre. XMLTV sitcoms can also use Sonarr comedies, filtering out animation and children’s programming for live-action slots. It favors genre overlap, episodes aired least recently, similar years and a close runtime. When the scheduled US rating is recognized, cross-show picks need a recognized rating at or below it. Same-show episodes from filenames lack ratings, so this feature cannot enforce parental controls.

Each Smart substitute must run for 60–100% of its slot. Replay uses measured file runtimes from Sonarr or Radarr where available. It checks the mounted path and file size before selection. Missing measurements use FFprobe, saved by path, size and modification time. Files outside the allowed roots, specials and combined episode files are excluded from the expanded pool. It checks up to eight new candidates per slot and 128 per refresh. An unknown duration disqualifies a file. A two-hour gap protects against repeats on the station, including upcoming exact matches. Recent history is held in memory and resets on restart. If no candidate qualifies, the station uses its break setting.

Choose **Station name** for a corner label or **Station name and Now / Next** for a six-second banner when playback starts or viewers tune in. The banner uses what actually plays and only names the next program when the adjacent slot has playable media. Preview a program in the guide to check the graphics.

## Requests and storage

Open Requests at `/requests` or Settings at `/settings`. New installations start with both providers off, automatic requests off and cleanup in preview mode. Missing media groups listings by movie, season or episode based on the request settings. It is a planning estimate. Missing file matches can reflect naming differences. Smart playback can read configured library catalogs independently of requests.

### Automatic requests by channel

In **Settings → Channels**, **Add selected** saves new stations immediately. Use **Save changes** for removals and changes to request or guide sync settings. Both request modes keep every guide channel in the M3U and XMLTV feeds and allow one-time requests.

- Manual selection requires no Silo key. Check the stations that can trigger downloads. New stations start unchecked. Existing installations keep their previously selected lineup eligible on upgrade.
- **Silo** follows one playlist. Save a Silo connection under Settings → Connections with access to read the TV admin source and channel lists. A refresh-only key cannot read those lists. Select the playlist that imports Replay’s M3U and save. In Silo, set new channels to start disabled if you want to preview them first.

**Settings → Channels** checks the saved playlist when you open the tab, return to Replay, or finish refreshing the guide. **Eligible** means the channel qualifies for automatic requests. Checking the playlist does not start downloads.

On each Replay guide refresh, only present, enabled channels in the enabled playlist qualify. Replay matches exact guide IDs, even if you rename a channel. If Silo is unavailable or the list is incomplete, automatic requests pause. Refresh Silo’s playlist after adding channels, then refresh Replay to pick up changes immediately. Disabling a channel stops new automatic requests on the next refresh and leaves existing downloads and retention rules alone.

### Request activity

Open **Requests** to search acquisitions, deletions or missing media separately. Each page shows up to 10 items. Search covers the whole tab. Cleanup selections apply to the current page only. Deletions show the reason and, for new deletions, when Replay removed the file.

### Connecting Silo

In **Settings → Connections → Silo**, enter the server address reachable from Replay (for example, `http://silo:8080` on a shared Docker network) and the API key. Leave off `/api/v2`. Choose **Test connection**. Replay uses the only available profile automatically or asks you to choose by name if the key can access several. Choose **Save** to store the verified profile and connection.

The test checks profile discovery and catalog access. Following a playlist also requires access to Silo’s TV administration API. After changing XMLTV providers, refresh the playlist and guide in Silo and enable the new stations. Channel names can stay the same while their guide IDs change.

### Provider setup

Choose TV and movie providers independently. Open Settings → Connections to test and save connections. Replay refreshes root folders and quality profiles when you open Settings → Connections and keeps the last known options in SQLite for each configured Sonarr and Radarr server. Use Test connection for a new address or API key. Save checks both selections against the live server. Saved connections persist across restarts. Removing a connection disconnects that provider. Set each server URL without the API suffix. Verify mappings, profiles, guide coverage and the daily limit before enabling automatic requests. Leave **No daily limit** checked for unlimited requests (the default). Uncheck it to restore your previous daily cap or enter one. Setting **Requests per day** to **0** also removes the cap. The count resets at midnight in the time zone set in Settings → Account. A positive limit counts each attempted submission once across all channels. Turn off **Automatic requests** to pause automatic submissions. The tracked storage limit still applies. Uncertain writes stay in Review and do not retry automatically.

- Silo rechecks eligibility and requests explicit seasons. Seerr requests one movie or season through its approval workflow. Replay never removes their files.
- Choose **Shared library** for existing Sonarr and Radarr servers. Select the root folders mapped to /media/TVShows and /media/Movies. Replay never adopts existing titles. New entries start unmonitored. Moving, monitoring or changing tags ends management. Shared cleanup requires explicit opt-in under Settings → Requests → Storage & cleanup.
- Choose **Dedicated to Replay** only for separate instances with exclusive writable roots at /replay/TVShows or /replay/Movies. Mount the same parent read-only for Replay using TEMP_MEDIA_DIR. Radarr targets movies. Check Review records before retrying.

### Library naming

Replay passes the selected root folder to Sonarr or Radarr. The provider chooses the title folder and handles file naming. Replay keeps the season-folder setting returned by Sonarr’s lookup API, which may differ from the last option a user chose in Sonarr’s web interface. Replay records the returned path, provider IDs and original tags in SQLite. It leaves folder names and files alone.

Under **Settings → Requests**, select Sonarr for TV shows or Radarr for movies to see **Request tag**. Enter `replay` or another label of up to 64 letters, digits or hyphens. Replay lowercases the label and reuses or creates it separately in each provider. The same tag applies to all new series and movies Replay adds directly, including one-time requests. A previously saved Sonarr tag carries over. Leave it blank to disable tagging. Existing titles and tags stay untouched.

### Sonarr requests

Sonarr defaults to **Individual episodes**. **Full seasons** sends one search with every episode ID Sonarr lists for that season, including episodes outside the guide. Sonarr may download separate episodes. A season counts once toward the daily limit. Acquisitions, import checks, pins and cleanup track each episode separately.

The scope applies to automatic and one-time requests. Replay leaves monitoring off. It skips a full season if it already tracks any episode in it, or if Sonarr reports existing files, monitoring, conflicting downloads or incomplete episode data. Use individual episodes for a partially acquired season managed by Replay.

### Managing existing titles

Stopping Replay leaves the titles and files in Sonarr and Radarr. Automatic requests and cleanup stop with Replay. Keep the database if you want to resume managing those files later. A fresh installation will treat them as existing library content.

Older titles with a `replay-…` folder retain their existing paths and ownership checks. Updating Replay does not move files or remove tags. New episodes of an existing series follow its current Sonarr path.

Replay searches Sonarr and Radarr by title after guide scans. When a full title matches, Replay hides partial results and keeps qualifiers such as (UK) and (2021) distinct. It remembers a unique exact match and requires the release year for movies. For an ambiguous title, open **Match title** in Missing media or the TV guide. Search again if needed, pick the right version and save the match. Episodes of that series share the selection. With automatic requests off, saving a match does not start a download.

The Requests summary counts all recorded attempts across every tab and search filter. The daily count resets at midnight in the time zone set in Settings → Account. A limit of zero displays as Unlimited.

Enable **Automatic requests** to submit confident matches and saved selections during guide refreshes, within the lookahead, daily cap and tracked storage limit. Sonarr must list the requested season. Silo and Seerr request entire seasons. Unresolved matches are skipped. Advanced mappings are optional ID overrides.

**No searches?** Check the status at the top of **Requests** after a guide refresh. Confirm that automatic requests are on, a provider is selected and at least one channel is eligible in **Settings → Channels**. Review unresolved titles in **Missing media**. Existing Sonarr or Radarr titles outside Replay stay protected. A **Check mount** result means Replay needs access to a matched file. Changing cleanup settings won’t start a search.

To remove the storage cap, check **No storage limit**, clear **Storage limit** or enter **0**. With a positive limit, Replay stops new submissions once recorded managed bytes reach the threshold. Pending downloads, season packs, shared-provider media and recycle bins can consume additional space. Use a filesystem quota for a hard limit.

### Retention

Under **Settings → Requests → Storage & cleanup**, check **Disable retention**, clear **Retention** or enter **0** to keep files indefinitely after their last scheduled use. Daily requests, storage and retention have independent checkboxes. Uncheck one to restore its previous positive value. A positive value gives files that many hours before they become eligible for cleanup. Explicitly selecting files for cleanup or choosing **Clean up unused media** when removing channels overrides retention. Choose **Off · preview deletions only** to prevent all deletions. Searches and downloads work with cleanup off.

Removing a channel in **Settings** queues a guide refresh. You can remove every channel, for example before switching XMLTV providers. Replay then publishes an empty guide and playlist, and cleanup stays paused until you add channels and their guide coverage is complete. By default, unused downloads keep their normal grace period, with future airings on the removed channel counted only up to removal time.

Select **Clean up unused media** before saving to skip that grace period for downloads linked to the removed channels. Replay still requires two complete scans at least an hour apart and respects dry run, ownership checks, pins and other channels’ schedules. Pending downloads continue and are checked after import. Older files that Replay cannot link to a channel follow normal retention.

Preview mode shows **Would remove** with the file path in Requests → Acquisitions. Pin a file with **Keep forever**. The dedicated-only setting never authorizes shared deletion. To include shared Sonarr and Radarr instances, select **On · include verified shared library files**. Check the provider recycle bin before enabling deletion. Replay removes individual episode or movie files through the provider and leaves the title in place.

An airing or scheduled substitute extends retention. Replay checks the grace period, complete channel coverage and two eligible scans at least an hour apart. Changing settings or pinning resets confirmation. The second scan must use a guide downloaded after the first, so a longer refresh interval can delay deletion. File identity, path, size, provider ownership and monitoring must still match. Multi-episode files are protected.

Shared files additionally require the recorded provider identity, original path and unchanged tags, a matching completed search command, an initial grab during that command and exactly one successful import. The import must match the successful grab’s download ID and the tracked file’s path and provider file ID. Sonarr queue entries for other identified episodes do not block cleanup. An entry for the same episode, an unclear queue target, a queued Radarr movie, missing history, ambiguous retries or a changed file prevents deletion. This includes one-time requests without a saved override. Earlier shared downloads without recorded search evidence remain protected. Use Keep forever for personal copies because Replay cannot see watchlists or other users’ intentions.

#### Clean up selected files

Open **Requests → Acquisitions** to see why a file is protected, when its grace period ends, or when its next confirmation check can run. The time shown is the earliest eligible check. Actual deletion depends on the refresh interval and a successful scan.

With deletion enabled and a complete guide, select unused managed files and choose **Clean up selected files**. Confirm the selection to override retention for those files. Replay queues a refresh and still requires ownership verification and two eligible scans at least an hour apart. Use **Keep forever** to cancel cleanup for a file. A new scheduled use also cancels early cleanup.

For automatic retries, Replay checks each attempt in order. The first grab must come from the original user-invoked search. Each failed download must have a matching failure record followed within two minutes by an automatic search grab with a new download ID. Manual retries, overlapping attempts, missing records and multiple imports keep the file protected.

### Seerr setup

1. Open **Settings → Connections → Seerr**. Enter the URL reachable from Replay and the API key from Seerr’s General settings. Test connection checks both authentication and read access to requests. Save the connection.
2. Under **Settings → Requests**, choose Seerr for TV, movies or both. Save and let the guide refresh. This selection is independent of library matching and Smart playback.
3. Under **Requests → Missing media** or in the TV guide, select a title and enter its TMDB ID. Confirm the movie or **entire season**. A manual request works with automation disabled. For individual episodes, use Sonarr.
4. Replay checks the title, movie year or TV season and existing activity before submitting. A different season can be requested when another season already exists. Seerr handles approvals and download settings. API key privileges can allow immediate approval.

Replay checks its own active Seerr requests on the guide refresh and minute polling cycle. The history shows the remote request number, approval and availability. Ambiguous responses require review. Failed or declined requests stay recorded to prevent resubmission. Seerr media is never eligible for Replay cleanup. Resolve requests in Seerr before changing servers.

### One-time episode test

With Sonarr set to **Individual episodes**, open a missing episode in Requests. Confirm the match and choose **Request episode**. A successful current scan can support a one-time Sonarr or Radarr request even if another channel has gaps. Cleanup still requires full coverage. The action verifies the title and applies the daily limit, storage limit and duplicate checks. It can add an unmonitored show and issue one episode search even when automatic requests are off. Use **Refresh guide and imports** to check progress. Review an uncertain result in Sonarr before taking further action.

Replay checks pending imports every minute during the first 24 hours. A verified import updates the affected schedules in SQLite without submitting requests or running retention. Refresh the guide in Silo to pick up changes to previously unavailable listings.

### Sync Replay’s guide to Silo

Silo refreshes the M3U channel list and XMLTV program listings separately. A playlist refresh can leave older listings in the guide even when the stream plays the right program.

1. Add Replay’s `guide.xml` as an enabled XMLTV source in Silo. Enable the channels you want in the playlist and check their guide IDs.
2. In **Settings → Connections → Silo**, save a Silo connection with an API key that has permission to list TV guide sources, refresh them and read the resulting jobs.
3. In **Settings → Channels → Automatic guide sync**, select that XMLTV source by name and click **Save changes**. This setting appears only after you save the Silo server URL and API key. Choose **Off** to disable it.

Replay asks Silo to read the selected guide after publishing a changed, nonempty schedule or selecting a new sync target. **Sync now** retries the current published schedule without fetching upstream listings or running requests. Check the timestamp and published counts under **Automatic guide sync**. Only enabled, mapped channels count. If Silo holds an import, it keeps the previous listings. Review the source in Silo before trying again. Replay never forces an import. Keep Silo’s scheduled refresh as a backup.

### Notify Silo about imports

Replay refreshes its guide independently of Silo’s media library. If Silo cannot watch your filesystem for changes, use its built-in **Sonarr/Radarr Webhook** source. This also covers imports made outside Replay.

1. In Silo administration, enable **Autoscan** and add a **Sonarr/Radarr Webhook** source. Choose the provider.
2. If the same folder has different paths in the two containers, add a path rewrite from the provider’s library root to Silo’s library root. Match case and spaces exactly. Use the final library directory, not the download client’s staging folder.
3. Copy the generated webhook URL into the provider’s **Settings → Connect → Webhook**. Treat the URL as a secret. Enable notifications for imports and upgrades, test the connection and save.
4. Repeat for the other provider if needed. Run a library scan once for existing files. Check **Autoscan → Activity** after the next real import.

For custom integrations, Silo’s [scan API](https://github.com/Silo-Server/silo-server/blob/878cd81c9c73fa17494292ac6c96f02f61e74619/docs/scan-api.md) accepts a file or directory path with an administrator API key. The built-in webhook does not require storing this key in the download manager.

### Moving a shared provider

Replay blocks changing a server, root or instance type while tracked titles depend on it. Resolve their ownership before moving a provider.

Failed downloads remain in acquisition history. Replay checks for later retries and imports without submitting another search. A completed search alone does not establish that a download succeeded. An unrelated episode in the same series can be requested independently.

## Administration

### Personal preferences

Choose an accent under Settings → Account → Appearance. It applies across Replay. Star channels in Live to filter by Favorites, or use the compact rows button to fit more stations. Replay stores these choices in SQLite by authentication mode and username, or in a separate shared profile when the proxy username header is blank. Use the same identity on another device to see your settings. Changing your proxy username starts a separate set of preferences.

Guide tiles use blue for series and purple for movies. Open a listing to check what will play, or filter by availability. Channel logos load directly in the browser over HTTPS from the XMLTV feed’s image hosts. Initials appear when a logo is unavailable.

### Management access

Use HTTPS and restrict the service to trusted networks. The M3U playlist, XMLTV guide and live streams remain accessible without signing in so Silo can play them. Replay requires authentication for the UI, previews, reports and changes.

Until setup is complete, restrict access to the intended administrator. The first person to submit a valid username and password on the **Create administrator** page becomes the sole administrator. Use at least 12 characters for the password. Change the password in Settings. Local sessions last up to 12 hours across restarts. Signing out revokes the current session. Changing the password or sign-in method revokes all existing local sessions.

### Reverse proxy sign-in

In **Settings → Account → Authentication**, choose **Local account** or **Trusted proxy**. For proxy sign-in, configure the proxy to authenticate administrators and replace incoming identity headers. Restrict direct access to the backend. Enter the trusted proxy address. With the username header blank, every request from that address gets shared administrator access unless a group restriction applies. Protect every management route at the proxy. Replay cannot distinguish authenticated and anonymous traffic from that address on its own.

Enter a username header for individual preferences or username restrictions. Once configured, the header must contain a single username on every management request. Group restrictions work independently and require a group header and separator. If both lists are configured, both checks must pass. Replay verifies the connecting proxy and any configured identity checks before switching.

To switch back, choose Local account and verify the existing local credentials or create the account if one does not exist. This does not change the external proxy. Settings apply without a restart.

Use a single replica. Back up the entire state volume, including /app/data/replay.db and connections.key. The database and key together can decrypt credentials. guide.db and runtimes.db hold rebuildable listings and file lengths and do not need a backup. Missing channels, gaps, failed refreshes and truncated schedules block cleanup.

### Upgrading an existing installation

On the first start against an existing database, Replay backs it up as before-ui.sqlite and imports the previous application environment once. Keep the old container environment for that first start. If using the updated sample Compose file with an older .env, temporarily supply the old file using `env_file` on the replay service for the migration. Verify the startup summary and the settings in Replay, then remove the old application variables. Existing saved selections take precedence. Fresh installations ignore legacy application variables.

## Tested XMLTV providers

These results cover the feeds tested on December 31, 2026. **Compatible** means Replay loaded the guide and recognized episode numbers or movie categories in at least some listings. Coverage varies by channel, region, and subscription. Matching a particular program also depends on your library.

| Provider | Feed tested | Result | What to expect |
| --- | --- | --- | --- |
| Schedules Direct | Personal seven-day XMLTV feed (`.xml.gz`) | Compatible | Use the XMLTV URL from your account. Replay recognized episode numbers on unrestricted stations. Keep the URL private because it contains your access token. |
| EPGShare | [US2](https://epgshare01.online/epgshare01/epg_ripper_US2.xml.gz) | Compatible | Verified with a running Replay lineup, including guide generation and playback scheduling. |
| EPGShare | [Germany DE1](https://epgshare01.online/epgshare01/epg_ripper_DE1.xml.gz) | Compatible | Replay recognized numbering such as `S1 E2/6`. An episode number alone, such as `E2`, does not establish the season. |
| NZXMLTV | New Zealand Freeview, fixed channel IDs ([XML](https://nzxmltv.com/freeview/guide-static.xml) or [gzip](https://nzxmltv.com/freeview/guide-static.xml.gz)) | Compatible | Both formats produced the same guide. |
| Australian Freeview via i.mjh.nz | [Sydney](https://i.mjh.nz/au/Sydney/epg.xml.gz) | Partially compatible | Replay resolved minor overlaps. Three channels still had conflicting listings that would block a refresh if selected. |
| EPG.pw | [United States](https://epg.pw/xmltv/epg_US.xml.gz) and [Canada](https://epg.pw/xmltv/epg_CA.xml.gz) | Guide import only | Both feeds loaded, but Replay found no usable episode numbers or movie categories in the 48-hour test window. |

**Schedules Direct trial limitation.** The tested trial provided three days of listings for up to 100 stations. Other stations returned `Membership Required` in place of program titles. Replay counts these placeholders toward time coverage, so check actual titles on your chosen stations even if **Test connection** reports full coverage.

For other XMLTV feeds, open **Settings → Connections → XMLTV → Test connection**. Check both the 48-hour coverage and the number of listings with recognized metadata before switching providers. Channel IDs can differ between services, so review your selections in **Settings → Channels** after switching.

## Compatibility and testing

- Supports XMLTV timestamps with numeric offsets or UTC, explicit stop times, `xmltv_ns`, `onscreen` or `SxxExx` episode numbers (including `S1 E2/6`), and movies tagged Movie, Movies or Film. Missing or invalid times are skipped. Replay trims the earlier listing to the next start for overlaps up to 60 seconds. Duplicate starts, nested listings and larger overlaps on selected channels block refresh. Channel IDs accept letters, digits, underscores, dots, colons, parentheses, plus signs, dashes, internal spaces, ampersands and slashes. Replay streams plain and gzip-compressed XML with a 512 MiB limit after decompression. Check numbering for remakes, specials and alternate episode orders.
- Silo mode uses the first readable version under the mapped root. Combined episodes are skipped. Use ordinary single-file videos. The guide lists unavailable slots as Off air. Files with unknown runtimes or insufficient room before the next boundary are skipped. Reconnect after newly acquired media becomes available mid-slot.
- Four concurrent streams maximum. Each viewer starts an FFmpeg software transcode to 960×540 H.264 with the first audio track as stereo AAC or silent fallback. No subtitles, HDR tone mapping, or commercial insertion. Slot transitions restart the encoder and may briefly interrupt playback.
- Run tests with Python 3.13+, `python -m pip install --require-hashes -r requirements.txt` and `python -m unittest`. The tests use a local simulated Silo API. The tests do not require access to a live server.

For a playback smoke test run `docker compose exec -T replay python smoke.py`. It generates a temporary clip, streams three short slots and checks audio and video timestamps.

## Publishing to Docker Hub

The publishing workflow runs on pushes to `main`. It builds one image and runs the unit and playback tests before pushing to the primary registry. To also publish on Docker Hub, create a **public** repository there and configure these Actions settings on the source repository.

| Setting | Kind | Value |
| --- | --- | --- |
| `DOCKERHUB_USERNAME` | Secret | Docker Hub login with access to the repository |
| `DOCKERHUB_TOKEN` | Secret | Docker Hub access token with read and write permissions |
| `DOCKERHUB_REPOSITORY` | Variable | Optional lowercase `namespace/name`. Defaults to `<username>/replay` |
| `PUBLIC_SOURCE_URL` | Variable | Optional public project URL for the image source label |

Leave all Docker Hub settings empty to publish only to the primary registry. Each registry gets a full commit SHA tag. The workflow updates `stable` only while that commit is still the tip of `main`. Consumers can pull `docker.io/<namespace>/<name>:stable` or pin the full SHA. Registry credentials belong in Actions secrets, never in Replay’s runtime environment.
