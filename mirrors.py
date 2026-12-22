"""
Bring the scans of one or more Plex servers together into one list of titles.
A file counts as the same on two servers when its path inside the library and its size match.
Nothing here knows how the servers are kept the same, and nothing is changed.
"""


class Listing:
    """One title as one server lists it."""

    def __init__(self, server, item, section, title, parts):
        self.server, self.item, self.section, self.title = server, item, section, title
        self.parts = parts  # {media id: info}
        self.number = episode_number(item)


class Title:
    """One title to decide on, with its copies on every server."""

    def __init__(self, listings, parts, key, problem=None, doubt=None):
        self.listings = listings  # {server name: Listing}
        self.parts = parts  # {id: info}; info['on'] = {server name: media id}
        self.key = key
        self.problem = problem  # nothing may be deleted, whoever asks
        self.doubt = doubt  # a person should decide
        first = next(iter(listings.values()))
        self.section, self.name = first.section, first.title

    def on(self, server):
        """{id: info} of the copies on one server, as that server describes them."""
        listed = self.listings[server].parts if server in self.listings else {}
        return {i: listed[p["on"][server]] for i, p in self.parts.items() if p["on"].get(server) in listed}

    def unprotected(self, kept, removed):
        """Servers that would lose a copy without having one that is kept."""
        return [s for s in self.listings if any(s in self.parts[i]["on"] for i in removed)
                and not any(s in self.parts[i]["on"] for i in kept)]

    def drop(self, server, media_ids):
        """Forget copies that were removed from one server."""
        for i, info in list(self.parts.items()):
            if info["on"].get(server) in media_ids:
                del info["on"][server]
                if not info["on"]:
                    del self.parts[i]


def episode_number(item):
    return (item.parentIndex, item.index) if item.type == "episode" else None


def inside_library(path, roots):
    """The path below its library folder, the same on every server. The full path if there is none."""
    path = path.replace("\\", "/")
    for root in sorted((r.replace("\\", "/").rstrip("/") for r in roots), key=len, reverse=True):
        if path.startswith(root + "/"):
            return path[len(root) + 1:]
    return path


def single(listing):
    """A title that is only looked at on its own server."""
    for media_id, info in listing.parts.items():
        info["on"] = {listing.server.name: media_id}
    return Title({listing.server.name: listing}, listing.parts, listing.item.key)


class _Groups:
    """Which listings belong together."""

    def __init__(self):
        self.parent = {}

    def find(self, node):
        self.parent.setdefault(node, node)
        while self.parent[node] != node:
            node = self.parent[node]
        return node

    def join(self, a, b):
        a, b = self.find(a), self.find(b)
        self.parent[max(a, b)] = min(a, b)


def _files(listing):
    """[(path inside the library, size)] of each copy."""
    return [(_label(listing, info), info["file_size"]) for info in listing.parts.values()]


def _label(listing, info):
    return tuple(inside_library(f, listing.server.roots) for f in info["file"])


def combine(scans, find):
    """
    scans: {server name: [Listing, ...]} of the duplicates on each server.
    find(server name, label): [Listing, ...] of everything on that server with a file at this path,
    also when it is no duplicate there.
    Returns the titles, in the order of the first server.
    """
    nodes, by_file, by_key = [], {}, {}
    groups, elsewhere = _Groups(), {}

    def add(listing):
        name = listing.server.name
        node = by_key.get((name, listing.item.key))
        if node is None:
            node = by_key[name, listing.item.key] = len(nodes)
            nodes.append(listing)
            groups.find(node)
            for file in _files(listing):
                by_file.setdefault((name, listing.number) + file, []).append(node)
        return node

    for listings in scans.values():
        for listing in listings:
            add(listing)
    position = 0
    while position < len(nodes):  # grows while files turn up in titles that are no duplicates
        listing = nodes[position]
        for name in scans:
            if name == listing.server.name:
                continue
            for label, size in _files(listing):
                known = by_file.get((name, listing.number, label, size))
                if not known:
                    found = find(name, label)
                    same = [x for x in found if x.number == listing.number]
                    if found and not same:
                        elsewhere[position] = "%s lists one of these files under another episode" % name
                    exact = [x for x in same if (label, size) in _files(x)]
                    known = [add(x) for x in exact or same]
                for node in known:
                    groups.join(position, node)
        position += 1

    members = {}
    for node in range(len(nodes)):
        members.setdefault(groups.find(node), []).append(node)
    return [_merge([nodes[n] for n in found], next((elsewhere[n] for n in found if n in elsewhere), None), list(scans))
            for found in members.values()]


def _merge(found, problem, order):
    """One title from its listings on all servers."""
    found.sort(key=lambda x: order.index(x.server.name))
    listings, parts, by_label = {}, {}, {}
    key = " | ".join("%s:%s" % (x.server.name, x.item.key) for x in found)
    for listing in found:
        name = listing.server.name
        if name in listings:
            problem = problem or "%s lists these copies as different titles" % name
        listings.setdefault(name, listing)
        for media_id, info in listing.parts.items():
            info["title_key"] = "%s:%s" % (name, listing.item.key)
            label = _label(listing, info)
            merged = by_label.get(label)
            if merged and name in merged["on"]:
                if merged["file"] == info["file"]:
                    continue  # one file, listed in two titles
                problem = problem or "%s has two files at the same path in different library folders" % name
                merged, label = None, tuple(info["file"])
            if merged and merged["file_size"] != info["file_size"]:
                problem = problem or "a file has a different size on %s and %s" % (next(iter(merged["on"])), name)
            if not merged:
                number = len(parts) + 1
                merged = by_label[label] = parts[number] = dict(
                    info, id=number, label=list(label), show_key=key, title_key=key, on={})
            merged["on"][name] = media_id
    doubt = None
    for field, site in (("tmdb_id", "TMDB"), ("tvdb_id", "TVDB")):
        ids = {i[field] for x in found for i in x.parts.values() if i[field]}
        if len(ids) > 1:
            doubt = "the servers match these files to different titles (%s %s)" % (site, " vs ".join(map(str, sorted(ids))))
    return Title(listings, parts, key, problem, doubt)
