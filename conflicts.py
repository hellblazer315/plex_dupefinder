"""
Decide which copy to keep. Anything that is not clear-cut goes to review.
'rules' is the CONFLICTS section of config.json.
"""
import os
import re

from arr import ArrError

CODECS = {"x264": "h264", "avc": "h264", "x265": "hevc", "h265": "hevc"}
EPISODES = re.compile(r"s(\d{1,3})((?:[ ._-]*e\d{1,4})+(?:-\d{1,4}(?!\d|p))?)", re.I)
TITLE_ID = re.compile(r"[\[{(](tmdb|tvdb|imdb)(?:id)?[-=](tt\d+|\d+)[\]})]", re.I)
YEAR = re.compile(r"[(\[]((?:19|20)\d\d)[)\]]")
SEASON_FOLDER = re.compile(r"(season|series|specials|s\d)", re.I)


def review(reason, recommended=None):
    return {"keep": None, "reason": reason, "recommended": recommended}


def keep(media_id, reason):
    return {"keep": media_id, "reason": reason, "recommended": media_id}


def resolution_tier(part):
    width, height = part["video_width"], part["video_height"]
    for tier, min_width, min_height in ((2160, 3000, 1600), (1080, 1700, 900), (720, 1100, 650)):
        if width >= min_width or height >= min_height:
            return tier
    return 480 if width or height else None


def source_rank(quality, ranks):
    quality = (quality or "").lower().replace("-", "")
    return max((rank for name, rank in ranks.items() if name in quality), default=None)


def episode_span(path):
    """Episodes named in a file, e.g. S01E01-E03 -> (1, 1, 3)."""
    match = EPISODES.search(os.path.basename(path))
    if not match:
        return None
    numbers = [int(n) for n in re.findall(r"\d+", match[2])]
    return int(match[1]), min(numbers), max(numbers)


def title_labels(path):
    """
    IDs and year in the folder names, e.g. {"tmdb": "3597", "year": "1997"}.
    The folder closest to the file wins; the file name only fills in what no folder has.
    """
    *folders, name = re.split(r"[\\/]", path)
    labels = {}
    for text in [f for f in reversed(folders) if not SEASON_FOLDER.match(f)] + [name]:
        for kind, value in TITLE_ID.findall(text):
            labels.setdefault(kind.lower(), value.lower())
        year = YEAR.search(text)
        if year:
            labels.setdefault("year", year[1])
    return labels


def different_titles(infos):
    """How the folder names contradict each other, which suggests a wrong match in Plex, or None."""
    labels = [title_labels(i["file"][0]) for i in infos]
    same_id = False
    for kind in ("tmdb", "tvdb", "imdb", "year"):
        values = {found[kind] for found in labels if kind in found}
        if len(values) > 1 and not (kind == "year" and same_id):
            return "folder names point to different titles (%s %s)" % (kind, " vs ".join(sorted(values)))
        same_id = same_id or all(kind in found for found in labels)
    return None


def safety_issue(parts, rules):
    """Reasons the copies may not be interchangeable, whatever their scores."""
    infos = list(parts.values())
    seen = set()
    for info in infos:
        for path in info["file"]:
            identity = (os.path.basename(path).lower(), info["file_size"])
            if identity in seen:
                return "same name and size: may be one file reached by two paths"
            seen.add(identity)
    mismatch = different_titles(infos)
    if mismatch:
        return mismatch
    if infos[0]["media_type"] == "episode":
        if len({episode_span(i["file"][0]) for i in infos}) > 1:
            return "files cover different episodes"
    durations = [i["video_duration"] for i in infos]
    if not all(durations):
        return "runtime unknown"
    if max(durations) - min(durations) > max(
            rules["RUNTIME_TOLERANCE_SECONDS"] * 1000, rules["RUNTIME_TOLERANCE_PERCENT"] / 100 * max(durations)):
        return "runtimes differ"
    return None


def quality_loss(kept, removed, rules):
    """Why removing a copy may lose quality although the other one won, or None."""
    ratio = rules["REVIEW_BITRATE_RATIO"]
    if ratio and kept["video_bitrate"] and removed["video_bitrate"] > ratio * kept["video_bitrate"]:
        return "would remove a copy with over %g times the bitrate" % ratio
    if rules["REVIEW_SURROUND_LOSS"] and removed["main_audio_channels"] >= 6 > kept["main_audio_channels"] > 0:
        return "would remove surround sound and keep stereo"
    return None


def keep_unless_loss(media_id, reason, parts, rules):
    for other, info in parts.items():
        loss = quality_loss(parts[media_id], info, rules) if other != media_id else None
        if loss:
            return review("%s (kept copy: %s)" % (loss, reason))
    return keep(media_id, reason)


