import json
import logging
import os
import sys
import requests
from plexapi.exceptions import NotFound
from plexapi.myplex import MyPlexAccount
from plexapi.server import PlexServer


def setup_logging():
    raw_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, raw_level, None)
    invalid_level = None
    if not isinstance(level, int):
        invalid_level = raw_level
        level = logging.INFO

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s | %(levelname)-8s | %(funcName)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(level)
    root_logger.addHandler(handler)

    third_party_level = logging.DEBUG if level == logging.DEBUG else logging.WARNING
    logging.getLogger("urllib3").setLevel(third_party_level)
    logging.getLogger("requests").setLevel(third_party_level)

    logger = logging.getLogger("letterboxd_sync")
    if invalid_level:
        logger.warning("Invalid LOG_LEVEL='%s'; defaulting to INFO", invalid_level)
    logger.debug("Logging initialized at level %s", logging.getLevelName(level))
    return logger


logger = setup_logging()


def scrape_letterboxd(listUrl):
    logger.info("Fetching Letterboxd endpoint: %s", listUrl)
    try:
        resp = requests.get(listUrl, timeout=30)
        logger.debug("Received HTTP %s from %s", resp.status_code, listUrl)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            logger.info("Fetched %d item(s) from %s", len(data), listUrl)
        else:
            logger.debug("Fetched non-list JSON payload from %s (type=%s)", listUrl, type(data).__name__)
        return data
    except (requests.RequestException, ValueError) as exc:
        logger.error("Failed to fetch or parse Letterboxd endpoint '%s': %s", listUrl, exc)
        raise RuntimeError(f"Failed to fetch or parse Letterboxd endpoint '{listUrl}': {exc}") from exc


def build_list_url(base_url, list_path):
    cleaned = list_path.strip()
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    normalized_base = base_url.rstrip("/")
    normalized_path = cleaned.strip("/")
    return f"{normalized_base}/{normalized_path}/"


def get_collection_name(path_string):
    path_string = path_string.rstrip("/")
    parts = path_string.split("/")
    list_slug = parts[-1]
    name = list_slug.replace("-", " ").title()
    logger.debug("Derived collection name '%s' from path '%s'", name, path_string)
    return name


def normalize_imdb_id(imdb_id):
    if not imdb_id:
        return None
    cleaned = str(imdb_id).strip()
    return cleaned if cleaned.startswith("tt") else f"tt{cleaned}"


def extract_plex_imdb_id(plex_item):
    for guid in getattr(plex_item, "guids", []) or []:
        guid_id = getattr(guid, "id", "")
        if guid_id.startswith("imdb://"):
            return normalize_imdb_id(guid_id.split("imdb://", 1)[1])
    logger.debug("No imdb:// GUID found on Plex item '%s'", getattr(plex_item, "title", "Unknown"))
    return None


def has_reached_desired_quality(movie):
    title = movie.get("title", "Unknown Title")
    movie_id = movie.get("id")
    if not movie.get("hasFile"):
        logger.debug("Movie '%s' (id=%s) has no downloaded file; quality cutoff not reached", title, movie_id)
        return False
    movie_file = movie.get("movieFile")
    if not movie_file:
        logger.debug("Movie '%s' (id=%s) hasFile=True but missing movieFile details", title, movie_id)
        return False
    cutoff_not_met = movie_file.get("qualityCutoffNotMet")
    reached = cutoff_not_met is False
    logger.debug(
        "Quality check for '%s' (id=%s): hasFile=True, qualityCutoffNotMet=%s -> reached=%s",
        title,
        movie_id,
        cutoff_not_met,
        reached,
    )
    return reached


