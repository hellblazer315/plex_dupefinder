#!/usr/bin/env python3

# === Import Standard Libraries ===
import itertools
import logging
import os
import sys
import time
import argparse
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatch
from tabulate import tabulate
from datetime import datetime
from pytz import timezone

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

# === Import Project Config ===
from config import cfg
from arr import ArrClient, ArrError
from conflicts import decide_by_score, decide_with_arr, keep, mark_tracked, review
from mirrors import Listing, combine, inside_library, single
from plan import Plan, PlanError, copy_key, plan_servers, read_plan, related_titles, report_path
from report import Report
from servers import Server, run_servers, server_names, server_runs

# === Ensure URL Compatibility ===
try:
    from urlparse import urljoin  # Python 2
except ImportError:
    from urllib.parse import urljoin  # Python 3

# === Import External Libraries ===
from plexapi.exceptions import NotFound
from plexapi.server import PlexServer
import requests

############################################################
# START
# Command-line arguments, the run lock and the choice of server
############################################################

BANNER = r"""
       _                 _                   __ _           _
 _ __ | | _____  __   __| |_   _ _ __   ___ / _(_)_ __   __| | ___ _ __
| '_ \| |/ _ \ \/ /  / _` | | | | '_ \ / _ \ |_| | '_ \ / _` |/ _ \ '__|
| |_) | |  __/>  <  | (_| | |_| | |_) |  __/  _| | | | | (_| |  __/ |
| .__/|_|\___/_/\_\  \__,_|\__,_| .__/ \___|_| |_|_| |_|\__,_|\___|_|
|_|                             |_|

#########################################################################
# Maintainer:    hellblazer315                                          #
# Current URL:    https://github.com/hellblazer315/plex_dupefinder      #
# Original Author:   l3uddz                                             #
# Source URL:      https://github.com/l3uddz/plex_dupefinder            #
# --                                                                    #
#         Part of the Cloudbox project: https://cloudbox.works          #
#########################################################################
#                   GNU General Public License v3.0                     #
#########################################################################
"""

# Process command-line arguments
# Create argument parser
parser = argparse.ArgumentParser(
    description='Find duplicate media in your Plex Library and remove lowest-rated (based on user-specified scoring) versions.')
# Add arguments
parser.add_argument('--dry-run', action='store_true', help='Simulate deletions without making actual changes. Temporarily sets DRY_RUN.')
parser.add_argument('--skip-other-dupes', action='store_true', help='Skip interactive or automatic deletion logic for other dupes. Temporarily sets SKIP_OTHER_DUPES')
parser.add_argument('--delete', action='store_true', help='Really delete files. Also needs DRY_RUN set to false in config.json. Without this option every run is a dry run.')
parser.add_argument('--auto', action='store_true', help='Decide without prompting. Temporarily sets AUTO_DELETE; does not allow deletions by itself.')
parser.add_argument('--csv', nargs='?', const='', metavar='PATH', help='Write a CSV report, by default to reports/<time>.csv.')
parser.add_argument('--json', nargs='?', const='', metavar='PATH', help='Write a JSON report, by default to reports/<time>.json.')
parser.add_argument('--apply', metavar='PATH', help='Carry out the actions in an edited CSV or JSON report instead of deciding. Only a preview without --delete.')
parser.add_argument('--only-edited', action='store_true', help='With --apply: only delete rows marked "delete", not the "would_delete" rows the tool wrote.')
parser.add_argument('--server', action='append', metavar='NAME', help='Only use this server from PLEX > SERVERS. Can be repeated. Default: all of them.')
parser.add_argument('--child', metavar='RUN', help=argparse.SUPPRESS)  # started by run_servers, which holds the lock
# Parse the arguments
args = parser.parse_args()
if args.only_edited and not args.apply:
    parser.error('--only-edited needs --apply')
if args.apply and args.skip_other_dupes:
    parser.error('--apply cannot be combined with --skip-other-dupes')
if not args.child:
    print(BANNER)
    print("Initialized")
# Override config values if arguments passed
if args.delete and not args.dry_run and cfg['RUNTIME']['DRY_RUN']:
    print("--delete ignored: DRY_RUN is true in config.json")
if args.dry_run or not args.delete:
    cfg['RUNTIME']['DRY_RUN'] = True
if args.auto:
    cfg['RUNTIME']['AUTO_DELETE'] = True
if args.skip_other_dupes:
    cfg['RUNTIME']['SKIP_OTHER_DUPES'] = True
if args.apply:
    if cfg['RUNTIME']['FIND_DUPLICATE_FILEPATHS_ONLY']:
        sys.exit("--apply cannot be used while FIND_DUPLICATE_FILEPATHS_ONLY is on in config.json")
    # The file decides: no prompts, and none of the cleanup steps
    cfg['RUNTIME'].update(AUTO_DELETE=True, SKIP_OTHER_DUPES=False, FIND_UNAVAILABLE=False, FIND_EXTRA_TS=False)

# Runs must not overlap. The lock is next to the script, so containers sharing the folder
# see it too. It is released when the script exits.
# Windows has no fcntl, so runs are not guarded there.
run_lock = None if args.child else open(os.path.join(os.path.dirname(os.path.realpath(sys.argv[0])), 'plex_dupefinder.lock'), 'w')
try:
    if fcntl and run_lock:
        fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("Stopping: another run is still active.")
    sys.exit(3)

# Several servers: one run each, or one for all servers of a mirror. Dry runs without prompts go side by side, the rest one at a time.
try:
    all_servers = server_names(cfg['PLEX'])
    # Entries with the same path are a problem of one server, so there each is on its own
    runs = server_runs(cfg['PLEX'], together=not cfg['RUNTIME']['FIND_DUPLICATE_FILEPATHS_ONLY'])
except ValueError as e:
    sys.exit("Check PLEX > SERVERS in config.json: %s" % e)
unknown = [name for name in args.server or [] if name not in all_servers]
if unknown:
    sys.exit("Unknown server: %s. In config.json: %s" % (", ".join(unknown), ", ".join(all_servers) or "no SERVERS"))
if args.server:
    runs = {run: [n for n in names if n in args.server] for run, names in runs.items()}
chosen = [args.child] if args.child else [run for run, names in runs.items() if names]
plan_rows = None
if args.apply:
    try:
        plan_rows = read_plan(args.apply)
        if not args.child:
            chosen = plan_servers(plan_rows, list(runs), chosen)
            if all_servers and not chosen:
                raise PlanError("it has nothing for the chosen server")
    except PlanError as e:
        sys.exit("Cannot use %s: %s" % (args.apply, e))
if len(chosen) > 1:
    unattended = cfg['RUNTIME']['AUTO_DELETE'] or cfg['RUNTIME']['SKIP_OTHER_DUPES']
    sys.exit(run_servers(chosen, cfg['RUNTIME']['DRY_RUN'] and unattended, run_lock if fcntl else None))
run_name = chosen[0] if chosen else None
server_suffix = '-' + run_name if run_name else ''
servers = {name: Server(cfg['PLEX'], name) for name in (runs[run_name] if run_name else [None])}

