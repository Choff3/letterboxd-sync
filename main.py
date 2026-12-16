import json
import logging
import os
import sys
import time
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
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


class UptimeKumaPusher:
    def __init__(self, push_url):
        self.push_url = push_url.strip() if push_url else ""
        self.enabled = bool(self.push_url)
        if self.enabled:
            logger.debug("Uptime Kuma push monitoring enabled")
        else:
            logger.debug("UPTIME_KUMA_PUSH_URL not set; Uptime Kuma push pings disabled")

    def _build_url(self, status, msg, ping_ms=None):
        parsed = urlparse(self.push_url)
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query["status"] = status
        query["msg"] = msg[:240]
        if ping_ms is not None:
            query["ping"] = str(max(0, int(ping_ms)))
        return urlunparse(parsed._replace(query=urlencode(query)))

    def ping(self, phase, msg, ping_ms=None):
        if not self.enabled:
            return
        # Map logical phases ("start", "ok", "fail") to Uptime Kuma push statuses ("up", "down")
        kuma_status = "down" if phase == "fail" else "up"
        formatted_msg = f"{phase}: {msg}"
        url = self._build_url(status=kuma_status, msg=formatted_msg, ping_ms=ping_ms)
        logger.debug("Sending Uptime Kuma push (phase=%s, status=%s, msg='%s')", phase, kuma_status, formatted_msg)
        try:
            resp = requests.get(url, timeout=15)
            resp.raise_for_status()
            logger.debug("Uptime Kuma push succeeded (phase=%s, HTTP %s)", phase, resp.status_code)
        except requests.RequestException as exc:
            logger.warning("Failed to send Uptime Kuma push (phase=%s): %s", phase, exc)

    def start(self, msg="letterboxd-sync started"):
        self.ping(phase="start", msg=msg)

    def ok(self, msg="letterboxd-sync completed", ping_ms=None):
        self.ping(phase="ok", msg=msg, ping_ms=ping_ms)

    def fail(self, msg, ping_ms=None):
        self.ping(phase="fail", msg=msg, ping_ms=ping_ms)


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
    logger.info("Starting Radarr watchlist sync for Letterboxd user '%s'", letterboxd_username)
    watchlist = scrape_letterboxd(f"{base_url.rstrip('/')}/{letterboxd_username}/watchlist/")
    radarr = RadarrClient(radarr_url, radarr_api_key)

    watchlist_profile_id = radarr.get_quality_profile_id(watchlist_profile_name)
    removed_profile_id = radarr.get_quality_profile_id(removed_profile_name)
    completed_profile_id = (
        radarr.get_quality_profile_id(completed_profile_name)
        if completed_profile_name
        else None
    )
    root_folder = radarr.get_default_root_folder()
    lb_tag_id = radarr.get_or_create_tag_id(tag_name)

    logger.info(
        "Radarr sync config resolved: watchlist_profile='%s' (id=%s), removed_profile='%s' (id=%s), "
        "completed_profile=%s, tag='%s' (id=%s), root_folder='%s'",
        watchlist_profile_name,
        watchlist_profile_id,
        removed_profile_name,
        removed_profile_id,
        f"'{completed_profile_name}' (id={completed_profile_id})" if completed_profile_id is not None else "None",
        tag_name,
        lb_tag_id,
        root_folder,
    )

    radarr_movies = radarr.get_movies()
    by_imdb = {}
    by_tmdb = {}
    for movie in radarr_movies:
        imdb = normalize_imdb_id(movie.get("imdbId"))
        if imdb:
            by_imdb[imdb] = movie
        if movie.get("tmdbId"):
            by_tmdb[movie["tmdbId"]] = movie

    active_radarr_ids = set()
    newly_tagged_to_search = []
    added_count = 0
    updated_count = 0
    unchanged_count = 0
    missing_count = 0

    for film in watchlist:
        title = film.get("title", "Unknown Title")
        imdb_id = normalize_imdb_id(film.get("imdb_id"))
        tmdb_id = film.get("tmdb_id")
        logger.debug("Processing Letterboxd watchlist film '%s' (imdb=%s, tmdb=%s)", title, imdb_id, tmdb_id)

        movie = None
        was_just_added = False
        if imdb_id and imdb_id in by_imdb:
            movie = by_imdb[imdb_id]
            logger.debug("Matched '%s' in Radarr by IMDb ID %s (id=%s)", title, imdb_id, movie["id"])
        elif tmdb_id and tmdb_id in by_tmdb:
            movie = by_tmdb[tmdb_id]
            logger.debug("Matched '%s' in Radarr by TMDb ID %s (id=%s)", title, tmdb_id, movie["id"])

        if movie is None and imdb_id:
            lookup = radarr.lookup_by_imdb(imdb_id)
            if lookup and lookup.get("tmdbId"):
                if lookup["tmdbId"] in by_tmdb:
                    movie = by_tmdb[lookup["tmdbId"]]
                    logger.debug(
                        "Matched '%s' via IMDb lookup to existing Radarr TMDb ID %s (id=%s)",
                        title,
                        lookup["tmdbId"],
                        movie["id"],
                    )
                else:
                    movie = radarr.add_movie(
                        lookup_movie=lookup,
                        quality_profile_id=watchlist_profile_id,
                        root_folder_path=root_folder,
                        tag_ids=[lb_tag_id],
                        search=True,
                    )
                    if movie:
                        was_just_added = True
                        added_count += 1
                        by_tmdb[movie["tmdbId"]] = movie
                        if normalize_imdb_id(movie.get("imdbId")):
                            by_imdb[normalize_imdb_id(movie["imdbId"])] = movie

        if not movie:
            missing_count += 1
            logger.warning("Could not find or add '%s' (imdb=%s, tmdb=%s) in Radarr; skipping", title, imdb_id, tmdb_id)
            continue

        active_radarr_ids.add(movie["id"])

        current_tags = list(movie.get("tags", []))
        needs_tag = lb_tag_id not in current_tags
        needs_profile = movie.get("qualityProfileId") != watchlist_profile_id
        needs_monitor = not movie.get("monitored", False)

        if needs_tag or needs_profile or needs_monitor:
            changes = []
            if needs_tag:
                current_tags.append(lb_tag_id)
                changes.append(f"tag '{tag_name}' added")
                if not was_just_added:
                    newly_tagged_to_search.append(movie["id"])
                    changes.append("queued for search")
            if needs_profile:
                old_profile_id = movie.get("qualityProfileId")
                changes.append(f"profile {old_profile_id} -> '{watchlist_profile_name}' ({watchlist_profile_id})")
            if needs_monitor:
                changes.append("monitored False -> True")

            movie["tags"] = current_tags
            movie["qualityProfileId"] = watchlist_profile_id
            movie["monitored"] = True
            radarr.update_movie(movie)
            updated_count += 1
            logger.info("Updated '%s' (id=%s): %s", title, movie["id"], ", ".join(changes))
        else:
            unchanged_count += 1
            logger.debug(
                "'%s' (id=%s) already matches target state (profile='%s', tag='%s', monitored=True)",
                title,
                movie["id"],
                watchlist_profile_name,
                tag_name,
            )

    if newly_tagged_to_search:
        radarr.search_movies(newly_tagged_to_search)
    else:
        logger.debug("No existing movies newly tagged with '%s'; skipping active MoviesSearch trigger", tag_name)

    logger.info(
        "Watchlist active sync summary: added=%d, updated=%d, unchanged=%d, skipped_missing=%d",
        added_count,
        updated_count,
        unchanged_count,
        missing_count,
    )

    movies_to_search = []
    newly_removed_ids = set()
    for movie in radarr_movies:
        movie_id = movie["id"]
        title = movie.get("title", "Unknown Title")
        current_tags = list(movie.get("tags", []))
        if movie_id not in active_radarr_ids and lb_tag_id in current_tags:
            old_profile_id = movie.get("qualityProfileId")
            updated_tags = [t for t in current_tags if t != lb_tag_id]
            movie["tags"] = updated_tags
            movie["qualityProfileId"] = removed_profile_id
            radarr.update_movie(movie)
            movies_to_search.append(movie_id)
            newly_removed_ids.add(movie_id)
            logger.info(
                "Removed '%s' (id=%s) from watchlist sync: profile %s -> '%s' (%s), tag '%s' removed, queued for search",
                title,
                movie_id,
                old_profile_id,
                removed_profile_name,
                removed_profile_id,
                tag_name,
            )

    if movies_to_search:
        radarr.search_movies(movies_to_search)
    else:
        logger.info("No movies removed from Letterboxd watchlist; skipping MoviesSearch trigger")

    completed_count = 0
    if completed_profile_id is not None and completed_profile_id != removed_profile_id:
        for movie in radarr_movies:
            movie_id = movie["id"]
            title = movie.get("title", "Unknown Title")
            if movie_id in active_radarr_ids:
                continue
            if movie_id in newly_removed_ids:
                logger.debug(
                    "Skipping completion check for newly removed '%s' (id=%s); will evaluate on next run",
                    title,
                    movie_id,
                )
                continue
            if movie.get("qualityProfileId") == removed_profile_id and has_reached_desired_quality(movie):
                movie["qualityProfileId"] = completed_profile_id
                radarr.update_movie(movie)
                completed_count += 1
                quality_name = (
                    movie.get("movieFile", {})
                    .get("quality", {})
                    .get("quality", {})
                    .get("name", "Unknown")
                )
                logger.info(
                    "Transitioned '%s' (id=%s) to completed profile '%s' (%s) after reaching quality '%s'",
                    title,
                    movie_id,
                    completed_profile_name,
                    completed_profile_id,
                    quality_name,
                )
        logger.info("Completed profile check finished: transitioned %d movie(s) to '%s'", completed_count, completed_profile_name)
    elif completed_profile_id is None:
        logger.debug("RADARR_COMPLETED_PROFILE not set; skipping completed profile transitions")
    else:
        logger.warning(
            "RADARR_COMPLETED_PROFILE ('%s') matches RADARR_REMOVED_PROFILE ('%s'); skipping completion transition",
            completed_profile_name,
            removed_profile_name,
        )

    logger.info("Finished Radarr watchlist sync for '%s'", letterboxd_username)
    return {
        "added": added_count,
        "updated": updated_count,
        "removed": len(movies_to_search),
        "completed": completed_count,
    }


