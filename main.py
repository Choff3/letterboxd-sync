import json
import os
import sys
import requests
from plexapi.myplex import MyPlexAccount
from plexapi.server import PlexServer


def scrape_letterboxd(listUrl):
    try:
        print("Grabbing " + listUrl)
        return requests.get(listUrl, timeout=30).json()
    except Exception:
        sys.exit("Failed to connect to Letterboxd")


def get_playlist_name(path_string):
    path_string = path_string.rstrip("/")
    parts = path_string.split("/")

    username = parts[0]
    list_name = parts[-1]

    return f"{list_name} by {username}"


def normalize_imdb_id(imdb_id):
    if not imdb_id:
        return None
    imdb_id = str(imdb_id).strip()
    return imdb_id if imdb_id.startswith("tt") else f"tt{imdb_id}"


def has_reached_desired_quality(movie):
    if not movie.get("hasFile"):
        return False
    movie_file = movie.get("movieFile")
    if not movie_file:
        return False
    # Radarr sets qualityCutoffNotMet=False once the file meets or exceeds the profile's cutoff
    return movie_file.get("qualityCutoffNotMet") is False


class RadarrClient:
    def __init__(self, base_url, api_key):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "X-Api-Key": api_key,
            "Content-Type": "application/json",
        })

    def _request(self, method, path, **kwargs):
        url = f"{self.base_url}/api/v3/{path.lstrip('/')}"
        resp = self.session.request(method, url, timeout=30, **kwargs)
        resp.raise_for_status()
        if resp.text:
            return resp.json()
        return None

    def get_movies(self):
        return self._request("GET", "/movie") or []

    def update_movie(self, movie):
        movie_id = movie["id"]
        return self._request("PUT", f"/movie/{movie_id}", json=movie)

    def lookup_by_imdb(self, imdb_id):
        results = self._request("GET", "/movie/lookup", params={"term": f"imdb:{imdb_id}"}) or []
        return results[0] if results else None

    def add_movie(self, lookup_movie, quality_profile_id, root_folder_path, tag_ids, search=False):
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
        return self._request("POST", "/movie", json=payload)

    def get_quality_profile_id(self, profile_name):
        profiles = self._request("GET", "/qualityprofile") or []
        for profile in profiles:
            if profile.get("name", "").lower() == profile_name.lower():
                return profile["id"]
        available = [p.get("name") for p in profiles]
        raise ValueError(f"Quality profile '{profile_name}' not found in Radarr. Available: {available}")

    def get_default_root_folder(self):
        folders = self._request("GET", "/rootfolder") or []
        if not folders:
            raise ValueError("No root folders configured in Radarr.")
        return folders[0]["path"]

    def get_or_create_tag_id(self, tag_label):
        tags = self._request("GET", "/tag") or []
        for tag in tags:
            if tag.get("label", "").lower() == tag_label.lower():
                return tag["id"]
        created = self._request("POST", "/tag", json={"label": tag_label.lower()})
        return created["id"]

    def search_movies(self, movie_ids):
        if not movie_ids:
            return
        payload = {
            "name": "MoviesSearch",
            "movieIds": list(dict.fromkeys(movie_ids)),
        }
        return self._request("POST", "/command", json=payload)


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
    watchlist = scrape_letterboxd(f"{base_url}/{letterboxd_username}/watchlist/")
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

    for film in watchlist:
        title = film.get("title", "Unknown Title")
        imdb_id = normalize_imdb_id(film.get("imdb_id"))
        tmdb_id = film.get("tmdb_id")

        movie = None
        if imdb_id and imdb_id in by_imdb:
            movie = by_imdb[imdb_id]
        elif tmdb_id and tmdb_id in by_tmdb:
            movie = by_tmdb[tmdb_id]

        if movie is None and imdb_id:
            lookup = radarr.lookup_by_imdb(imdb_id)
            if lookup and lookup.get("tmdbId"):
                if lookup["tmdbId"] in by_tmdb:
                    movie = by_tmdb[lookup["tmdbId"]]
                else:
                    print(f"Adding '{title}' to Radarr with profile '{watchlist_profile_name}'")
                    movie = radarr.add_movie(
                        lookup_movie=lookup,
                        quality_profile_id=watchlist_profile_id,
                        root_folder_path=root_folder,
                        tag_ids=[lb_tag_id],
                        search=False,
                    )
                    if movie:
                        by_tmdb[movie["tmdbId"]] = movie
                        if normalize_imdb_id(movie.get("imdbId")):
                            by_imdb[normalize_imdb_id(movie["imdbId"])] = movie

        if not movie:
            print(f"Could not find or add '{title}' in Radarr")
            continue

        active_radarr_ids.add(movie["id"])

        current_tags = list(movie.get("tags", []))
        needs_tag = lb_tag_id not in current_tags
        needs_profile = movie.get("qualityProfileId") != watchlist_profile_id

        if needs_tag or needs_profile:
            if needs_tag:
                current_tags.append(lb_tag_id)
            movie["tags"] = current_tags
            movie["qualityProfileId"] = watchlist_profile_id
            radarr.update_movie(movie)
            print(f"Updated '{title}' in Radarr: profile='{watchlist_profile_name}', tag='{tag_name}' added")
        else:
            print(f"'{title}' already has profile='{watchlist_profile_name}' and tag='{tag_name}'")

    # Movies that had the letterboxd tag but are no longer on the Letterboxd watchlist
    movies_to_search = []
    for movie in radarr_movies:
        movie_id = movie["id"]
        current_tags = list(movie.get("tags", []))
        if movie_id not in active_radarr_ids and lb_tag_id in current_tags:
            updated_tags = [t for t in current_tags if t != lb_tag_id]
            movie["tags"] = updated_tags
            movie["qualityProfileId"] = removed_profile_id
            radarr.update_movie(movie)
            movies_to_search.append(movie_id)
            print(
                f"Removed '{movie.get('title')}' from watchlist sync: "
                f"profile='{removed_profile_name}', tag='{tag_name}' removed, queued for search"
            )

    if movies_to_search:
        radarr.search_movies(movies_to_search)
        print(f"Triggered Radarr MoviesSearch command for {len(movies_to_search)} movie(s)")

    # Transition movies on RADARR_REMOVED_PROFILE that have reached desired quality to RADARR_COMPLETED_PROFILE
    if completed_profile_id is not None and completed_profile_id != removed_profile_id:
        for movie in radarr_movies:
            if movie["id"] in active_radarr_ids:
                continue
            if movie.get("qualityProfileId") == removed_profile_id and has_reached_desired_quality(movie):
                movie["qualityProfileId"] = completed_profile_id
                radarr.update_movie(movie)
                quality_name = (
                    movie.get("movieFile", {})
                    .get("quality", {})
                    .get("quality", {})
                    .get("name", "Unknown")
                )
                print(
                    f"Updated '{movie.get('title')}' in Radarr: reached desired quality ({quality_name}), "
                    f"profile changed from '{removed_profile_name}' to '{completed_profile_name}'"
                )


