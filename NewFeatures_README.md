# Additional Features in Plex Dupefinder

This document outlines the additional features added to the Plex Dupefinder Python application.

- [Dry Run Option](#dry-run-option)
- [CSV and JSON Reports](#csv-and-json-reports)
- [Applying an Edited Report](#applying-an-edited-report)
- [Several Plex Servers](#several-plex-servers)
- [Mirrored Servers](#mirrored-servers)
- [Prevent Plex Optimized Versions](#preventing-plex-optimized-versions)
- [Handle Unavailable Files](#handling-unavailable-media-files)
- [Delete .TS Files](#deleting-extra-ts-files)
- [Skip Other Dupes (only delete Unavailable and .TS)](#skipping-other-duplicate-checks-batch-mode)
- [Docker Image Support](#docker-image-support)
- [Additional Scoring Options](#additional-scoring-options)
- [Activity Log Date & Timezone](#activity-log-date--timezone)
- [Radarr & Sonarr Support](#radarr--sonarr-support)
- [Upgrading](#upgrading)

## Dry Run Option

Every run is a dry run unless **both** of these are true:

- `DRY_RUN` is `false` in `config.json`
- `--delete` is given on the command line

`--dry-run` always wins over `--delete`. `--auto` decides without prompting, but does not allow deletions by itself.

### What a real run checks

- **Before:** Plex looks at the files again. Nothing is removed unless the copy to keep is still there, with the same path and size.
- **After:** Plex is asked again, for up to 20 seconds. A file only counts as deleted once Plex no longer lists it. If Plex refuses or still lists it, the report says `delete_failed`.
- If a file to remove is already missing from disk, its leftover entry in Plex is removed.

## CSV and JSON Reports

`--csv` and `--json` write a report of every duplicate, in dry runs and real runs alike. Use either or both. Without a path they go to `reports/<time>.csv` and `reports/<time>.json`; or give one, such as `--csv /app/reports/tv.csv`.

There is one CSV row per file, with what helps you decide in the first columns. `size_gb`, `bitrate_mbps` and `duration_min` are there to read and sort by; `size_bytes` is the exact size that `--apply` checks. The `action` column is one of:

| Action | Meaning |
|---|---|
| `keep` | The copy to keep |
| `would_delete` | Dry run: would have been deleted |
| `deleted` / `delete_failed` | Real run: the result. `deleted` means Plex was asked again and no longer lists the file |
| `review` | Not clear-cut, nothing removed. See `reason` |
| `skipped` | Left alone: your choice, `SKIP_LIST`, or an interrupted run |

## Applying an Edited Report

Let the tool write a report, change what you disagree with, and give it back:

1. `plex_dupefinder --auto --csv plan.csv`
2. Edit the `action` column. Leave the other columns as they are.
3. `plex_dupefinder --apply plan.csv` shows what would happen. Nothing is deleted.
4. `plex_dupefinder --apply plan.csv --delete` carries it out. `DRY_RUN` must be `false` in `config.json`, as always.

| Action in the file | What happens |
|---|---|
| `keep` | The copy stays. Every title needs at least one before anything in it is deleted |
| `delete` or `would_delete` | The copy is deleted |
| `review`, `skipped`, empty, or no row | Left alone |

`would_delete` is what the tool wrote itself, so an unedited report carries out the tool's own decisions. Add `--only-edited` to delete only the rows you marked `delete`. That way you can work through a long report in batches.

Nothing is scored again. Before deleting, each file is checked in Plex once more, and the title is left alone and reported when:

- a path or size no longer matches the report, or the kept file is missing
- no copy marked `keep` is left
- Plex listed the copies as different titles when the report was made
- a deleted file has the same name and size as a kept one, as it may be the same file
- a deleted file also holds another episode that has no kept copy
- the file is in `SKIP_LIST`

A file with a mistake in it, such as an unknown action or a missing column, is refused before anything is deleted. JSON reports work too. In Excel, save as **CSV UTF-8**.

If Radarr/Sonarr is enabled and tracks a file you delete, you get a warning, because it may download the title again.

### Importing the kept file into Radarr/Sonarr

Set `IMPORT_KEPT_FILE` to `true` under `SCORING` > `CONFLICTS` to have the copy you keep imported first. The other copy is only deleted once Radarr/Sonarr confirms that it tracks the kept one, and the title is rescanned afterwards. If anything is unclear or fails, nothing is deleted. A dry run shows which imports would be made, and changes nothing. With `--apply`, Radarr/Sonarr checks every file for this. In other dry runs it checks one file per show or movie in full and judges the rest by name, because it has to open each file. Real runs always check every file.

- This is the only setting that lets the tool change something in Radarr/Sonarr. It is off by default. When it is on, it is used by `--apply`, automatic runs and prompts alike.
- The kept file must be in the title's own folder. From anywhere else, Radarr/Sonarr would treat it as a new download and delete the tracked file itself.
- Exactly one copy of the title must be marked `keep`.
- Your choice wins, even if Radarr/Sonarr does not see the kept file as an upgrade. If the title is monitored, it may still replace the file later with one it prefers.

With several servers, each server or server group only gets the rows with its name in the `server_group` column.

## Several Plex Servers

To clean up more than one server with one command, list them under `PLEX` > `SERVERS` in `config.json`. Leave the list empty for a single server.

```json
"PLEX": {
  "LIBRARIES": ["Movies", "TV"],
  "SERVER_URL": "",
  "AUTH_TOKEN": "your-token",
  "SERVERS": [
    {"NAME": "one", "SERVER_URL": "http://one:32400"},
    {"NAME": "two", "SERVER_URL": "http://two:32400", "AUTH_TOKEN": "other-token", "LIBRARIES": ["Films"]}
  ]
}
```

`AUTH_TOKEN` and `LIBRARIES` can be left out of a server to use the ones above the list. Once the list has servers, only those are used.

- Each server is handled on its own, unless it is [mirrored](#mirrored-servers), with its own reports, `activity-<name>.log` and `decisions-<name>.log`.
- Automatic dry runs go side by side. Prompts and real deletions go one server at a time.
- If one server fails, the others still run, and the exit code is not 0.
- `--server one` runs only that server. Repeat it for more.
- All servers use the same Radarr/Sonarr settings.

## Mirrored Servers

If servers hold the same files, give them the same `SERVER_GROUP` name. Each title is then decided once, and deleted on all of them. Servers without `SERVER_GROUP` stay independent, and you can have both.

```json
"SERVERS": [
  {"NAME": "one", "SERVER_GROUP": "home", "SERVER_URL": "http://one:32400"},
  {"NAME": "two", "SERVER_GROUP": "home", "SERVER_URL": "http://two:32400"}
]
```

- **Every server is scanned in full**, so a duplicate that is only on one of them is found too. There is no main server.
- **One report.** `server_group` holds the group name, `servers` the servers that have the file, and `file` the path inside the library.
- **Files are matched by their path inside the library and their size.** The library folders themselves may be in different places.
- **A server never loses a copy unless the one you keep is on that same server.** Before deleting, the files are checked on every server that would lose one. If one check fails, the title is left alone everywhere.
- **Each deletion is confirmed on each server.** If one server fails, the others continue, and `reason` names the one that failed. Run the same report with `--apply` again to finish.

A title goes to review when:

| What differs | What you can do |
|---|---|
| The copy to keep is not on a server that would lose one | Mark the copy to keep for that server `keep` as well |
| The servers match the files to different titles | Fix the match in Plex, or decide in the report and use `--apply` |
| A file has the same path but another size | Make the files the same first. `--apply` refuses these |
| One server lists the copies as separate titles | Use Split Apart or Merge in Plex. `--apply` refuses these |

Good to know:

- All servers of a group must answer, or the run stops before it deletes anything.
- `--server one` handles only that server of the group.
- When a copy is missing from the duplicates of one server, that server's full file list is read once. In a large library this adds a little time.
- `--apply` does not repeat the `FIND_UNAVAILABLE` and `FIND_EXTRA_TS` cleanup.
- The tool does not copy files between servers, and does not need to know what does. "Deleted" means that Plex on each server no longer lists the file. Something else could still put a file back later.
- `FIND_DUPLICATE_FILEPATHS_ONLY` handles each server on its own.

## Preventing Plex Optimized Versions

Plex Optimized Versions are automatically excluded from consideration as duplicates. This enhancement improves the accuracy of duplicate detection by excluding files that Plex has optimized for streaming.

However, to address rare instances where Plex incorrectly identifies files as non-optimized versions, users can configure the application to exclude files located under the "Plex Versions" folder from duplicate consideration. This option is controlled by the `SKIP_PLEX_VERSIONS_FOLDER` parameter in the `config.json` file. Media files under the "Plex Versions" folder will be ignored during duplicate identification, providing an additional layer of accuracy to the duplicate detection process.

## Handling Unavailable Media Files

The application now has the ability to remove entries from Plex for media files marked as 'Unavailable'. This functionality is controlled by the `FIND_UNAVAILABLE` parameter in the `config.json` file. Plex Dupefinder will attempt to delete the entry associated with unavailable media files, excluding cases where Plex reports a file size for an unavailable file. This precautionary measure prevents accidental deletion of valid files.

## Deleting Extra .TS Files

A new option, `FIND_EXTRA_TS`, allows users to delete all `.TS` files when a non-`.TS` file is present in the duplicate list. This feature is particularly useful for cleaning up recordings when a higher-quality, non-recorded version is available. By enabling this option, users can ensure that their media library remains clutter-free and optimized for better-quality content.

## Skipping Other Duplicate Checks (Batch Mode)

The `SKIP_OTHER_DUPES` option in the `config.json` file enables users to skip other duplicate checks when not using the `AUTO_DELETE` option. This allows features like `FIND_UNAVAILABLE` and `FIND_OTHER_TS` to be run in batch mode or on a scheduled task unattended, enhancing the flexibility and automation capabilities of Plex Dupefinder.

Alternatively, users can pass the `--skip-other-dupes` parameter from the command line to temporarily activate this feature.

## Docker Image Support

A Dockerfile is provided with Plex Dupefinder, allowing users to build a local image for running Plex Dupefinder instead of installing additional software locally. This enhances portability and simplifies the deployment process, enabling users to run Plex Dupefinder in various environments without additional dependencies. For detailed instructions on building and using the Docker image, please see `Dockerfile_README.md`.

## Additional Scoring Options

Three additional options (`SCORE_VIDEOBITRATE`, `SCORE_AUDIOCHANNELS`, and `VIDEO_HEIGHT_MULTIPLIER`) have been added in the `config.json` that allow customization of how each of those metadata components impact the score of an item. 

`SCORE_AUDIOCHANNELS` is the simplest with a simple true/false definition that adds score value based on the number of audio channels that exist in the file or not. 

`VIDEO_HEIGHT_MULTIPLIER` is the next simplest as it enables adjusting just how much the height (i.e. the "1080" in a 1920x1080 resolution video) impacts the overall score. This allows for example a 1920x1080 video that is otherwise similar to a 1920x800 video to score much higher. The default & original value for this attribute is 2.

`SCORE_VIDEOBITRATE` combines both of these aspects into a single dictionary definiton. This can easily be toggled off entirely by changing **enabled** to `false` or the multiplier can be adjusted from the default setting of `2` if desired.

## Activity Log Date & Timezone

The `activity.log` file now tracks the date of every line as well as the timezone defined in the `config.json` file. The default value is UTC which mirrors the original script's functionality, if you would like to see the logs reported in a different timezone (such as the one your server is hosted in), update the `LOGGING_TIMEZONE` config value to match the **TZ_Identifier** from the table in [this wikipedia page](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones). This will properly align with any shifts for daylight savings time.

## Radarr & Sonarr Support

Added support to use Radarr and/or Sonarr as the file selector. This is most useful if you have custom scoring formats (such as those from [TRaSH Guides](https://trash-guides.info/)) for your Radarr or Sonarr installation already defined, allowing you to use those configurations rather than having to recreate the same or different settings in this tool.

When the `RADARR` or `SONARR` setting has the **enabled** option set to `true`, Plex Dupefinder will use the configured **url** and **api_key** to query Radarr or Sonarr for which file it has imported for a given movie or episode.

With `AUTO_DELETE` or `--auto`, the best copy is kept, and the tracked file when there is no real difference. Copies are compared in this order:

1. **Negative custom format score.** A copy at 0 or higher beats one below 0, whatever the resolution.
2. **Resolution**, from Plex.
3. **Custom format score**, using the title's own quality profile, when the release group of both copies is known.
4. **Source, bitrate within the same codec, and audio channels**, when scores tie or a group is unknown.
5. **Dupefinder score**, when those three disagree.

Titles are found in Radarr/Sonarr by the TVDB, TMDB or IMDb id that Plex has, or else by the folder Radarr/Sonarr keeps the title in. No id is needed in your folder or file names.

If the best copy is not the tracked one, what happens depends on [`IMPORT_KEPT_FILE`](#importing-the-kept-file-into-radarrsonarr). When it is on, the copy is imported first. When it is off, the title goes to review.

A missing release group counts as unknown, not bad: the `No-RlsGroup` penalty is ignored. Radarr/Sonarr reads the group from the file name, so any naming it understands works. Groups in older names such as `[WEBDL-1080p, NTb].mkv`, which it does not read, are recovered for scoring. This happens in memory only: no file is renamed, and nothing is changed in Radarr or Sonarr.

Nothing is removed, and the title is marked for review, when:

- Radarr/Sonarr returns an error, does not know the title or episode, or tracks a file that is not among the copies
- Radarr/Sonarr knows the title but has no file for it, and `IMPORT_KEPT_FILE` is off. When it is on, the best copy is imported
- the untracked copy looks better, and `IMPORT_KEPT_FILE` is off or Radarr/Sonarr cannot import that copy. Deleting the tracked file could make it download the title again
- the dupefinder scores are tied when they have to decide, or both custom format scores are negative and disagree with the resolution
- the folder names carry different IDs or years, such as `{tmdb-259453}` and `{tmdb-3597}`. Plex has probably matched one of them to the wrong title; use Split Apart, then Fix Match
- runtimes differ by more than 7%, the files cover different episodes, or they may be one file reached by two paths
- a removed copy has more than twice the bitrate of the kept one, or has surround sound while the kept one is stereo

Some reasons in the report point to something you can fix:

| `reason` | What to do |
|---|---|
| `episode not in sonarr; file name matches ...` | The files are probably in the folder of the wrong show. Move them, or delete them if the other show already has the episode |
| `episode not in sonarr` | Refresh the show in Sonarr, or check the episode number in Plex |
| `show not found in sonarr`, `movie not found in radarr` | Add it there, or check that Plex matched it to the right title |
| `sonarr has no file for this title` | Turn on `IMPORT_KEPT_FILE` to import the best copy |
| `the file sonarr tracks is not among the copies` | Rescan the title in Sonarr and in Plex |

Without Radarr/Sonarr, the highest dupefinder score is kept. The last three checks still apply, and tied scores go to review. Radarr and Sonarr are optional, and off by default.

If either is enabled but does not answer at startup, the run stops, unless it only does cleanup (`SKIP_OTHER_DUPES`) or `FIND_DUPLICATE_FILEPATHS_ONLY`, which do not use it.

If `AUTO_DELETE` is disabled, the tracked file is marked with a ⭐ and the "r" option selects it.

These limits and lists can be changed under `SCORING` > `CONFLICTS` in `config.json`:

| Setting | Default | Meaning |
|---|---|---|
| `ALWAYS_KEEP_TRACKED` | `false` | Always keep the file Radarr/Sonarr tracks, even if another copy looks better. Copies that may not be interchangeable (different runtimes, episodes or folder IDs, or possibly the same file) still go to review |
| `IMPORT_KEPT_FILE` | `false` | If another copy than the tracked one is kept, import it into Radarr/Sonarr before the tracked one is deleted. See [Importing the kept file](#importing-the-kept-file-into-radarrsonarr) |
| `UNTRACKED_USES_SCORE` | `false` | For titles Radarr/Sonarr has no file for, use the dupefinder score instead of review. With `IMPORT_KEPT_FILE`, this only applies to titles and episodes Radarr/Sonarr does not know |
| `REVIEW_BITRATE_RATIO` | `2` | Review if a removed copy has more than this many times the kept bitrate. `0` turns it off |
| `REVIEW_SURROUND_LOSS` | `true` | Review if surround sound would be removed and stereo kept |
| `RUNTIME_TOLERANCE_SECONDS`, `RUNTIME_TOLERANCE_PERCENT` | `60`, `7` | Review if runtimes differ by more than the larger of the two. Small differences are often just the credits |
| `BITRATE_MARGIN_PERCENT` | `25` | Smaller bitrate differences count as a tie |
| `SOURCE_RANKS` | Remux > Bluray > WEB > HDTV > DVD/SDTV | Higher is better. Give two sources the same number to treat them as equal |
| `UNKNOWN_GROUP_FORMATS` | `No-RlsGroup` | Your custom formats that only mean "no release group found" |
| `PLACEHOLDER_GROUPS` | `Sonarr`, `Radarr`, `MIXED`, ... | Names that are not real release groups |
| `RECOVER_BRACKET_GROUPS` | `true` | Read the group from names like `[WEBDL-1080p, NTb].mkv` |

## Upgrading

- **Automatic setups stop deleting until you add `--delete`.** Before, `AUTO_DELETE` with `DRY_RUN` off was enough.
- The first run adds the new settings to `config.json` and stops, so you can check them. Run it again to continue.
- More titles go to review instead of being decided automatically, with or without Radarr/Sonarr. Among them are tied scores, copies with the same name and size, copies whose folder names carry different IDs or years, and copies with different runtimes.
- If the file Radarr/Sonarr tracks is not the better copy, the title goes to review, or the better copy is imported first with `IMPORT_KEPT_FILE`. Set `ALWAYS_KEEP_TRACKED` to `true` to keep the tracked file as before.
- Titles Radarr/Sonarr has no file for now go to review. Set `UNTRACKED_USES_SCORE` to `true` to score them as before.
- `docker run` still runs the tool once and exits. The new `docker-compose.yml` keeps a container up instead. Inside the image the command is now `dupefinder`, not `/plex_dupefinder`. See [Dockerfile_README.md](Dockerfile_README.md).
