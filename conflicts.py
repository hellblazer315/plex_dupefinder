"""
Decide which copy to keep. Anything that is not clear-cut goes to review.
'rules' is the CONFLICTS section of config.json.
"""
import os
import re

from arr import ArrError, episode_span

CODECS = {"x264": "h264", "avc": "h264", "x265": "hevc", "h265": "hevc"}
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
        return runtime_difference(durations)
    return None


def runtime_difference(durations):
    longest, shortest = max(durations), min(durations)
    return "runtimes differ by %.1f%% (%.1f vs %.1f min)" % (
        100 * (longest - shortest) / longest, longest / 60000, shortest / 60000)


def runtime_note(parts, rules):
    """Mention an accepted difference that is more than a matter of seconds."""
    durations = [i["video_duration"] for i in parts.values()]
    if max(durations) - min(durations) <= rules["RUNTIME_TOLERANCE_SECONDS"] * 1000:
        return ""
    return "; " + runtime_difference(durations)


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
            return review("%s (kept copy: %s)" % (loss, reason), media_id)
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


def compare(first, other, rules):
    """Return (verdict, reason); verdict is 'first', 'other' or 'unclear'. Without a real difference it is 'first'."""
    tier_f, tier_o = resolution_tier(first), resolution_tier(other)
    if not tier_f or not tier_o:
        return "unclear", "resolution unknown"
    rate_f, rate_o = first["rating"], other["rating"]
    score_f, score_o = rate_f["custom_format_score"], rate_o["custom_format_score"]
    groups_known = rate_f["group_known"] and rate_o["group_known"]
    note = "" if groups_known else "; release group unknown"

    # A negative score marks a release as unwanted, whatever its resolution
    if (score_f < 0) != (score_o < 0):
        return ("other" if score_f < 0 else "first",
                "custom format score is not negative (%d vs %d)%s" % (max(score_f, score_o), min(score_f, score_o), note))

    if tier_f != tier_o:
        if groups_known and score_f < 0 and score_f != score_o and (score_f > score_o) != (tier_f > tier_o):
            return "unclear", "resolution and custom format score disagree, and both scores are negative"
        return ("first" if tier_f > tier_o else "other",
                "higher resolution (%dp vs %dp)" % (max(tier_f, tier_o), min(tier_f, tier_o)))

    if groups_known and score_f != score_o:
        return ("first" if score_f > score_o else "other",
                "higher custom format score (%d vs %d)" % (max(score_f, score_o), min(score_f, score_o)))

    # Scores tie, or a group is unknown
    signals = technical_signals(first, other, rules)
    if not signals:
        return "first", "no meaningful difference" + note
    names = ", ".join(sorted(signals))
    if len(set(signals.values())) == 1:
        return "first" if 1 in signals.values() else "other", "better %s%s" % (names, note)
    if first["score"] == other["score"]:
        return "unclear", "mixed evidence (%s) and tied dupefinder scores%s" % (names, note)
    return ("first" if first["score"] > other["score"] else "other",
            "mixed evidence (%s), higher dupefinder score (%d vs %d)%s" % (
                names, max(first["score"], other["score"]), min(first["score"], other["score"]), note))


def best_copy(parts, tracked_id, rules):
    """
    Find the copy that wins against every other one. Returns (id or None, reason).
    The tracked copy also wins when there is no real difference; any other copy must be better than it.
    Without a tracked copy (None), the dupefinder score decides when there is no real difference.
    """
    if tracked_id is None:
        for i in sorted(parts, key=lambda i: -parts[i]["score"]):
            found = [compare(parts[i], parts[o], rules) for o in parts if o != i]
            if all(verdict == "first" for verdict, _ in found):
                return i, "; ".join(dict.fromkeys(reason for _, reason in found))
        return None, "no copy is better than all others"
    others = [i for i in parts if i != tracked_id]
    against_tracked = {i: compare(parts[tracked_id], parts[i], rules) for i in others}
    if all(verdict == "first" for verdict, _ in against_tracked.values()):
        return tracked_id, "; ".join(dict.fromkeys(reason for _, reason in against_tracked.values()))
    for i in sorted((i for i in others if against_tracked[i][0] == "other"), key=lambda i: -parts[i]["score"]):
        if all(compare(parts[i], parts[o], rules)[0] == "first" for o in others if o != i):
            return i, against_tracked[i][1]
    unclear = [reason for verdict, reason in against_tracked.values() if verdict == "unclear"]
    return None, unclear[0] if unclear else "several copies are better than the tracked one, but none is the best"