def plex_watchlist_sync(base_url, plex_host, plex_token, letterboxd_username):
    logger.info("Starting Plex watchlist sync for Letterboxd user '%s' against %s", letterboxd_username, plex_host)
    watchlist = scrape_letterboxd(f"{base_url.rstrip('/')}/{letterboxd_username}/watchlist/")

    server = PlexServer(plex_host, plex_token)
    plexAccount = MyPlexAccount(token=plex_token)
    logger.debug("Connected to PlexServer '%s' and MyPlexAccount '%s'", server.friendlyName, plexAccount.username)

    plexWatchlist = plexAccount.watchlist()
    logger.info("Retrieved %d item(s) from Plex Discover watchlist", len(plexWatchlist))
    plexImdbs = []
    for film in plexWatchlist:
        imdbid = extract_plex_imdb_id(film)
        if imdbid:
            plexImdbs.append(imdbid)

    added_count = 0
    already_present_count = 0
    not_on_server_count = 0

    for film in watchlist:
        imdb_id = normalize_imdb_id(film.get("imdb_id"))
        title = film.get("title", "Unknown Title")
        if not imdb_id:
            logger.warning("Skipping Letterboxd film '%s': missing IMDb ID", title)
            continue

        try:
            plex_film = server.library.section("Movies").getGuid(f"imdb://{imdb_id}")
            logger.debug("Found '%s' (imdb=%s) in Plex Movies library", title, imdb_id)
        except Exception:
            not_on_server_count += 1
            logger.info("'%s' (imdb=%s) not found in Plex Movies library; cannot add to Plex watchlist", title, imdb_id)
            continue

        if imdb_id in plexImdbs:
            already_present_count += 1
            logger.debug("'%s' (imdb=%s) is already on Plex watchlist", title, imdb_id)
        else:
            plexAccount.addToWatchlist(plex_film)
            added_count += 1
            logger.info("Added '%s' (imdb=%s) to Plex watchlist", title, imdb_id)

        if imdb_id in plexImdbs:
            plexImdbs.remove(imdb_id)

    removed_count = 0
    for imdbid in plexImdbs:
        try:
            plex_film = server.library.section("Movies").getGuid(f"imdb://{imdbid}")
            plexAccount.removeFromWatchlist(plex_film)
            removed_count += 1
            logger.info("Removed '%s' (imdb=%s) from Plex watchlist", plex_film.title, imdbid)
        except Exception as exc:
            logger.error("Failed to remove IMDb '%s' from Plex watchlist: %s", imdbid, exc)

    logger.info(
        "Plex watchlist sync complete: added=%d, removed=%d, already_present=%d, not_in_library=%d",
        added_count,
        removed_count,
        already_present_count,
        not_on_server_count,
    )
    return {"added": added_count, "removed": removed_count}


