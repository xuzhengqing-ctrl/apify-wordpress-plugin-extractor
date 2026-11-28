import asyncio
import html
import re
from typing import Any
from urllib.parse import urlparse
import httpx
from apify import Actor

API_URL = "https://api.wordpress.org/plugins/info/1.2/"


def clean_text(raw_value: Any) -> str:
    if not raw_value:
        return ""
    text = html.unescape(str(raw_value))
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_author(raw_author: Any) -> tuple[str, str]:
    text = str(raw_author or "").strip()
    if not text:
        return "", ""
    href_match = re.search(r'href=["\']([^"\']+)["\']', text, re.IGNORECASE)
    author_url = html.unescape(href_match.group(1)).strip() if href_match else ""
    author_name = clean_text(text)
    return author_name, author_url


def extract_plugin_slug(raw_entry: str) -> str:
    text = raw_entry.strip()
    if not text:
        return ""
    if "://" in text or "wordpress.org" in text.lower():
        if not text.startswith(("http://", "https://")):
            text = f"https://{text}"
        parsed = urlparse(text)
        parts = [p for p in parsed.path.split("/") if p]
        if "plugins" in parts:
            idx = parts.index("plugins")
            if idx + 1 < len(parts):
                return parts[idx + 1].strip().lower()
        return parts[-1].strip().lower() if parts else ""
    return text.strip("/").lower()


def to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip().replace(",", "")))
        except ValueError:
            return default
    return default


def transform_plugin(item: dict[str, Any]) -> dict[str, Any]:
    slug = str(item.get("slug") or "").strip()
    author_name, author_url = parse_author(item.get("author"))

    rating_pct = to_int(item.get("rating"), 0)
    num_ratings = to_int(item.get("num_ratings"), 0)
    rating_stars = round(rating_pct / 20.0, 2) if num_ratings > 0 else None

    threads = to_int(item.get("support_threads"), 0)
    resolved = to_int(item.get("support_threads_resolved"), 0)
    resolution_rate = round((resolved / threads) * 100.0, 1) if threads > 0 else None

    raw_tags = item.get("tags")
    if isinstance(raw_tags, dict):
        tag_slugs = [str(k).strip() for k in raw_tags.keys() if k]
        tag_labels = [clean_text(v) for v in raw_tags.values() if v]
    elif isinstance(raw_tags, list):
        tag_slugs = [str(t).strip() for t in raw_tags if t]
        tag_labels = tag_slugs
    else:
        tag_slugs = []
        tag_labels = []

    homepage = str(item.get("homepage") or "").strip()
    if homepage and not homepage.startswith(("http://", "https://")):
        homepage = f"https://{homepage}"

    return {
        "slug": slug,
        "name": clean_text(item.get("name")),
        "version": str(item.get("version") or "").strip(),
        "activeInstalls": to_int(item.get("active_installs"), 0),
        "downloaded": to_int(item.get("downloaded"), 0),
        "rating": rating_stars,
        "ratingPercent": rating_pct,
        "numRatings": num_ratings,
        "authorName": author_name,
        "authorWebsite": author_url,
        "authorProfileUrl": str(item.get("author_profile") or "").strip(),
        "homepage": homepage,
        "donateLink": str(item.get("donate_link") or "").strip(),
        "requiresWpVersion": str(item.get("requires") or "").strip(),
        "testedWpVersion": str(item.get("tested") or "").strip(),
        "requiresPhpVersion": str(item.get("requires_php") or "").strip(),
        "supportThreads": threads,
        "supportThreadsResolved": resolved,
        "supportResolutionRatePct": resolution_rate,
        "addedDate": str(item.get("added") or "").strip(),
        "lastUpdated": str(item.get("last_updated") or "").strip(),
        "tags": tag_slugs[:20],
        "tagLabels": tag_labels[:20],
        "shortDescription": clean_text(item.get("short_description"))[:1000],
        "downloadLink": str(item.get("download_link") or "").strip(),
        "pluginUrl": f"https://wordpress.org/plugins/{slug}/" if slug else "",
    }


def build_base_fields() -> dict[str, Any]:
    return {
        "request[fields][active_installs]": "1",
        "request[fields][downloaded]": "1",
        "request[fields][homepage]": "1",
        "request[fields][short_description]": "1",
        "request[fields][tags]": "1",
        "request[fields][added]": "1",
        "request[fields][last_updated]": "1",
        "request[fields][donate_link]": "1",
        "request[fields][support_threads]": "1",
        "request[fields][support_threads_resolved]": "1",
        "request[fields][versions]": "0",
        "request[fields][sections]": "0",
        "request[fields][banners]": "0",
        "request[fields][icons]": "0",
        "request[fields][compatibility]": "0",
        "request[fields][ratings]": "0",
    }


async def fetch_single_plugin(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    slug: str,
) -> dict[str, Any] | None:
    params: dict[str, Any] = {
        "action": "plugin_information",
        "request[slug]": slug,
        **build_base_fields(),
    }
    async with semaphore:
        try:
            resp = await client.get(API_URL, params=params)
            if resp.status_code == 404:
                Actor.log.warning(f"Plugin not found: {slug}")
                return None
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("slug"):
                return transform_plugin(payload)
            return None
        except Exception as exc:
            Actor.log.warning(f"Failed to fetch plugin '{slug}': {exc}")
            return None


