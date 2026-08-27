from soundvia import SoundviaClient, SoundviaOAuth, SoundviaToken, SoundviaAuthError, authorize_interactive
from dotenv import load_dotenv
from urllib.parse import urlparse
import discordrpc
from discordrpc import utils
import logging
import time
import sys
import os
import json
import requests
import argparse
logger = logging.getLogger(__name__.replace("_", ""))

# Not to be confused with APP_TOKEN
APPID = "1522642631472185465"
USER_TOKEN_CACHE = "user_token.json"


class App:
    def __init__(self, logging_level: int = logging.INFO, app_id: str = APPID, poll_interval: int = 15):
        self.app_id = app_id
        self.poll_interval = poll_interval  # Discord rate-limits activity updates to ~1 per 15s
        self.logging_level = logging_level
        self.rpc = None
        self.APP_TOKEN = None
        self.oauth = None
        self.user_token = None

        # Parse CLI args first so they can influence logging level / poll interval
        # before anything else (logging setup, token validation, etc.) happens.
        self.args = self.argument_parser()
        self.setup_logging()

        logger.info("App started")

        if self.load_app_token():
            logger.critical("Could not read APP_TOKEN from .env file! Exiting in 3 seconds")
            self.shutdown()
        else:
            logger.debug("Read APP_TOKEN from .env")
        
        self.SVclient = SoundviaClient.from_token(self.APP_TOKEN)
        try:
            status = self.SVclient.get_status()
            if not status.ok:
                logger.critical("Invalid app token! Exiting in 3 seconds")
                self.shutdown()
            else:
                logger.debug("Valid app token")
        except requests.exceptions.RequestException:
            logger.critical("Could not validate app token! Exiting in 3 seconds")
            self.shutdown()

        self.setup_user_auth()
        self.SVclient = SoundviaClient.from_token(self.user_token.access_token, app_token=self.APP_TOKEN)

        try:
            self.start_discord_presence()
            self.run_forever()
        except discordrpc.exceptions.DiscordNotOpened:
            logger.critical("Could not find Discord. Is Discord running? Exiting in 3 seconds.")
            self.shutdown()
        except Exception: 
            logger.exception("Unexpected error while starting/updating Discord presence. Exiting in 3 seconds.")
            self.shutdown()
        except KeyboardInterrupt:
            logger.info("Shutting down.")
            self.shutdown(0, 0)

    def setup_logging(self):
        logger.setLevel(self.logging_level)
        logger.propagate = False
        if not logger.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter(
                '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
            ))
            logger.addHandler(handler)
        else:
            handler = logger.handlers[0]
        discord_log = logging.getLogger("Discord RPC")
        discord_log.setLevel(self.logging_level)
        discord_log.propagate = False
        if not discord_log.handlers:
            discord_log.addHandler(handler)

    def load_app_token(self) -> bool:
        load_dotenv()
        self.APP_TOKEN = os.getenv("APP_TOKEN")
        return self.APP_TOKEN is None

    def setup_user_auth(self):
        """
        Order of preference:
          1. Reuse a cached token from disk if present and not expired.
          2. If expired but a refresh_token exists, refresh it.
          3. Otherwise, run the full interactive browser login.
        """
        client_id = os.getenv("CLIENT_ID")
        client_secret = os.getenv("CLIENT_SECRET")
        redirect_uri = os.getenv("REDIRECT_URI", "http://localhost:8888/callback")

        if not client_id or not client_secret:
            logger.critical("CLIENT_ID / CLIENT_SECRET missing from .env! Exiting in 3 seconds")
            self.shutdown()
            return

        self.oauth = SoundviaOAuth(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)

        cached = self._load_cached_user_token()
        if cached and not cached.is_expired:
            logger.debug("Reusing cached user token.")
            self.user_token = cached
            return

        if cached and cached.refresh_token:
            try:
                logger.debug("Cached user token expired, attempting refresh...")
                self.user_token = self.oauth.refresh(cached)
                self._save_cached_user_token(self.user_token)
                return
            except SoundviaAuthError:
                logger.warning("Refresh failed, falling back to interactive login.")

        logger.info("No valid user token found -- opening browser for authorization.")
        port = urlparse(redirect_uri).port or 8888
        try:
            self.user_token = authorize_interactive(
                self.oauth, scopes=["user.read", "library.read", "now-listening.read"], port=port
            )
            self._save_cached_user_token(self.user_token)
        except SoundviaAuthError:
            logger.exception("User authorization failed.")
            self.shutdown()

    def _load_cached_user_token(self):
        if not os.path.exists(USER_TOKEN_CACHE):
            return None
        try:
            with open(USER_TOKEN_CACHE, "r") as f:
                data = json.load(f)
            return SoundviaToken(**data)
        except (json.JSONDecodeError, TypeError, KeyError):
            logger.warning("Cached user token file is corrupt, ignoring it.")
            return None

    def _save_cached_user_token(self, token: SoundviaToken):
        with open(USER_TOKEN_CACHE, "w") as f:
            json.dump(token.__dict__, f)
        logger.debug("Saved user token to cache.")

    def start_discord_presence(self):
        self.rpc = discordrpc.RPC(app_id=self.app_id)
        self.rpc.set_activity(
            details="Idling",
            act_type=discordrpc.Activity.Listening,
        )
        logger.info("Activity set to Idling until now-playing data is retrieved.")

    def run_forever(self):
        """
        replaces rpc.run() — keeps the process (and pipe) alive,
        while also giving you a hook to refresh the listening activity.
        """
        while True:
            self.update_now_playing()
            time.sleep(self.poll_interval)

    def _ensure_valid_user_token(self, force: bool = False):
        """
        Called before any request that depends on the user token, since
        (unlike the static APP_TOKEN) it can expire while the app is running.

        force=True skips the expires_in check -- used when the server
        rejects a request with 401 despite our token looking unexpired
        (clock drift, or expires_in being wrong/absent).
        """
        if not force and not self.user_token.is_expired:
            return

        if self.user_token.refresh_token:
            try:
                logger.debug("User token expired (or forced), refreshing...")
                self.user_token = self.oauth.refresh(self.user_token)
                self._save_cached_user_token(self.user_token)
                self.SVclient = SoundviaClient.from_token(self.user_token.access_token, app_token=self.APP_TOKEN)
                logger.debug("User token refreshed successfully.")
                return
            except SoundviaAuthError:
                logger.warning("Refresh failed, falling back to interactive login.")

        logger.info("Re-authorizing -- opening browser.")
        port = urlparse(self.oauth.redirect_uri).port or 8888
        self.user_token = authorize_interactive(
            self.oauth, scopes=["user.read", "library.read", "now-listening.read"], port=port
        )
        self._save_cached_user_token(self.user_token)
        self.SVclient = SoundviaClient.from_token(self.user_token.access_token, app_token=self.APP_TOKEN)

    def update_now_playing(self):
        self._ensure_valid_user_token()
        try:
            now_listening = self.SVclient.get_now_listening().json()
            logger.debug(f"Now-listening data: {now_listening}")
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 401:
                logger.debug("Got 401 despite token looking valid -- forcing refresh and retrying once.")
                self._ensure_valid_user_token(force=True)
                now_listening = self.SVclient.get_now_listening().json()
            else:
                raise
            
        # If not listening, set idle and reset last track ID
        if not now_listening.get("is_listening", False):
            self.rpc.set_activity(
                details="Idling",
                act_type=discordrpc.Activity.Listening,
            )
            self._last_track_id = None
            return
    
        track_id = now_listening.get("track_id")
        if track_id is None:
            logger.warning("No track_id in now_listening response, skipping update.")
            return
    
        # Fetch track details (fallback to 15s duration on failure)
        try:
            track_details = self.SVclient.get_track_details(track_id).json()
            logger.debug(f"Track_details: {track_details}")
            if not track_details.get("ok", False):
                logger.warning(f"Failed to fetch track details: {track_details.get('error', 'Unknown error')}")
                track_details = {"track": {"duration_seconds": 15}}
        except requests.exceptions.HTTPError as e:
            logger.warning(f"Failed to fetch track details: {e}")
            track_details = {"track": {"duration_seconds": 15}}
    
        logger.debug("Polling for now-playing data...")
    
        # Update only when the track ID changes
        if track_id != getattr(self, "_last_track_id", None):
            duration = track_details["track"]["duration_seconds"]
            progress = discordrpc.utils.progress_bar(current=0, duration=int(duration))
            self.rpc.set_activity(
                details=now_listening.get("title", "Unknown Title"),
                state=f"by {now_listening.get('artist_name', 'Unknown Artist')}",
                large_image=now_listening.get("cover_art", ""),
                small_image="https://cdn.discordapp.com/app-icons/1522642631472185465/e08d3dc26698a2d6f428f71a6bda1413.png?size=256",
                act_type=discordrpc.Activity.Listening,
                ts_start=progress["ts_start"],
                ts_end=progress["ts_end"],
            )
            self._last_track_id = track_id
        else:
            logger.debug("Track is still playing, no update needed.")

    def argument_parser(self) -> argparse.Namespace:
        global USER_TOKEN_CACHE
        parser = argparse.ArgumentParser(description="Soundvia Discord Rich Presence")
        parser.add_argument(
            "--verbose-logging",
            action="store_true",
            help="Enable DEBUG-level logging (default: INFO).",
        )
        parser.add_argument(
            "--poll-interval",
            type=int,
            default=None,
            metavar="SECONDS",
            help="Seconds between now-playing polls (default: 15). "
                 "Discord rate-limits activity updates to roughly once every 15s, "
                 "so values below that may be throttled.",
        )
        parser.add_argument(
            "--app-token-cache",
            "--user-token-cache",
            dest="user_token_cache",
            default=None,
            metavar="PATH",
            help=f"Path to the cached user token file (default: {USER_TOKEN_CACHE}).",
        )
        args = parser.parse_args()

        if args.verbose_logging:
            self.logging_level = logging.DEBUG

        if args.poll_interval is not None:
            if args.poll_interval <= 0:
                parser.error("--poll-interval must be a positive integer")
            if args.poll_interval < 15:
                logger.warning("--poll-interval is set below 15 seconds; Discord may throttle updates.")
            self.poll_interval = args.poll_interval

        if args.user_token_cache:
            USER_TOKEN_CACHE = args.user_token_cache

        return args

    def shutdown(self, wait_seconds: int = 3, status_code: int = 1):
        time.sleep(wait_seconds)
        if self.rpc:
            self.rpc.disconnect()
        sys.exit(status_code)


if __name__ == "__main__":
    app = App()