def plex_collection_sync(base_url, plex_host, plex_token, collections):
    logger.info("Starting Plex collection sync for %d configured list path(s)", len(collections))
    server = PlexServer(plex_host, plex_token)
    movies_section = server.library.section("Movies")
    synced_count = 0

    for listPath in collections:
        listUrl = build_list_url(base_url, listPath)
        logger.info("Syncing collection '%s' from URL: %s", listPath, listUrl)
        try:
            letterboxdList = scrape_letterboxd(listUrl)
        except RuntimeError as exc:
            logger.warning("Skipping collection '%s' due to fetch error: %s", listPath, exc)
            continue

        plexFilms = []
        missing_count = 0
        for film in letterboxdList:
            imdb_id = normalize_imdb_id(film.get("imdb_id"))
            title = film.get("title", "Unknown Title")
            if not imdb_id:
                logger.debug("Skipping list item '%s' without IMDb ID", title)
                continue

            try:
                plex_film = movies_section.getGuid(f"imdb://{imdb_id}")
                plexFilms.append(plex_film)
                logger.debug("Matched '%s' (imdb=%s) for collection", title, imdb_id)
            except Exception:
                missing_count += 1
                logger.debug("'%s' (imdb=%s) not found in Plex Movies library", title, imdb_id)
                continue

        collection_title = get_collection_name(listPath)
        try:
            plexCollection = movies_section.collection(collection_title)
            existing_items = plexCollection.items()
            existing_by_key = {item.ratingKey: item for item in existing_items}
            target_by_key = {item.ratingKey: item for item in plexFilms}

            to_add = [item for key, item in target_by_key.items() if key not in existing_by_key]
            to_remove = [item for key, item in existing_by_key.items() if key not in target_by_key]

            if to_add:
                plexCollection.addItems(to_add)
                logger.info("Added %d item(s) to Plex collection '%s'", len(to_add), collection_title)
            if to_remove:
                plexCollection.removeItems(to_remove)
                logger.info("Removed %d item(s) from Plex collection '%s'", len(to_remove), collection_title)
            if not to_add and not to_remove:
                logger.info("Plex collection '%s' is already up to date (%d items)", collection_title, len(plexFilms))
            synced_count += 1
        except NotFound:
            if not plexFilms:
                logger.warning(
                    "Skipping creation of collection '%s': 0 matching movies found in Plex library (%d missing)",
                    collection_title,
                    missing_count,
                )
                continue
            movies_section.createCollection(title=collection_title, items=plexFilms)
            logger.info(
                "Created Plex collection '%s' with %d movie(s) (%d list item(s) not in library)",
                collection_title,
                len(plexFilms),
                missing_count,
            )
            synced_count += 1

    return {"collections_synced": synced_count}