def matches_filters(
    rec: dict[str, Any],
    min_active_installs: int,
    min_rating: float,
    only_with_homepage: bool,
    tag_filter: str,
    author_filter: str,
) -> bool:
    if min_active_installs > 0 and rec["activeInstalls"] < min_active_installs:
        return False
    if min_rating > 0 and (rec["rating"] is None or rec["rating"] < min_rating):
        return False
    if only_with_homepage and not rec["homepage"]:
        return False
    if tag_filter:
        tags_blob = " ".join(rec["tags"] + rec["tagLabels"]).lower()
        if tag_filter not in tags_blob:
            return False
    if author_filter:
        author_blob = f"{rec['authorName']} {rec['authorProfileUrl']}".lower()
        if author_filter not in author_blob:
            return False
    return True


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}

        search = str(actor_input.get("search") or "").strip()
        browse = str(actor_input.get("browse") or "popular").strip().lower()
        if browse not in {"popular", "updated", "new", "top-rated", "featured"}:
            browse = "popular"

        tag = str(actor_input.get("tag") or "").strip().lower()
        author = str(actor_input.get("author") or "").strip().lower()

        raw_direct = actor_input.get("pluginSlugsOrUrls")
        direct_entries = [str(x).strip() for x in raw_direct if str(x).strip()] if isinstance(raw_direct, list) else []

        min_active_installs = max(0, to_int(actor_input.get("minActiveInstalls"), 0))
        min_rating = max(0.0, min(float(actor_input.get("minRating") or 0.0), 5.0))
        only_with_homepage = bool(actor_input.get("onlyWithHomepage", False))
        max_items = max(1, min(to_int(actor_input.get("maxItems"), 100), 3000))

        headers = {
            "User-Agent": "WordPress-Plugin-Developer-Extractor/1.0",
            "Accept": "application/json",
        }

        matched: list[dict[str, Any]] = []
        seen_slugs: set[str] = set()
        scanned = 0

        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers=headers) as client:
            if direct_entries:
                slugs: list[str] = []
                seen_direct: set[str] = set()
                for entry in direct_entries:
                    slug = extract_plugin_slug(entry)
                    if slug and slug not in seen_direct:
                        seen_direct.add(slug)
                        slugs.append(slug)

                semaphore = asyncio.Semaphore(5)
                tasks = [fetch_single_plugin(client, semaphore, s) for s in slugs]
                direct_results = await asyncio.gather(*tasks)
                for rec in direct_results:
                    if not rec or rec["slug"] in seen_slugs:
                        continue
                    scanned += 1
                    seen_slugs.add(rec["slug"])
                    if matches_filters(rec, min_active_installs, min_rating, only_with_homepage, "", ""):
                        matched.append(rec)
                        if len(matched) >= max_items:
                            break
            else:
                needs_client_filter = bool(
                    min_active_installs > 0
                    or min_rating > 0
                    or only_with_homepage
                    or (search and (tag or author))
                    or (tag and author)
                )
                per_page = 100
                max_pages = min(35, max((max_items // per_page) + 1, 10) if needs_client_filter else (max_items + per_page - 1) // per_page)
                page = 1

                while len(matched) < max_items and page <= max_pages:
                    params: dict[str, Any] = {
                        "action": "query_plugins",
                        "request[per_page]": str(per_page),
                        "request[page]": str(page),
                        **build_base_fields(),
                    }

                    client_tag = ""
                    client_author = ""
                    if search:
                        params["request[search]"] = search
                        client_tag = tag
                        client_author = author
                    elif tag:
                        params["request[tag]"] = tag
                        params["request[browse]"] = browse
                        client_author = author
                    elif author:
                        params["request[author]"] = author
                        params["request[browse]"] = browse
                    else:
                        params["request[browse]"] = browse

                    resp = await client.get(API_URL, params=params)
                    resp.raise_for_status()
                    payload = resp.json()
                    plugins = payload.get("plugins") if isinstance(payload, dict) else []
                    info = payload.get("info") if isinstance(payload, dict) else {}

                    if not isinstance(plugins, list) or not plugins:
                        break

                    scanned += len(plugins)
                    for item in plugins:
                        if not isinstance(item, dict):
                            continue
                        rec = transform_plugin(item)
                        slug = rec["slug"]
                        if not slug or slug in seen_slugs:
                            continue
                        seen_slugs.add(slug)

                        if matches_filters(
                            rec,
                            min_active_installs,
                            min_rating,
                            only_with_homepage,
                            client_tag,
                            client_author,
                        ):
                            matched.append(rec)
                            if len(matched) >= max_items:
                                break

                    total_pages = to_int(info.get("pages"), 0) if isinstance(info, dict) else 0
                    if total_pages and page >= total_pages:
                        break
                    page += 1

        chunk_size = 200
        for i in range(0, len(matched), chunk_size):
            await Actor.push_data(matched[i : i + chunk_size])

        Actor.log.info(
            f"Extraction complete: scanned {scanned} WordPress plugins, exported {len(matched)} records."
        )