def plex_watchlist_sync(base_url, plex_host, plex_token, letterboxd_username):
    watchlist = scrape_letterboxd(base_url + "/" + letterboxd_username + "/watchlist/")

    server = PlexServer(plex_host, plex_token)
    plexAccount = MyPlexAccount(token=plex_token)

    plexWatchlist = plexAccount.watchlist()
    plexImdbs = []
    for film in plexWatchlist:
        imdbid = film.guids[0].id.split("imdb://", 1)[1]
        plexImdbs.append(imdbid)

    for film in watchlist:
        try:
            plex_film = server.library.section("Movies").getGuid("imdb://" + film["imdb_id"])
            print("Found " + film["title"] + " on Plex server")
        except Exception:
            print(film["title"] + " could not be found on Plex server")
            continue

        if film["imdb_id"] in plexImdbs:
            print(film["title"] + " is already on Plex watchlist")
        else:
            plexAccount.addToWatchlist(plex_film)
            print("Added " + film["title"] + " to Plex watchlist")

        try:
            plexImdbs.remove(film["imdb_id"])
        except ValueError:
            print("Error removing " + film["title"] + " from Plex watchlist")

    for imdbid in plexImdbs:
        try:
            plex_film = server.library.section("Movies").getGuid("imdb://" + imdbid)
            plexAccount.removeFromWatchlist(plex_film)
            print("Removed " + plex_film.title + " from Plex watchlist")
        except Exception:
            print("Error removing " + imdbid + " from Plex watchlist")


def plex_list_sync(plex_host, plex_token, playlists):
    server = PlexServer(plex_host, plex_token)

    for listUrl in playlists:
        letterboxdList = scrape_letterboxd(listUrl)
        plexFilms = []

        for film in letterboxdList:
            try:
                plex_film = server.library.section("Movies").getGuid("imdb://" + film["imdb_id"])
                plexFilms.append(plex_film)
                print("Found " + film["title"] + " on Plex server")
            except Exception:
                print(film["title"] + " could not be found on Plex server")
                continue

        try:
            plexPlaylist = server.playlist(listUrl)
            plexPlaylist.delete()
            print("Recreating playlist")
        except Exception:
            print("Creating new playlist")
        finally:
            server.createPlaylist(title=get_playlist_name(listUrl), items=plexFilms)


def main():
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

    if plex_token and plex_host:
        if letterboxd_username:
            plex_watchlist_sync(base_url, plex_host, plex_token, letterboxd_username)
        else:
            print("Skipping Plex watchlist")
        try:
            playlists = json.loads(os.environ["PLAYLISTS"])
            plex_list_sync(plex_host, plex_token, playlists)
        except Exception:
            print("Skipping playlists")
    else:
        print("Missing PLEX_TOKEN and/or PLEX_HOST")

    if radarr_url and radarr_api_key and letterboxd_username:
        if watchlist_profile and removed_profile:
            radarr_watchlist_sync(
                base_url=base_url,
                letterboxd_username=letterboxd_username,
                radarr_url=radarr_url,
                radarr_api_key=radarr_api_key,
                watchlist_profile_name=watchlist_profile,
                removed_profile_name=removed_profile,
                completed_profile_name=completed_profile,
                tag_name=radarr_tag_name,
            )
        else:
            print("Skipping Radarr sync: set RADARR_WATCHLIST_PROFILE and RADARR_REMOVED_PROFILE")
    else:
        print("Skipping Radarr sync: missing RADARR_URL, RADARR_API_KEY, or LETTERBOXD_USERNAME")


if __name__ == "__main__":
    main()