class RadarrClient:
    def __init__(self, base_url, api_key):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "X-Api-Key": api_key,
            "Content-Type": "application/json",
        })
        logger.debug("Initialized RadarrClient for %s", self.base_url)

    def _request(self, method, path, **kwargs):
        url = f"{self.base_url}/api/v3/{path.lstrip('/')}"
        logger.debug("Radarr API %s %s", method, url)
        resp = self.session.request(method, url, timeout=30, **kwargs)
        logger.debug("Radarr API %s %s -> HTTP %s", method, url, resp.status_code)
        resp.raise_for_status()
        if resp.text:
            return resp.json()
        return None

    def get_movies(self):
        movies = self._request("GET", "/movie") or []
        logger.info("Retrieved %d movie(s) from Radarr library", len(movies))
        return movies

    def update_movie(self, movie):
        movie_id = movie["id"]
        title = movie.get("title", "Unknown Title")
        logger.debug(
            "Sending PUT /movie/%s for '%s' (profileId=%s, monitored=%s, tags=%s)",
            movie_id,
            title,
            movie.get("qualityProfileId"),
            movie.get("monitored"),
            movie.get("tags"),
        )
        updated = self._request("PUT", f"/movie/{movie_id}", json=movie)
        logger.info("Saved Radarr updates for '%s' (id=%s)", title, movie_id)
        return updated

    def lookup_by_imdb(self, imdb_id):
        logger.debug("Looking up IMDb ID '%s' in Radarr", imdb_id)
        results = self._request("GET", "/movie/lookup", params={"term": f"imdb:{imdb_id}"}) or []
        if not results:
            logger.warning("Radarr lookup returned no matches for imdb:%s", imdb_id)
            return None
        logger.debug("Radarr lookup matched '%s' (tmdbId=%s)", results[0].get("title"), results[0].get("tmdbId"))
        return results[0]

    def add_movie(self, lookup_movie, quality_profile_id, root_folder_path, tag_ids, search=True):
        payload = {
            "title": lookup_movie["title"],
            "year": lookup_movie.get("year"),
            "titleSlug": lookup_movie.get("titleSlug"),
            "tmdbId": lookup_movie["tmdbId"],
            "images": lookup_movie.get("images", []),
            "qualityProfileId": quality_profile_id,
            "rootFolderPath": root_folder_path,
            "monitored": True,
            "minimumAvailability": lookup_movie.get("minimumAvailability", "released"),
            "tags": tag_ids,
            "addOptions": {
                "searchForMovie": search,
            },
        }
        logger.info(
            "Adding '%s' (%s, tmdbId=%s) to Radarr: profileId=%s, rootFolder='%s', tags=%s, searchForMovie=%s",
            payload["title"],
            payload.get("year"),
            payload["tmdbId"],
            quality_profile_id,
            root_folder_path,
            tag_ids,
            search,
        )
        added = self._request("POST", "/movie", json=payload)
        logger.info("Successfully added '%s' to Radarr (id=%s)", added.get("title"), added.get("id"))
        return added

    def get_quality_profile_id(self, profile_name):
        profiles = self._request("GET", "/qualityprofile") or []
        for profile in profiles:
            if profile.get("name", "").lower() == profile_name.lower():
                logger.debug("Resolved quality profile '%s' -> id=%s", profile_name, profile["id"])
                return profile["id"]
        available = [p.get("name") for p in profiles]
        logger.error("Quality profile '%s' not found in Radarr; available profiles: %s", profile_name, available)
        raise ValueError(f"Quality profile '{profile_name}' not found in Radarr. Available: {available}")

    def get_default_root_folder(self):
        folders = self._request("GET", "/rootfolder") or []
        if not folders:
            logger.error("No root folders configured in Radarr")
            raise ValueError("No root folders configured in Radarr.")
        path = folders[0]["path"]
        logger.debug("Using default Radarr root folder: %s", path)
        return path

    def get_or_create_tag_id(self, tag_label):
        tags = self._request("GET", "/tag") or []
        for tag in tags:
            if tag.get("label", "").lower() == tag_label.lower():
                logger.info("Found existing Radarr tag '%s' (id=%s)", tag.get("label"), tag["id"])
                return tag["id"]
        logger.info("Radarr tag '%s' not found; creating tag", tag_label.lower())
        created = self._request("POST", "/tag", json={"label": tag_label.lower()})
        logger.info("Created Radarr tag '%s' with id=%s", created.get("label"), created["id"])
        return created["id"]

    def search_movies(self, movie_ids):
        if not movie_ids:
            logger.debug("No movie IDs queued for Radarr search")
            return
        unique_ids = list(dict.fromkeys(movie_ids))
        logger.info("Dispatching Radarr MoviesSearch command for %d movie(s): %s", len(unique_ids), unique_ids)
        payload = {
            "name": "MoviesSearch",
            "movieIds": unique_ids,
        }
        result = self._request("POST", "/command", json=payload)
        logger.info("Radarr MoviesSearch command submitted (commandId=%s)", (result or {}).get("id"))
        return result


def radarr_watchlist_sync(
    base_url,
    letterboxd_username,
    radarr_url,
    radarr_api_key,
    watchlist_profile_name,
    removed_profile_name,
    completed_profile_name=None,
    tag_name="letterboxd",
):
    logger.info("Starting Radarr watchlist sync for Letterboxd user '%s'", letter
