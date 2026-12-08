import hashlib
import re
EPISODE_RE = re.compile(r"(?P<title>.+?)\s+S(?P<season>\d{1,2})\s*E(?P<episode>\d{1,3})(?:\s*[-–:|].*)?$", re.IGNORECASE)
YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def parse_episode(name):
    match = EPISODE_RE.search(name or "")
    if not match:
        return None
    title = match.group("title").strip(" ._-:")
    if not title:
        return None
    return {
        "title": title,
        "season": int(match.group("season")),
        "episode": int(match.group("episode")),
    }


def title_year(name):
    years = YEAR_RE.findall(name or "")
    return int(years[-1]) if years else None


def library_item(item):
    episode = parse_episode(item["name"])
    return {
        "id": item["id"],
        "name": item["name"],
        "category": item["category"],
        "logo": item["logo"],
        "streamType": item["streamType"],
        "season": episode["season"],
        "episode": episode["episode"],
    }


def build_index(items, section_pattern):
    groups = {}
    for item in items:
        category = item["category"]
        if "|" in category or section_pattern.fullmatch(category):
            continue
        episode = parse_episode(item["name"])
        if not episode:
            continue
        normalized_title = " ".join(episode["title"].casefold().split())
        key = hashlib.sha256(normalized_title.encode("utf-8")).hexdigest()
        group = groups.get(key)
        if group is None:
            group = {
                "key": key,
                "title": episode["title"],
                "year": title_year(episode["title"]),
                "categories": set(),
                "episodes": [],
            }
            groups[key] = group
        group["categories"].add(category)
        group["episodes"].append((episode["season"], episode["episode"], item))
    for group in groups.values():
        group["categories"] = sorted(group["categories"], key=str.casefold)
        group["episodes"].sort(key=lambda entry: (entry[0], entry[1], entry[2]["name"].casefold(), entry[2]["id"]))
    return {"series": groups}


def matching_episodes(episodes, query, category):
    folded = query.casefold()
    return [
        item
        for _, _, item in episodes
        if (not category or category == "All" or item["category"] == category)
        and (not folded or folded in item["name"].casefold() or folded in item["category"].casefold())
    ]


def matching_series(groups, query, category):
    folded = query.casefold()
    result = []
    for group in groups.values():
        episodes = group["episodes"]
        if category and category != "All":
            episodes = [entry for entry in episodes if entry[2]["category"] == category]
        if not episodes:
            continue
        categories = sorted({entry[2]["category"] for entry in episodes}, key=str.casefold)
        if folded and folded not in group["title"].casefold() and not any(folded in value.casefold() for value in categories):
            continue
        result.append({**group, "categories": categories, "episodeCount": len(episodes)})
    return result