def mark_tracked(parts, tracked_file):
    """
    Set 'arr_tracked' on each part and return the ids of the copies that match the tracked file.
    They match by name, and by size too when several have that name.
    """
    name = os.path.basename(tracked_file["relativePath"]) if tracked_file else None
    found = [i for i, info in parts.items() if name and any(os.path.basename(f) == name for f in info["file"])]
    if len(found) > 1:
        same_size = [i for i in found if parts[i]["file_size"] == tracked_file.get("size")]
        found = same_size if len(same_size) == 1 else found
    for i, info in parts.items():
        info["arr_tracked"] = i in found
    return found


def decide_with_arr(parts, client, rules):
    """
    Pick the copy to keep. Adds 'rating' and 'arr_tracked' to each part.
    If a copy that Sonarr/Radarr does not track is better, it is only picked with IMPORT_KEPT_FILE:
    the caller then has to import it before the tracked one is removed.
    """
    try:
        title, tracked_file = client.lookup(next(iter(parts.values())))
        first = next(iter(parts.values()))
        # Known, but without a file: the best copy can be imported
        importable = not tracked_file and rules["IMPORT_KEPT_FILE"] and client.knows(first, title)
        if not tracked_file and not importable and rules["UNTRACKED_USES_SCORE"]:
            return decide_by_score(parts, rules)
        if not title:
            return review(client.why_not_found(first))
        if not tracked_file and not client.knows(first, title):
            unknown = client.why_unknown_episode(first, title)
        tracked = mark_tracked(parts, tracked_file)
        for info in parts.values():
            info["rating"] = client.rate(info["file"][0], title,
                                         tracked_file if info["arr_tracked"] else None)
    except ArrError as e:
        return review(str(e))

    issue = safety_issue(parts, rules)
    if issue:
        return review(issue)
    if not tracked_file:
        if not client.knows(first, title):
            return review(unknown)
        if not importable:
            return review("%s knows this title but has no file for it. Turn on IMPORT_KEPT_FILE to import the best copy, "
                          "or UNTRACKED_USES_SCORE to go by the dupefinder score alone" % client.kind)
        best, reason = best_copy(parts, None, rules)
        if not best:
            return review(reason)
        return keep_unless_loss(best, "%s has no file yet; %s" % (client.kind, reason + runtime_note(parts, rules)), parts, rules)
    if len(tracked) != 1:
        return review("%s tracks a file that is not among these copies in Plex: %s" % (
                          client.kind, os.path.basename(tracked_file["relativePath"])) if not tracked
                      else "more than one copy matches the file %s tracks" % client.kind)
    tracked_id = tracked[0]
    if tracked_file.get("size") != parts[tracked_id]["file_size"]:
        return review("Plex and %s report different sizes for the tracked file" % client.kind)
    if rules["ALWAYS_KEEP_TRACKED"]:
        return keep(tracked_id, "tracked by %s" % client.kind)

    best, reason = best_copy(parts, tracked_id, rules)
    if not best:
        return review(reason)
    reason += runtime_note(parts, rules)
    if best != tracked_id and not rules["IMPORT_KEPT_FILE"]:
        return review("untracked file looks better: %s; import it into %s before removing the other"
                      % (reason, client.kind), best)
    return keep_unless_loss(best, reason, parts, rules)


def decide_by_score(parts, rules):
    """Plex Dupefinder's own scoring, for titles without Sonarr/Radarr."""
    issue = safety_issue(parts, rules)
    if issue:
        return review(issue)
    ranked = sorted(parts, key=lambda i: parts[i]["score"], reverse=True)
    if parts[ranked[0]]["score"] == parts[ranked[1]]["score"]:
        return review("scores are tied")
    return keep_unless_loss(ranked[0], "highest dupefinder score" + runtime_note(parts, rules), parts, rules)