def technical_signals(a, b, rules):
    """Differences in the video itself: {signal: 1 if a is better, -1 if b is}."""
    signals = {}

    def add(name, x, y):
        if x and y and x != y:
            signals[name] = 1 if x > y else -1

    add("source", *(source_rank(p["rating"]["quality"], rules["SOURCE_RANKS"]) for p in (a, b)))
    add("audio channels", a["main_audio_channels"], b["main_audio_channels"])
    codec_a, codec_b = (CODECS.get(p["video_codec"].lower(), p["video_codec"].lower()) for p in (a, b))
    low, high = sorted((a["video_bitrate"], b["video_bitrate"]))
    if codec_a == codec_b and low and high / low >= 1 + rules["BITRATE_MARGIN_PERCENT"] / 100:
        add("bitrate", a["video_bitrate"], b["video_bitrate"])
    return signals


def compare(tracked, other, rules):
    """Return (verdict, reason); verdict is 'tracked', 'other' or 'unclear'."""
    tier_t, tier_o = resolution_tier(tracked), resolution_tier(other)
    if not tier_t or not tier_o:
        return "unclear", "resolution unknown"
    rate_t, rate_o = tracked["rating"], other["rating"]
    score_t, score_o = rate_t["custom_format_score"], rate_o["custom_format_score"]
    groups_known = rate_t["group_known"] and rate_o["group_known"]

    if tier_t != tier_o:
        winner = "tracked" if tier_t > tier_o else "other"
        if groups_known and score_t != score_o and (score_t > score_o) != (tier_t > tier_o):
            return "unclear", "resolution and custom format score disagree"
        return winner, "higher resolution (%dp vs %dp)" % (max(tier_t, tier_o), min(tier_t, tier_o))

    if groups_known and score_t != score_o:
        return ("tracked" if score_t > score_o else "other",
                "higher custom format score (%d vs %d)" % (max(score_t, score_o), min(score_t, score_o)))

    # Scores tie, or a group is unknown. A penalty that is left still counts as evidence.
    signals = technical_signals(tracked, other, rules)
    if not groups_known and (score_t < 0) != (score_o < 0):
        signals["unwanted format"] = -1 if score_t < 0 else 1
    note = "" if groups_known else "; release group unknown"
    if not signals:
        return "tracked", "no meaningful difference, keeping the tracked file" + note
    names = ", ".join(sorted(signals))
    if len(set(signals.values())) > 1:
        return "unclear", "mixed evidence (%s)%s" % (names, note)
    return ("tracked" if 1 in signals.values() else "other"), "better %s%s" % (names, note)


def decide_with_arr(parts, client, rules):
    """
    Pick the copy to keep. Adds 'rating' and 'arr_tracked' to each part.
    A file Sonarr/Radarr tracks is never picked for removal: if another copy is
    better, that is a review item, because it has to be imported there first.
    """
    try:
        title, tracked_file = client.lookup(next(iter(parts.values())))
        if not tracked_file and rules["UNTRACKED_USES_SCORE"]:
            return decide_by_score(parts, rules)
        if not title:
            return review("title not found in %s" % client.kind)
        tracked_name = os.path.basename(tracked_file["relativePath"]) if tracked_file else None
        for info in parts.values():
            info["arr_tracked"] = bool(tracked_name) and any(
                os.path.basename(f) == tracked_name for f in info["file"])
            info["rating"] = client.rate(info["file"][0], title,
                                         tracked_file if info["arr_tracked"] else None)
    except ArrError as e:
        return review(str(e))

    issue = safety_issue(parts, rules)
    if issue:
        return review(issue)
    if not tracked_file:
        return review("%s has no file for this title" % client.kind)
    tracked = [media_id for media_id, info in parts.items() if info["arr_tracked"]]
    if len(tracked) != 1:
        return review("the file %s tracks is not among the copies" % client.kind if not tracked
                      else "more than one copy matches the file %s tracks" % client.kind)
    tracked_id = tracked[0]
    if tracked_file.get("size") != parts[tracked_id]["file_size"]:
        return review("Plex and %s report different sizes for the tracked file" % client.kind)
    if rules["ALWAYS_KEEP_TRACKED"]:
        return keep(tracked_id, "tracked by %s" % client.kind)

    verdicts = {i: compare(parts[tracked_id], info, rules) for i, info in parts.items() if i != tracked_id}
    better = [i for i, (verdict, _) in verdicts.items() if verdict == "other"]
    if better:
        return review("untracked file looks better: %s; import it into %s before removing the other"
                      % (verdicts[better[0]][1], client.kind), better[0] if len(better) == 1 else None)
    unclear = [reason for verdict, reason in verdicts.values() if verdict == "unclear"]
    if unclear:
        return review(unclear[0])
    reason = "; ".join(dict.fromkeys(reason for _, reason in verdicts.values()))
    return keep_unless_loss(tracked_id, reason, parts, rules)


def decide_by_score(parts, rules):
    """Plex Dupefinder's own scoring, for titles without Sonarr/Radarr."""
    issue = safety_issue(parts, rules)
    if issue:
        return review(issue)
    ranked = sorted(parts, key=lambda i: parts[i]["score"], reverse=True)
    if parts[ranked[0]]["score"] == parts[ranked[1]]["score"]:
        return review("scores are tied")
    return keep_unless_loss(ranked[0], "highest dupefinder score", parts, rules)