############################################################
# INIT (LOGGER & PLEX SERVER SETUP)
# Configure logger timezone based on configuration
# tz is used globally for consistent timezone-aware logging
# tz_abbr and utc_offset are passed as extras to log statements
############################################################


# Set up timezone from config
tz_str=cfg['RUNTIME']['LOGGING_TIMEZONE']
tz=timezone(tz_str)
tz_abbr = datetime.now(tz).strftime('%Z')
utc_offset = int(datetime.now(tz).strftime('%z')) // 100
log_tz = {'timezone': tz_abbr, 'utc_offset': utc_offset}

# Ensure logger uses correct timezone for timestamps
logging.Formatter.converter = lambda *args: datetime.now(tz=tz).timetuple()

# Define location for activity logs (next to the script)
log_filename = os.path.join(os.path.dirname(os.path.realpath(sys.argv[0])), 'activity%s.log' % server_suffix)

# Configure logger
logging.basicConfig(
    filename=log_filename,
    level=logging.DEBUG,
    format='[%(asctime)s %(timezone)s(%(utc_offset)s)] %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

# Silence excessive output from urllib3 (used by requests)
logging.getLogger('urllib3.connectionpool').disabled = True

# Main logger instance for this script
log = logging.getLogger("Plex_Dupefinder")

# Connect to each Plex server. Mirrored servers are only handled when all of them answer.
for server in servers.values():
    try:
        server.plex = PlexServer(server.url, server.token)
    except Exception:
        log.exception("Exception connecting to server %r", server.url, extra=log_tz)
        print(f"Could not connect to {server.url}. Check SERVER_URL and AUTH_TOKEN in config.json.")
        sys.exit(1)


def on_server(name):
    """'[name] ' before messages about one of several mirrored servers."""
    return "[%s] " % name if len(servers) > 1 else ""

############################################################
# PLEX METHODS
# Methods that interact with the Plex API to fetch duplicates,
# determine section types, extract media metadata, compute
# scoring metrics, and handle deletion of media items.
############################################################


def get_dupes(plex, plex_section_name):
    """
    Query Plex for duplicate media items in the given library section.
    If configured, only consider items with identical file paths.
    """
    sec_type = get_section_type(plex, plex_section_name)
    dupe_search_results = plex.library.section(plex_section_name).search(duplicate=True, libtype=sec_type)

    dupe_search_results_new = dupe_search_results.copy()
    if cfg['RUNTIME']['FIND_DUPLICATE_FILEPATHS_ONLY']:
        for dupe in dupe_search_results:
            # Only keep items where all locations match the first one
            if any(x != dupe.locations[0] for x in dupe.locations):
                dupe_search_results_new.remove(dupe)

    log.info("Plex Dupe Finder Start - %s Library", plex_section_name, extra=log_tz)
    return dupe_search_results_new


def get_section_type(plex, plex_section_name):
    """
    Determine whether the given library section contains TV shows or movies.
    Required to perform a proper duplicate search.
    """
    try:
        plex_section_type = plex.library.section(plex_section_name).type
    except Exception:
        log.exception("Exception occurred while trying to lookup the section type for Library: %s", plex_section_name)
        exit(1)
    return 'episode' if plex_section_type == 'show' else 'movie'


def get_score(media_info):
    """
    Calculate a custom score for a media item based on codecs, resolution,
    filename patterns, bitrate, duration, dimensions, audio channels, and size.
    Scoring logic is configurable in the config file.
    """
    score = 0

    # Score based on audio codec
    for codec, codec_score in cfg['AUDIO_CODEC_SCORES'].items():
        if codec.lower() == media_info['audio_codec'].lower():
            score += int(codec_score)
            log.debug("Added %d to score for audio_codec being %r", int(codec_score), str(codec), extra=log_tz)
            break

    # Score based on video codec
    for codec, codec_score in cfg['VIDEO_CODEC_SCORES'].items():
        if codec.lower() == media_info['video_codec'].lower():
            score += int(codec_score)
            log.debug("Added %d to score for video_codec being %r", int(codec_score), str(codec), extra=log_tz)
            break

    # Score based on video resolution category 
    for resolution, resolution_score in cfg['VIDEO_RESOLUTION_SCORES'].items():
        if resolution.lower() == media_info['video_resolution'].lower():
            score += int(resolution_score)
            log.debug("Added %d to score for video_resolution being %r", int(resolution_score), str(resolution), extra=log_tz)
            break

    # Score based on keywords in filename
    for filename_keyword, keyword_score in cfg['FILENAME_SCORES'].items():
        for filename in media_info['file']:
            if fnmatch(os.path.basename(filename.lower()), filename_keyword.lower()):
                score += int(keyword_score)
                log.debug("Added %d to score for match filename_keyword %s", int(keyword_score), filename_keyword, extra=log_tz)
                
    # Score based on video bitrate (if enabled)
    if cfg['SCORING']['SCORE_VIDEOBITRATE']['enabled']:
        score += int(media_info['video_bitrate']) * cfg['SCORING']['SCORE_VIDEOBITRATE']['multiplier']
        log.debug("Added %d to score for video bitrate being %r",
                  int(media_info['video_bitrate']) * cfg['SCORING']['SCORE_VIDEOBITRATE']['multiplier'],
                  str(media_info['video_bitrate']), extra=log_tz)
        
    # Score based on video duration
    score += int(media_info['video_duration']) / 300
    log.debug("Added %d to score for video duration being %r",
              int(media_info['video_duration']) / 300,
              str(media_info['video_duration']), extra=log_tz)

    # Score based on video resolution width
    score += int(media_info['video_width']) * 2
    log.debug("Added %d to score for video width being %r",
              int(media_info['video_width']) * 2,
              str(media_info['video_width']), extra=log_tz)

    # Score based on video resolution height
    score += int(media_info['video_height']) * cfg['SCORING']['VIDEO_HEIGHT_MULTIPLIER']
    log.debug("Added %d to score for video height being %r",
              int(media_info['video_height']) * cfg['SCORING']['VIDEO_HEIGHT_MULTIPLIER'],
              str(media_info['video_height']), extra=log_tz)

    # Score based on number of audio channels (if enabled)
    if cfg['SCORING']['SCORE_AUDIOCHANNELS']:
        score += int(media_info['audio_channels']) * 1000
        log.debug("Added %d to score for audio channels being %r",
                  int(media_info['audio_channels']) * 1000,
                  str(media_info['audio_channels']), extra=log_tz)

    # Score based on file size (if enabled)
    if cfg['SCORING']['SCORE_FILESIZE']:
        score += int(media_info['file_size']) / 100000
        log.debug("Added %d to score for total file size being %r",
                  int(media_info['file_size']) / 100000,
                  str(media_info['file_size']), extra=log_tz)

    return int(score)

def plex_ids(item):
    """The ids Plex has for a movie or show: {'tvdb': '1', 'tmdb': '2', 'imdb': 'tt3'}."""
    pairs = (guid.id.split("?")[0].partition("://") for guid in safe_getattr(item, 'guids', default=[]))
    return {site: value for site, _, value in pairs if site in ('tvdb', 'tmdb', 'imdb') and value}


def get_item_metadata(server, item):
    metadata = {
        'media_type': safe_getattr(item, 'type', default=None, label="Media item has no type"),
        'tmdb_id': 0,
        'tvdb_id': 0,
        'ids': {}
    }

    if item.type == 'movie':
        metadata['ids'] = plex_ids(item)
        guids = safe_getattr(item, 'guids', default=[], label="Media item has no guids")
        for guid in guids:
            if guid.id.startswith("tmdb://"):
                try:
                    metadata['tmdb_id'] = int(guid.id.replace("tmdb://", "").split("?")[0])
                except ValueError:
                    log.warning(f"Failed to extract TMDB ID from guid: {guid.id}", extra=log_tz)

    elif item.type == 'episode':
        series_key = item.grandparentRatingKey
        metadata['series_key'] = safe_getattr(item, 'grandparentRatingKey', default=0)
        metadata['season_number'] = safe_getattr(item, 'parentIndex', default=None)
        metadata['episode_number'] = safe_getattr(item, 'index', default=None)

        if series_key not in server.series:
            try:
                server.series[series_key] = plex_ids(server.plex.fetchItem(series_key))
            except Exception:
                log.exception("Unable to retrieve the ids of the series for item: %r", item.title, extra=log_tz)
        metadata['ids'] = server.series.get(series_key, {})
        tvdb_id = metadata['ids'].get('tvdb', '')
        metadata['tvdb_id'] = int(tvdb_id) if tvdb_id.isdecimal() else 0

    return metadata

def get_media_info(item, item_metadata):
    """
    Extract relevant metadata from a Plex media item object.
    This includes codecs, resolution, bitrate, dimensions,
    audio streams, filenames, file sizes, and existence state.
    """
    info = {
        'id': 'Unknown',
        'video_bitrate': 0,
        'audio_codec': 'Unknown',
        'audio_channels': 0,       # Total of all audio tracks, used by get_score
        'main_audio_channels': 0,  # Main track only, used to compare copies
        'video_codec': 'Unknown',
        'video_resolution': 'Unknown',
        'video_width': 0,
        'video_height': 0,
        'video_duration': 0,
        'file': [],
        'file_short': [],
        'multipart': False,
        'file_exists': True,  # Used with FIND_UNAVAILABLE
        'file_exts': {},      # Used with FIND_EXTRA_TS; It is an array whose keys are the file extensions and whose values are the count of media with that file extension
        'file_size': 0,
        'media_type': 'Unknown',
        'tmdb_id': 0,
        'tvdb_id': 0,
        'ids': {},
        'series_key': 0,
        'season_number': 0,
        'episode_number': 0
    }

    # Retrieve attributes with logging & fallback
    info['id'] = safe_getattr(item, 'id', default='Unknown', label="Media item has no id")
    info['video_bitrate'] = safe_getattr(item, 'bitrate', default=0, label="Media item has no bitrate")
    info['video_codec'] = safe_getattr(item, 'videoCodec', default='Unknown', label="Media item has no videoCodec")
    info['video_resolution'] = safe_getattr(item, 'videoResolution', default='Unknown', label="Media item has no videoResolution")
    info['video_height'] = safe_getattr(item, 'height', default=0, label="Media item has no height")
    info['video_width'] = safe_getattr(item, 'width', default=0, label="Media item has no width")
    info['video_duration'] = safe_getattr(item, 'duration', default=0, label="Media item has no duration")
    info['audio_codec'] = safe_getattr(item, 'audioCodec', default='Unknown', label="Media item has no audioCodec")
    info['media_type'] = item_metadata.get('media_type', 'Unknown') if item_metadata else 'Unknown'
    info['ids'] = item_metadata.get('ids', {}) if item_metadata else {}
    if info['media_type'] == 'movie':
        # Extract Movie specific metadata
        info['tmdb_id'] = item_metadata.get('tmdb_id', 0) if item_metadata else 0
    elif info['media_type'] == 'episode':
        # Extract TV specific metadata
        info['tvdb_id'] = item_metadata.get('tvdb_id', 0) if item_metadata else 0
        info['series_key'] = item_metadata.get('series_key', 0) if item_metadata else 0
        info['season_number'] = item_metadata.get('season_number') if item_metadata else None
        info['episode_number'] = item_metadata.get('episode_number') if item_metadata else None


    info['main_audio_channels'] = safe_getattr(item, 'audioChannels', default=0)

    # Get Audio Channels
    try:
        for part in item.parts:
            for stream in part.audioStreams():
                if stream.channels:
                    log.debug(f"Added {stream.channels} channels for {stream.title if stream.title else 'Unknown'} audioStream", extra=log_tz)
                    info['audio_channels'] += stream.channels
        if info['audio_channels'] == 0:
            info['audio_channels'] = item.audioChannels if item.audioChannels else 0

    except AttributeError:
        log.debug("Media item has no audioChannels", extra=log_tz)

    # Check if media has multiple parts (e.g. CD1/CD2)
    if len(item.parts) > 1:
        info['multipart'] = True

    # If multiple parts, loop through each part to extract path/size/existence
    for part in item.parts:
        info['file'].append(part.file)
        shortenedFilePath = os.path.join('/', *info['file'][0].split('/')[-3:])
        info['file_short'].append(shortenedFilePath)
        info['file_size'] += part.size if part.size else 0

        if cfg['RUNTIME']['FIND_UNAVAILABLE'] and not part.exists:
            info['file_exists'] = False

        if cfg['RUNTIME']['FIND_EXTRA_TS']:
            name, ext = os.path.splitext(part.file)
            ext = ext.lower()
            if ext in info['file_exts']:
                info['file_exts'][ext] += 1
            else:
                info['file_exts'][ext] = 1

    return info


# Files already deleted (or simulated) in this run: {(server, *paths): status}
handled_files = {}


def is_listed(server, show_key, media_id):
    """Whether Plex still has this copy. None when it does not answer."""
    try:
        return any(media.id == media_id for media in server.plex.fetchItem(show_key).media)
    except NotFound:
        return False  # the whole title is gone
    except Exception:
        log.exception("Could not check whether %s still has media %r", show_key, media_id, extra=log_tz)
        return None


def delete_and_confirm(server, show_key, media_id):
    """
    Delete one copy and wait until Plex no longer lists it.
    Only that counts, not the answer to the request. Returns None, or what is wrong.
    """
    delete_url = urljoin(server.url, '%s/media/%d' % (show_key, media_id))
    log.debug("Sending DELETE request to %r" % delete_url, extra=log_tz)
    error = None
    refused = False
    try:
        response = requests.delete(delete_url, headers={'X-Plex-Token': server.token}, timeout=60)
        if response.status_code != 200:
            error, refused = "Plex answered HTTP %d" % response.status_code, True
    except requests.RequestException:
        log.exception("DELETE request failed", extra=log_tz)
        error = "Plex did not answer"  # it may still be working on it
    for _ in range(1 if refused else 10):
        time.sleep(2)
        listed = is_listed(server, show_key, media_id)
        if listed is False:
            return None
    return error or ("Plex still lists it" if listed else "Plex did not confirm it")


def delete_item(server, show_key, media_id, file_size, file_path, full_path):
    """
    Remove a media item by ID and confirm that it is gone.
    Honors DRY_RUN config for previewing deletions.
    Updates global counters for reporting.
    Returns 'would_delete', 'deleted' or 'delete_failed'.
    """

    # Use local helper to convert bytes into a human-readable string
    file_size_str = bytes_to_string(file_size)

    # Define success log message formatting
    def log_deletion_result(prefix, emoji):
        print(f"{emoji} {on_server(server.name)}{prefix} {file_path!r}, Size: {file_size_str}")
        log.info(f"{emoji} {on_server(server.name)}{prefix} file: {file_path!r}, Size: {file_size_str}", extra=log_tz)

    # Track Deletions for Summary
    def track_deletion(file_size):
        global total_deleted_files, total_deleted_size
        total_deleted_files += 1
        total_deleted_size += file_size

    # A multi-episode file is listed under each of its episodes, but there is only one to delete
    file_key = (server.name, *full_path)
    if cfg['RUNTIME']['FIND_DUPLICATE_FILEPATHS_ONLY']:
        file_key += (show_key, media_id)  # here every entry shares one path
    earlier = handled_files.get(file_key)
    if earlier and (earlier != 'deleted' or is_listed(server, show_key, media_id) is False):
        print(f"\t\t{on_server(server.name)}Already handled in this run: {file_path!r}")
        return earlier

    if cfg['RUNTIME']['DRY_RUN']:
        # Simulate deletion without sending API request
        track_deletion(file_size)
        log_deletion_result("Would've deleted media item (DRY RUN):", "\t\tDRY RUN -- ✨")
        status = 'would_delete'
    else:
        # Perform actual deletion
        error = delete_and_confirm(server, show_key, media_id)
        if error:
            log_deletion_result("Deletion failed (%s)" % error, "⚠️")
        else:
            if not earlier:  # otherwise only the entry of another episode was left
                track_deletion(file_size)
            log_deletion_result("Successfully deleted", "✨")
        status = 'delete_failed' if error else 'deleted'

    handled_files[file_key] = status
    return status


############################################################
# MISC METHODS
# Utility functions for logging decisions, filtering skipped items,
# and converting numerical values (milliseconds, bytes, kbps)
# into human-readable formats.
############################################################

decision_filename = os.path.join(os.path.dirname(os.path.realpath(sys.argv[0])), 'decisions%s.log' % server_suffix)

def safe_getattr(obj, attr, default=None, label=None):
    """
    Safely get an attribute from an object with fallback.
    Logs a debug message if the attribute is missing.

    Args:
        obj: The object to fetch from
        attr (str): Attribute name
        default: Value to return if not found
        label (str): Optional log label (e.g. "Media item has no bitrate")

    Returns:
        The attribute value or the default
    """
    try:
        value = getattr(obj, attr)
        return default if value is None else value
    except AttributeError:
        if label:
            log.debug(label, extra=log_tz)
        else:
            log.debug("Missing attribute: %s", attr, extra=log_tz)
        return default


def write_decision(title=None, keeping=None, removed=None):
    """
    Log the decision-making process of what to keep vs remove.
    Appends information to a log file for post-review.
    """
    lines = []
    if title:
        lines.append('\nTitle    : %s%s\n' % (title, ' (DRY RUN)' if cfg['RUNTIME']['DRY_RUN'] else ''))
    if keeping:
        lines.append('\tKeeping (%d): %r\n' % (keeping.get('score', 0), keeping))
    if removed:
        lines.append('\t%s (%d): %r\n' % ('Would remove' if cfg['RUNTIME']['DRY_RUN'] else 'Removing', removed.get('score', 0), removed))

    with open(decision_filename, 'a') as fp:
        fp.writelines(lines)
    return


def is_skip_list(files):
    """
    Determine whether any file path in the given list
    matches any item in the skip list defined in config.
    """
    return any(skip_item in str(files_item) for files_item, skip_item in itertools.product(files, cfg['SKIP_LIST']))


def should_skip_deletion(media_id, part_info, context, check_file_size=True):
    """
    Checks if a media item should be skipped from deletion based on:
    - File size exists (even if Plex reports as unavailable)
    - File path matches an item in SKIP_LIST
    
    Logs the reason for skipping based on the provided context.

    Args:
        media_id (str): The media item ID for logging
        part_info (dict): The parsed metadata for the part
        context (str): A label for which section this check is from (e.g. 'UNAVAILABLE', 'EXTRA_TS')
        check_file_size (bool): If True, skip if file_size > 0

    Returns:
        bool: True if the item should be skipped
    """
    # Check if size suggests it's still valid
    if check_file_size and part_info['file_size'] > 0:
        log.info(f"[{context}] Skipping removal due to non-zero file size (%r): %r - %r",
                 part_info['file_size'], media_id, part_info['file_short'], extra=log_tz)
        print(f"\t[{context}] Skipping removal due to file size > 0: %r - %r" %
              (media_id, part_info['file_short']))
        return True

    # Check if file path is in skip list
    if is_skip_list(part_info['file']):
        log.info(f"[{context}] Skipping removal per SKIP_LIST: %r - %r",
                 media_id, part_info['file_short'], extra=log_tz)
        print(f"\t[{context}] Skipping removal per SKIP_LIST: %r - %r" %
              (media_id, part_info['file_short']))
        return True

    return False


def millis_to_string(millis):
    """
    Convert milliseconds to HH:MM:SS format for human-readable display.
    Reference: https://stackoverflow.com/a/35990338
    """
    try:
        seconds = (millis / 1000) % 60
        seconds = int(seconds)
        minutes = (millis / (1000 * 60)) % 60
        minutes = int(minutes)
        hours = (millis / (1000 * 60 * 60)) % 24
        return "%02d:%02d:%02d" % (hours, minutes, seconds)
    except Exception:
        log.exception(f"Exception occurred converting {millis} millis to readable string: ")
    return "%d milliseconds" % millis


def bytes_to_string(size_bytes):
    """
    Convert a number of bytes into a human-readable string
    (e.g. 1.4 GB, 512 MB).
    Reference: https://stackoverflow.com/a/6547474
    """
    try:
        if size_bytes == 1:
            return "1 byte"
        suffixes_table = [('bytes', 0), ('KB', 0), ('MB', 1), ('GB', 2), ('TB', 2), ('PB', 2)]

        num = float(size_bytes)
        for suffix, precision in suffixes_table:
            if num < 1024.0:
                break
            num /= 1024.0
        if precision == 0:
            formatted_size = "%d" % num
        else:
            formatted_size = str(round(num, ndigits=precision))
        return f"{formatted_size} {suffix}"
    except Exception:
        log.exception(f"Exception occurred converting {size_bytes} bytes to readable string: ")

    return "%d bytes" % size_bytes


def kbps_to_string(size_kbps):
    """
    Convert kilobits per second to Kbps or Mbps as appropriate.
    """
    try:
        if size_kbps < 1024:
            return "%d Kbps" % size_kbps
        else:
            return "{:.2f} Mbps".format(size_kbps / 1024.)
    except Exception:
        log.exception(f"Exception occurred converting {size_kbps} Kbps to readable string: ")
    return "%d Bbps" % size_kbps


def build_tabulated(parts, items, arr_override_id=None):
    """
    Build a tabular representation of duplicates for user-friendly CLI display.
    Headers and layout adapt based on config flags.

    Args:
        parts (dict): Dictionary containing metadata about each part (media version).
        items (dict): Mapping of numeric choices to media part IDs.

    Returns:
        headers (list): Column headers.
        part_data (list of lists): Tabulated row data.
    """
    
    headers = ['choice', 'score', 'id', 'file', 'size', 'duration', 'bitrate', 'resolution', 'codecs']
    if cfg['RUNTIME']['FIND_DUPLICATE_FILEPATHS_ONLY']:
        headers.remove('score')
    if len(servers) > 1:
        headers.append('servers')

    part_data = []

    for choice, item_id in items.items():
        # add to part_data
        tmp = []
        for k in headers:
            if 'choice' in k:
                tmp.append(choice)
            elif 'score' in k:
                tmp.append(str(format(parts[item_id][k], ',d')))
            elif 'id' in k:
                id_val = str(parts[item_id][k])
                if item_id == arr_override_id and (
                    (cfg['SCORING']['RADARR']['enabled'] and parts[item_id]['media_type'] == 'movie') or
                    (cfg['SCORING']['SONARR']['enabled'] and parts[item_id]['media_type'] == 'episode')
                ):
                    id_val += " ⭐"
                tmp.append(id_val)
            elif 'servers' in k:
                tmp.append(", ".join(parts[item_id]['on']))
            elif 'file' in k:
                tmp.append(parts[item_id]['file_short'])
            elif 'size' in k:
                tmp.append(bytes_to_string(parts[item_id]['file_size']))
            elif 'duration' in k:
                tmp.append(millis_to_string(parts[item_id]['video_duration']))
            elif 'bitrate' in k:
                tmp.append(kbps_to_string(parts[item_id]['video_bitrate']))
            elif 'resolution' in k:
                tmp.append("%s (%d x %d)" % (parts[item_id]['video_resolution'], parts[item_id]['video_width'], parts[item_id]['video_height']))
            elif 'codecs' in k:
                tmp.append("%s, %s x %d" % (parts[item_id]['video_codec'], parts[item_id]['audio_codec'], parts[item_id]['audio_channels']))
        part_data.append(tmp)

    return headers, part_data

def build_arr_clients():
    """Create a client per media type for each enabled Sonarr/Radarr, if this run needs them."""
    clients = {}
    if cfg['RUNTIME']['SKIP_OTHER_DUPES'] or cfg['RUNTIME']['FIND_DUPLICATE_FILEPATHS_ONLY']:
        return clients
    for media_type, kind in (('movie', 'radarr'), ('episode', 'sonarr')):
        settings = cfg['SCORING'][kind.upper()]
        if settings['enabled']:
            clients[media_type] = ArrClient(kind, settings['url'], settings['api_key'],
                                             cfg['SCORING']['CONFLICTS'])
    return clients


def decide(parts, clients):
    """Pick the copy to keep: {'keep': id or None, 'reason': str, 'recommended': id or None}."""
    if cfg['RUNTIME']['FIND_DUPLICATE_FILEPATHS_ONLY']:
        return keep(min(parts), "lowest Plex ID for the same file path")
    media_type = next(iter(parts.values()))['media_type']
    if media_type in clients:
        return decide_with_arr(parts, clients[media_type], cfg['SCORING']['CONFLICTS'])
    return decide_by_score(parts, cfg['SCORING']['CONFLICTS'])


def remove_part(server, media_id, part_info):
    """Delete (or simulate deleting) one copy on one server and log the decision. Returns the action taken."""
    action = delete_item(server, part_info['show_key'], media_id, part_info['file_size'],
                         part_info['file_short'], part_info['file'])
    if action != 'delete_failed':
        write_decision(removed=part_info)
    return action


def remove_copy(title, copy_id):
    """
    Remove one copy from every server that has it. One server failing does not stop the others.
    Returns (action, servers it failed on).
    """
    info = title.parts[copy_id]
    print("❌ Removing %s 🆔%d" % (info['file_short'], copy_id))
    done = {name: remove_part(servers[name], media_id, title.listings[name].parts[media_id])
            for name, media_id in info['on'].items()}
    failed = [name for name, action in done.items() if action == 'delete_failed']
    return 'delete_failed' if failed else next(iter(done.values())), failed


def failure_note(failed):
    """What to add to the reason when mirrored servers did not all delete a file."""
    names = sorted({name for found in failed for name in found if name})
    return "; not deleted on %s" % ", ".join(names) if names and len(servers) > 1 else ""


def is_skipped(title, copy_id):
    """Whether SKIP_LIST matches the path of this copy on any server."""
    return any(is_skip_list(title.listings[name].parts[media_id]['file'])
               for name, media_id in title.parts[copy_id]['on'].items())


def output_path(value, extension):
    """
    Turn a --csv/--json value into a path. The bare option uses reports/<time>.<extension>.
    The server name is added when there are several, so they do not overwrite each other.
    """
    if value:
        base, ext = os.path.splitext(value)
        return base + server_suffix + ext if args.child else value
    if value is None:
        return None
    folder = os.path.join(os.path.dirname(os.path.realpath(sys.argv[0])), 'reports')
    return os.path.join(folder, datetime.now(tz).strftime('%Y%m%d-%H%M%S') + server_suffix + '.' + extension)


def choose_copy(title, parts, clients):
    """Ask which copy to keep. Returns its media id, or None to keep them all."""
    print("\nWhich media item do you wish to keep for %r ?\n" % title)
    by_path = cfg['RUNTIME']['FIND_DUPLICATE_FILEPATHS_ONLY']
    ranked = sorted(parts, key=(lambda i: i) if by_path else (lambda i: -parts[i]['score']))
    decision = decide(parts, clients)
    arr_ids = [i for i in ranked if parts[i].get('arr_tracked')]
    arr_id = arr_ids[0] if len(arr_ids) == 1 else None

    choices = dict(enumerate(ranked, start=1))
    headers, data = build_tabulated(parts, choices, arr_id)
    print(tabulate(data, headers=headers))
    print("\n%s: %s" % ("Suggestion" if decision['keep'] else "Needs review", decision['reason']))

    prompt_msg = "\nChoose item to keep (0 or s = skip | 1 or b = best"
    if arr_id:
        prompt_msg += " | r = *arr preferred"
    answer = input(prompt_msg + "): ").lower().strip()
    if answer in ('0', 's'):
        return None
    if answer == 'b':
        return ranked[0]
    if answer == 'r' and arr_id:
        return arr_id
    if answer.isdecimal() and int(answer) in choices:
        return choices[int(answer)]
    print("Unexpected response, nothing will be removed")
    return None


def check_copies(listing, kept, removed):
    """
    Ask Plex to look at the files of a title again. Returns what is wrong, or None.
    A file to remove may be missing already: then its entry in Plex still has to go.
    """
    item, parts, name = listing.item, listing.parts, listing.server.name
    try:
        item.reload(timeout=90)
    except Exception:
        log.exception("Could not check %r again", item.title, extra=log_tz)
        return "Plex could not check the files"
    now = {media.id: media for media in item.media}
    for media_id in list(kept) + list(removed):
        media = now.get(media_id)
        if not media and media_id not in kept and handled_files.get((name, *parts[media_id]['file'])) == 'deleted':
            continue  # this run deleted it under another episode
        if not media or [p.file for p in media.parts] != parts[media_id]['file'] \
                or sum(p.size or 0 for p in media.parts) != parts[media_id]['file_size']:
            return "the copies changed during this run"
        missing = all(getattr(p, 'exists', None) is False for p in media.parts)
        if missing and media_id not in kept:
            print("ℹ️ %sAlready gone from disk, still listed in Plex: %s" % (on_server(name), parts[media_id]['file_short']))
        elif any(getattr(p, 'exists', None) is False or getattr(p, 'accessible', None) is False for p in media.parts):
            return "a file is missing or cannot be read"
    return None


def check_servers(title, kept, removed):
    """Check a title on every server that would lose a copy. Returns what is wrong, or None."""
    for name in title.unprotected(kept, removed):
        return "%sno copy that would be kept" % on_server(name)
    for name, listing in title.listings.items():
        there = {i: info['on'][name] for i, info in title.parts.items() if name in info['on']}
        if any(i in there for i in removed):
            problem = check_copies(listing, [there[i] for i in kept if i in there], [there[i] for i in removed if i in there])
            if problem:
                return on_server(name) + problem
    return None


def hand_over_tracking(parts, check, clients, rescans):
    """
    Mark the copy Sonarr/Radarr tracks. If it is about to be deleted, import the kept copy first
    (IMPORT_KEPT_FILE) or return a warning. Raises ArrError if the title should be left alone.
    """
    client = clients.get(next(iter(parts.values()))['media_type'])
    if not client:
        return None
    owner, tracked = client.lookup(next(iter(parts.values())))
    mark_tracked(parts, tracked)
    if not check['delete'] or (tracked and not any(parts[i]['arr_tracked'] for i in check['delete'])):
        return None
    if not tracked and not (cfg['SCORING']['CONFLICTS']['IMPORT_KEPT_FILE'] and len(check['keep']) == 1
                            and client.knows(next(iter(parts.values())), owner)):
        return None  # no file to replace, and nothing that can be imported
    if not cfg['SCORING']['CONFLICTS']['IMPORT_KEPT_FILE']:
        return "%s tracks this file and may download the title again" % client.kind
    if len(check['keep']) != 1:
        raise ArrError("more than one copy is marked keep, so it is not clear which one %s should track" % client.kind)
    kept = parts[check['keep'][0]]
    if cfg['RUNTIME']['DRY_RUN']:
        # The preview of an edited report is the last look before deleting, so there every file is checked in full
        (client.import_candidate if args.apply else client.expect_import)(kept, owner, tracked)
        return "would import the kept file into %s first" % client.kind
    client.import_file(kept, owner, tracked)
    rescans.add((client, owner['id']))
    for info in parts.values():
        info['arr_tracked'] = info is kept
    return "imported the kept file into %s" % client.kind


def rescan_titles(rescans):
    """Let Sonarr/Radarr look again at the titles whose tracked file was replaced: {(client, series or movie id)}."""
    for client, title_id in rescans:
        try:
            client.rescan(title_id)
        except ArrError as e:
            print("⚠️ Rescan it in %s yourself: %s" % (client.kind, e))


def apply_plan(plan, titles, clients, report, rescans):
    """Delete what an edited report says. A title with any problem is left alone completely."""
    by_key = {title.key: title for title in titles}
    checks = {key: plan.title(title.parts) for key, title in by_key.items()}
    listed = {name: {t.key: t.on(name) for t in titles if t.on(name)} for name in servers}
    verified = {}  # (Plex key, server) -> problem or None; each title is checked again once
    found = set()
    applied = refused = 0

    def verify(key, name):
        """Whether a title still has a kept copy on this server, with its files as they were scanned."""
        if (key, name) not in verified:
            check, on = checks[key], by_key[key].on(name)
            problem = check['problem'] or by_key[key].problem
            if not problem and not any(i in on for i in check['keep']):
                problem = "no copy is marked keep" if len(servers) == 1 else "the copy to keep is not on this server"
            if not problem:
                there = {i: by_key[key].parts[i]['on'][name] for i in on}
                problem = check_copies(by_key[key].listings[name], [there[i] for i in check['keep'] if i in on],
                                       [there[i] for i in check['delete'] if i in on])
            verified[key, name] = problem and on_server(name) + problem
        return verified[key, name]

    def problem_with(key):
        title, check = by_key[key], checks[key]
        if title.problem or check['problem']:
            return title.problem or check['problem']
        if any(is_skipped(title, i) for i in check['delete']):
            return "in SKIP_LIST"
        for name in title.listings:
            on = title.on(name)
            delete = [i for i in check['delete'] if i in on]
            if not delete:
                continue
            related = related_titles(key, listed[name], delete, [i for i in check['keep'] if i in on])
            if related is None:
                return on_server(name) + "a file to delete also holds an episode that has no other copy"
            if verify(key, name):
                return verify(key, name)
            for other in related:
                if verify(other, name):
                    return "a file to delete also holds %s: %s" % (by_key[other].name, verify(other, name))
        return None

    for key, title in by_key.items():
        check, parts = checks[key], title.parts
        if not check['delete']:
            continue
        found.update(copy_key(report_path(parts[i])) for i in check['delete'])
        print("\n%s" % title.name)
        problem = problem_with(key)
        note = None
        if not problem:
            try:
                note = hand_over_tracking(parts, check, clients, rescans)
            except ArrError as e:
                problem = str(e)
        if problem:
            refused += 1
            print("🔎 Not applied: %s" % problem)
            log.info("Not applied: %r - %s", title.name, problem, extra=log_tz)
            report.add(title.section, title.name, parts, 'not_applied', problem, {i: 'skipped' for i in parts})
            continue
        applied += 1
        reason = "from the edited report"
        if note:
            print("ℹ️ %s" % note)
            reason += "; " + note
        actions, failed = {}, []
        write_decision(title=title.name)
        for media_id in check['keep']:
            print("✅ Keeping %s 🆔%d" % (parts[media_id]['file_short'], media_id))
            write_decision(keeping=parts[media_id])
            actions[media_id] = 'keep'
        try:
            for media_id in check['delete']:
                actions[media_id], failures = remove_copy(title, media_id)
                failed.append(failures)
        finally:
            report.add(title.section, title.name, parts, 'resolved', reason + failure_note(failed),
                       {i: actions.get(i, 'skipped') for i in parts})

    gone = {copy: title for copy, title in plan.deletions().items() if copy not in found}
    for copy, title in gone.items():
        print("🔎 Not applied, no longer a duplicate in Plex: %s - %s" % (title, copy))
    print("\nFrom the edited report: %d titles applied, %d not applied, %d files no longer listed as duplicates."
          % (applied, refused, len(gone)))


############################################################
# SCANNING
# Reads the duplicates from each server. Mirrored servers are read side by side
# and brought together into one list of titles.
############################################################


def title_of(item):
    """A readable title for logs and reports."""
    if item.type == 'episode':
        # Handle occasional "None" index value
        if item.index is None:
            return "%s - %s - %s" % (item.grandparentTitle, item.seasonEpisode, item.title)
        return "%s - %02dx%02d - %s" % (item.grandparentTitle, int(item.parentIndex), int(item.index), item.title)
    return item.title if item.type == 'movie' else 'Unknown'


def read_item(server, section, item):
    """Collect the copies of one Plex item, without optimized versions."""
    title = title_of(item)
    log.info("%sProcessing: %r", on_server(server.name), title, extra=log_tz)

    # If configured, revalidate media file existence and log the latest status for debugging
    if cfg['RUNTIME']['FIND_UNAVAILABLE']:
        if all(part.exists for media in item.media for part in media.parts):
            # If all files are already marked as available, log it and move on
            log.debug("All media is available for %s", item.title, extra=log_tz)
        else:
            # If any files are marked unavailable, tell Plex to recheck to verify
            log.debug("Reloading %s", item.title, extra=log_tz)
            item.reload(timeout=90)  # Force a Plex scan to confirm status
        for media in item.media:
            for part in media.parts:
                log.debug("%r,%r -- %s exists = %s; size = %s", media.id, part.id, part.file, part.exists, part.size, extra=log_tz)

    # Loop through returned parts for media item (copy 1, copy 2...)
    item_metadata = get_item_metadata(server, item)
    parts = {}
    for part in item.media:
        # Extract metadata and file info from media part
        part_info = get_media_info(part, item_metadata)

        # Skip Plex-optimized versions
        if part.isOptimizedVersion:
            log.info("ID: %r (%r) -- Skipping optimized version", part.id, part_info['file_short'], extra=log_tz)
            print("ID: %r (%r) -- Skipping optimized version" % (part.id, part_info['file_short']))
            continue
        elif cfg['RUNTIME']['SKIP_PLEX_VERSIONS_FOLDER'] and any("\\Plex Versions\\" in file_path for file_path in part_info['file']):
            # Skip is "isOptimizedVersion" is not set but file is in a "\\Plex Versions\\" folder
            log.info("ID: %r (%r) -- Skipping Plex Versions; isOptimizedVersion = %r", part.id, part_info['file_short'], part.isOptimizedVersion, extra=log_tz)
            print("ID: %r (%r) -- Skipping Plex Versions; isOptimizedVersion = %r" % (part.id, part_info['file_short'], part.isOptimizedVersion))
            continue

        # Log all other instances in case troubleshooting is needed
        log.debug("ID: %r (%r) -- Including; isOptimizedVersion = %r", part.id, part_info['file_short'], part.isOptimizedVersion, extra=log_tz)

        # Score media if not just matching file paths
        if not cfg['RUNTIME']['FIND_DUPLICATE_FILEPATHS_ONLY']:
            part_info['score'] = get_score(part_info)

        # Store the Plex key needed for deletion
        part_info['show_key'] = item.key

        # Log summary of metadata and score for this media file
        log.info("ID: %r - Score: %s - Meta:\n%r", part.id, part_info.get('score', 'N/A'), part_info, extra=log_tz)

        # Add the part to our collection of candidates to evaluate
        parts[part.id] = part_info
    return Listing(server, item, section, title, parts)


def scan(server):
    """All titles with more than one copy on one server."""
    found = {}  # by Plex key
    for section in server.libraries:
        dupes = get_dupes(server.plex, section)
        print("%sFound %d dupes for section %r" % (on_server(server.name), len(dupes), section))
        for item in dupes:
            listing = read_item(server, section, item)
            if len(listing.parts) > 1:
                found[item.key] = listing
            else:
                # If only one file remains, skip it
                log.info("No duplicates after ignoring optimized versions for : %r", item.title, extra=log_tz)
                print("No duplicates after ignoring optimized versions for : %r" % item.title)
    return list(found.values())


def index_files(server, page=1000):
    """
    Where every file of one server is: {path inside the library: [(section, Plex key)]}.
    Reads the plain answer from Plex: building an object for each title takes minutes in a large library.
    """
    print("%sListing all files, to find copies that are no duplicates there..." % on_server(server.name))
    index = {}
    for name in server.libraries:
        section, start, total = server.plex.library.section(name), 0, 1
        query = "/library/sections/%s/all?type=%d" % (section.key, 4 if section.type == 'show' else 1)
        while start < total:
            answer = server.plex.query(query, timeout=120, headers={
                'X-Plex-Container-Start': str(start), 'X-Plex-Container-Size': str(page)})
            total = int(answer.get('totalSize') or answer.get('size') or 0)
            start += page
            for item in answer:
                for media in item.iter('Media'):
                    label = tuple(inside_library(p.get('file') or '', server.roots) for p in media.iter('Part'))
                    index.setdefault(label, []).append((name, item.get('key')))
    return index


def scan_servers():
    """Every title to decide on. Mirrored servers must all answer, or the run stops."""
    if len(servers) == 1:
        return [single(listing) for listing in scan(*servers.values())]
    with ThreadPoolExecutor(len(servers)) as pool:
        for server in servers.values():
            server.roots = [path for section in server.libraries for path in server.plex.library.section(section).locations]
        scans = dict(zip(servers, pool.map(scan, servers.values())))
        indexes = {}

        def find(name, label):
            """Listings with this file on a server, also when it is no duplicate there."""
            if name not in indexes:
                indexes[name] = index_files(servers[name])
            found = {key: read_item(servers[name], section, servers[name].plex.fetchItem(key))
                     for section, key in indexes[name].get(label, [])}
            return [x for x in found.values() if any(
                tuple(inside_library(f, servers[name].roots) for f in info['file']) == label for info in x.parts.values())]

        titles = combine(scans, find)
    counts = [sum(name in info['on'] for t in titles for info in t.parts.values()) for name in servers]
    shared = sum(len(info['on']) == len(servers) for t in titles for info in t.parts.values())
    print("Together: %d titles. Copies on %s; on all of them: %d" % (
        len(titles), ", ".join("%s: %d" % pair for pair in zip(servers, counts)), shared))
    if titles and not shared:
        print("⚠️ No file is on all servers. Check that their libraries are the same below the library folders.")
    return titles


############################################################
# MAIN
# Entry point for the script. Handles library section iteration, scoring, deletion logic,
# and outputs summary results.
############################################################


if __name__ == "__main__":
    print("DRY RUN: nothing will be deleted" if cfg['RUNTIME']['DRY_RUN'] else "LIVE RUN: files will be deleted")

    # Stop before doing anything if Sonarr/Radarr is enabled but not answering
    arr_clients = build_arr_clients()
    try:
        for client in arr_clients.values():
            client.check()
    except ArrError as e:
        print("Stopping: %s. Check its url and api_key in config.json." % e)
        sys.exit(2)

    report = Report(cfg['RUNTIME']['DRY_RUN'], next(iter(servers.values())).libraries,
                    output_path(args.csv, 'csv'), output_path(args.json, 'json'), run_name, list(servers))
    if args.apply and any(p and os.path.realpath(p) == os.path.realpath(args.apply) for p in report.paths.values()):
        sys.exit("Stopping: the new report would overwrite %s" % args.apply)

    # Process Sections/Libraries
    print("Finding dupes...")
    titles = scan_servers()

    # Define global variables for deletion stats
    total_deleted_files = 0
    total_deleted_size = 0

    ############################################################
    # PROCESS_DUPLICATES
    # For each title:
    # - Handle missing files (FIND_UNAVAILABLE)
    # - Handle .ts files if unnecessary (FIND_EXTRA_TS)
    # - Score and select the best version to keep
    # - Offer interactive or automatic deletion
    ############################################################

    completed = False
    rescans = set()
    try:
        if args.apply:
            apply_plan(Plan(plan_rows, run_name, args.only_edited), titles, arr_clients, report, rescans)
        for title in [] if args.apply else titles:
            section, item = title.section, title.name
            for name, listing in title.listings.items():
                # Copies removed by the two cleanup steps must not be considered again below
                removed = {}

                # Remove all unavailable media that are not in SKIP_LIST
                if cfg['RUNTIME']['FIND_UNAVAILABLE']:
                    for media_id, part_info in listing.parts.items():
                        if part_info['file_exists'] or should_skip_deletion(media_id, part_info, context="UNAVAILABLE"):
                            continue
                        if not removed:
                            write_decision(title=item)
                        print("Removing unavailable media : %r - %r" % (media_id, part_info['file_short']))
                        removed[media_id] = remove_part(listing.server, media_id, part_info)

                # Remove .ts files, but only if a copy of another type remains
                if cfg['RUNTIME']['FIND_EXTRA_TS']:
                    left = {i: p for i, p in listing.parts.items() if i not in removed}
                    extra_ts = {i: p for i, p in left.items() if set(p['file_exts']) == {'.ts'}}
                    if any(p['file_exists'] and '.ts' not in p['file_exts'] for p in left.values()):
                        for media_id, part_info in extra_ts.items():
                            if should_skip_deletion(media_id, part_info, context="EXTRA_TS", check_file_size=False):
                                continue
                            if not removed:
                                write_decision(title=item)
                            print("Removing extra TS media : %r - %r" % (media_id, part_info['file_short']))
                            removed[media_id] = remove_part(listing.server, media_id, part_info)

                if removed:
                    cleaned = {i: dict(listing.parts[i], on={name: i}) for i in removed}
                    report.add(section, item, cleaned, 'cleanup', "unavailable or extra .ts file", removed)
                    title.drop(name, removed)
            parts = title.parts

            if cfg['RUNTIME']['SKIP_OTHER_DUPES'] or len(parts) < 2:
                continue

            ############################################################
            # DUPLICATE RESOLUTION
            # Decide which duplicate to keep and remove others
            # Based on config: interactive prompt or auto-delete
            ############################################################

            if cfg['RUNTIME']['AUTO_DELETE']:
                print("\nDetermining best media item to keep for %r ..." % item)
                decision = decide(parts, arr_clients)
                issue = title.problem or title.doubt
                if issue:
                    decision = review(issue, decision['keep'] or decision['recommended'])
                if not decision['keep']:
                    print("🔎 Needs review, nothing removed: %s" % decision['reason'])
                    log.info("Needs review: %r - %s", item, decision['reason'], extra=log_tz)
                    report.add(section, item, parts, 'review', decision['reason'], {}, decision['recommended'])
                    continue
            else:
                if title.problem:
                    print("🔎 %r needs review, nothing removed: %s" % (item, title.problem))
                    report.add(section, item, parts, 'review', title.problem, {})
                    continue
                if title.doubt:
                    print("\n⚠️ Check this one: %s" % title.doubt)
                chosen = choose_copy(item, parts, arr_clients)
                if not chosen:
                    print("Skipping deletion(s) for %r" % item)
                    report.add(section, item, parts, 'skipped', "skipped by user", {})
                    continue
                decision = keep(chosen, "chosen by user")

            keep_id = decision['keep']
            unwanted = [i for i in parts if i != keep_id and not (cfg['RUNTIME']['AUTO_DELETE'] and is_skipped(title, i))]
            # Never remove anything from a server unless the copy to keep is really there
            problem = None
            for name in title.unprotected([keep_id], unwanted):
                problem = "the copy to keep is not on %s" % name
            if not problem and not cfg['RUNTIME']['DRY_RUN']:
                problem = check_servers(title, [keep_id], unwanted)
            reason = decision['reason']
            if not problem and cfg['SCORING']['CONFLICTS']['IMPORT_KEPT_FILE']:
                try:
                    note = hand_over_tracking(parts, {'keep': [keep_id], 'delete': unwanted}, arr_clients, rescans)
                    reason += "; " + note if note else ""
                except ArrError as e:
                    problem = "%s, but the copy to keep cannot be imported: %s" % (reason, e)
            if problem:
                print("🔎 Needs review, nothing removed: %s" % problem)
                log.info("Needs review: %r - %s", item, problem, extra=log_tz)
                report.add(section, item, parts, 'review', problem, {}, keep_id)
                continue
            print("✅ Keeping %s 🆔%d (%s)" % (parts[keep_id]['file_short'], keep_id, reason))
            write_decision(title=item, keeping=parts[keep_id])
            actions, failed = {keep_id: 'keep'}, []
            try:
                for media_id, part_info in parts.items():
                    if media_id == keep_id:
                        continue
                    if media_id not in unwanted:
                        print("☑️ Not removing, in SKIP_LIST: %s 🆔%d" % (part_info['file_short'], media_id))
                        actions[media_id] = 'skipped'
                        continue
                    actions[media_id], failures = remove_copy(title, media_id)
                    failed.append(failures)
            finally:
                # Copies not reached because of an interrupt are reported as skipped
                actions = {i: actions.get(i, 'skipped') for i in parts}
                report.add(section, item, parts, 'resolved', reason + failure_note(failed), actions, keep_id)
        completed = True
    except KeyboardInterrupt:
        print("\n⛔️ Process interrupted by user.")
    except EOFError:
        print("\n⛔️ No input available. Use --auto to run without prompts.")
    finally:
        rescan_titles(rescans)
        # Print/log final stats
        would = "Would delete" if cfg['RUNTIME']['DRY_RUN'] else "Deleted"
        summary = "%s: %d files, %.2f GB. Needs review: %d titles." % (
            would, total_deleted_files, total_deleted_size / (1024 ** 3),
            sum(t['outcome'] == 'review' for t in report.titles))
        if len(servers) > 1:
            summary += " Counted on each of the %d servers." % len(servers)
        print("\n" + summary)
        log.info(summary, extra=log_tz)
        for path in report.write(completed):
            print("Report: %s" % path)
    sys.exit(0 if completed else 1)
