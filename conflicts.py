"""Decide which copy to keep, or that the title needs review."""
import os

from arr import ArrError


def review(reason, recommended=None):
    return {"keep": None, "reason": reason, "recommended": recommended}


def keep(media_id, reason):
    return {"keep": media_id, "reason": reason, "recommended": media_id}


def decide_with_arr(parts, client):
    """Keep the file Sonarr/Radarr tracks. An error is never a reason to pick another file."""
    try:
        _, tracked_file = client.lookup(next(iter(parts.values())))
    except ArrError as e:
        return review(str(e))
    tracked_name = os.path.basename(tracked_file["relativePath"]) if tracked_file else None
    for info in parts.values():
        info["arr_tracked"] = bool(tracked_name) and any(os.path.basename(f) == tracked_name for f in info["file"])
    for media_id, info in parts.items():
        if info["arr_tracked"]:
            return keep(media_id, "tracked by %s" % client.kind)
    return decide_by_score(parts)


def decide_by_score(parts):
    return keep(max(parts, key=lambda i: parts[i]["score"]), "highest dupefinder score")
