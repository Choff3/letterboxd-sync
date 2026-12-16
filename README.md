# letterboxd-sync

Grabs a [Letterboxd](https://letterboxd.com) watchlist using [https://github.com/screeny05/letterboxd-list-radarr](https://github.com/screeny05/letterboxd-list-radarr) and then adds the movies from that list to your [Plex](https://www.plex.tv/) watchlist.

## Getting Plex Token
https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/

## Run with docker-compose
```
services:
  letterboxd-sync:
    image: ghcr.io/choff3/letterboxd-sync:latest
    environment:
      - LETTERBOXD_USERNAME=<your Letterboxd username>
      - PLEX_TOKEN=<your Plex token>
      - PLEX_HOST=http://<your Plex host>:32400
      - BASE_URL=http://letterboxd-list:5000 # screeny05/letterboxd-list-radarr instance endpoint
      - COLLECTIONS=["<username>/list/<list-slug>"]
      - CRON_SCHEDULE=30 * * * * # Sets schedule for running the sync
      - RADARR_URL=http://<your Radarr host>:7878
      - RADARR_API_KEY=<your Radarr API key>
      - RADARR_WATCHLIST_PROFILE=<profile name for watchlist movies> # e.g. 4KRemux
      - RADARR_REMOVED_PROFILE=<profile name when removed from watchlist> # e.g. Downgrade
      - RADARR_COMPLETED_PROFILE=<profile name once quality cutoff is met> # e.g. HD
      - RADARR_TAG_NAME=letterboxd # Optional, defaults to "letterboxd"
      - UPTIME_KUMA_PUSH_URL=http://<your-uptime-kuma-host>:3001/api/push/<your-push-token>
    depends_on:
      - redis
      - letterboxd-list
    letterboxd-list:
        image: screeny05/letterboxd-list-radarr:latest
        environment:
            - REDIS_URL=redis://redis:6379
        depends_on:
            - redis
    redis:
        image: redis:6.0
```