def main():
    started_at = time.monotonic()
    logger.info("Starting letterboxd-sync run")

    plex_token = os.getenv("PLEX_TOKEN")
    plex_host = os.getenv("PLEX_HOST")
    letterboxd_username = os.getenv("LETTERBOXD_USERNAME")
    base_url = os.getenv("BASE_URL", "http://letterboxd-list:5000")

    radarr_url = os.getenv("RADARR_URL")
    radarr_api_key = os.getenv("RADARR_API_KEY")
    watchlist_profile = os.getenv("RADARR_WATCHLIST_PROFILE")
    removed_profile = os.getenv("RADARR_REMOVED_PROFILE")
    completed_profile = os.getenv("RADARR_COMPLETED_PROFILE")
    radarr_tag_name = os.getenv("RADARR_TAG_NAME", "letterboxd")
    kuma_push_url = os.getenv("UPTIME_KUMA_PUSH_URL")

    kuma = UptimeKumaPusher(kuma_push_url)
    kuma.start("letterboxd-sync started")

    errors = []
    summary_parts = []

    try:
        if plex_token and plex_host:
            if letterboxd_username:
                try:
                    pw_stats = plex_watchlist_sync(base_url, plex_host, plex_token, letterboxd_username)
                    summary_parts.append(f"plex_wl=+{pw_stats['added']}/-{pw_stats['removed']}")
                except RuntimeError as exc:
                    err_msg = f"Plex watchlist sync failed: {exc}"
                    logger.error(err_msg)
                    errors.append(err_msg)
                except Exception as exc:
                    err_msg = f"Unexpected Plex watchlist error: {exc}"
                    logger.exception("Unexpected error during Plex watchlist sync")
                    errors.append(err_msg)
            else:
                logger.info("Skipping Plex watchlist sync: LETTERBOXD_USERNAME not set")

            raw_collections = os.getenv("COLLECTIONS")
            if raw_collections:
                try:
                    collections = json.loads(raw_collections)
                    if not isinstance(collections, list):
                        logger.warning("Skipping collections: COLLECTIONS must be a JSON list")
                    else:
                        col_stats = plex_collection_sync(base_url, plex_host, plex_token, collections)
                        summary_parts.append(f"collections={col_stats['collections_synced']}")
                except json.JSONDecodeError as exc:
                    err_msg = f"Invalid COLLECTIONS JSON: {exc}"
                    logger.error("Skipping collections: %s", err_msg)
                    errors.append(err_msg)
                except Exception as exc:
                    err_msg = f"Unexpected collection sync error: {exc}"
                    logger.exception("Unexpected error during Plex collection sync")
                    errors.append(err_msg)
            else:
                logger.info("Skipping Plex collection sync: COLLECTIONS not set")
        else:
            logger.warning("Skipping Plex sync: PLEX_TOKEN and/or PLEX_HOST not configured")

        if radarr_url and radarr_api_key and letterboxd_username:
            if watchlist_profile and removed_profile:
                try:
                    r_stats = radarr_watchlist_sync(
                        base_url=base_url,
                        letterboxd_username=letterboxd_username,
                        radarr_url=radarr_url,
                        radarr_api_key=radarr_api_key,
                        watchlist_profile_name=watchlist_profile,
                        removed_profile_name=removed_profile,
                        completed_profile_name=completed_profile,
                        tag_name=radarr_tag_name,
                    )
                    summary_parts.append(
                        f"radarr=+{r_stats['added']}/~{r_stats['updated']}/-{r_stats['removed']}/c{r_stats['completed']}"
                    )
                except RuntimeError as exc:
                    err_msg = f"Radarr watchlist sync failed: {exc}"
                    logger.error(err_msg)
                    errors.append(err_msg)
                except Exception as exc:
                    err_msg = f"Unexpected Radarr sync error: {exc}"
                    logger.exception("Unexpected error during Radarr watchlist sync")
                    errors.append(err_msg)
            else:
                logger.warning(
                    "Skipping Radarr sync: both RADARR_WATCHLIST_PROFILE and RADARR_REMOVED_PROFILE must be set"
                )
        else:
            logger.info(
                "Skipping Radarr sync: missing RADARR_URL, RADARR_API_KEY, or LETTERBOXD_USERNAME"
            )

        elapsed_ms = int((time.monotonic() - started_at) * 1000)
        summary_text = ", ".join(summary_parts) if summary_parts else "no sync tasks executed"

        if errors:
            fail_summary = f"{summary_text} | {len(errors)} error(s): {errors[0]}"
            logger.error("Completed letterboxd-sync run with errors in %d ms: %s", elapsed_ms, fail_summary)
            kuma.fail(fail_summary, ping_ms=elapsed_ms)
        else:
            ok_summary = f"{summary_text} ({elapsed_ms} ms)"
            logger.info("Completed letterboxd-sync run successfully: %s", ok_summary)
            kuma.ok(ok_summary, ping_ms=elapsed_ms)

    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started_at) * 1000)
        logger.exception("Fatal error in letterboxd-sync run")
        kuma.fail(f"fatal: {exc}", ping_ms=elapsed_ms)
        raise


if __name__ == "__main__":
    main()
