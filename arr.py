"""Read-only Sonarr/Radarr access. Only GET requests are made."""
import requests


class ArrError(Exception):
    """Sonarr/Radarr could not give a trustworthy answer."""


class ArrClient:
    """Sonarr or Radarr. Any failure raises ArrError, never an empty answer."""

    def __init__(self, kind, url, api_key, timeout=30):
        self.kind = kind  # 'sonarr' or 'radarr'
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._series = {}
        self._episodes = {}

    def get(self, path, **params):
        try:
            response = requests.get("%s/api/v3/%s" % (self.url, path), params=params,
                                    headers={"X-Api-Key": self.api_key}, timeout=self.timeout)
        except requests.RequestException as e:
            raise ArrError("%s is unreachable (%s)" % (self.kind, type(e).__name__)) from e
        if response.status_code != 200:
            raise ArrError("%s returned HTTP %d for %s" % (self.kind, response.status_code, path))
        try:
            return response.json()
        except ValueError as e:
            raise ArrError("%s returned invalid JSON for %s" % (self.kind, path)) from e

    def check(self):
        self.get("system/status")

    def lookup(self, part_info):
        """Return (series or movie, tracked file). Either is None when it does not exist."""
        return self._lookup_movie(part_info) if self.kind == "radarr" else self._lookup_episode(part_info)

    def _lookup_movie(self, part_info):
        if not part_info["tmdb_id"]:
            return None, None
        movies = [m for m in self.get("movie", tmdbId=part_info["tmdb_id"])
                  if m.get("tmdbId") == part_info["tmdb_id"]]
        if not movies:
            return None, None
        files = self.get("moviefile", movieId=movies[0]["id"]) if movies[0].get("hasFile") else []
        return movies[0], files[0] if files else None

    def _lookup_episode(self, part_info):
        tvdb_id = part_info["tvdb_id"]
        season, number = part_info["season_number"], part_info["episode_number"]
        if not tvdb_id or season is None or number is None:
            return None, None
        if tvdb_id not in self._series:
            matches = [s for s in self.get("series", tvdbId=tvdb_id) if s.get("tvdbId") == tvdb_id]
            self._series[tvdb_id] = matches[0] if matches else None
        series = self._series[tvdb_id]
        if not series:
            return None, None
        if series["id"] not in self._episodes:
            files = {f["id"]: f for f in self.get("episodefile", seriesId=series["id"])}
            self._episodes[series["id"]] = {
                (e["seasonNumber"], e["episodeNumber"]): files.get(e.get("episodeFileId"))
                for e in self.get("episode", seriesId=series["id"])}
        return series, self._episodes[series["id"]].get((season, number))
