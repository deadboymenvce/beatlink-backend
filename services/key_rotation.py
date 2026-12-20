import os
import time
import logging
import threading
from services.api_usage_tracker import (record_api_usage, fetch_spent_until, record_key_unusable,
                                        RESUBSCRIBE_RECHECK_S)

logger = logging.getLogger(__name__)

# Shared pool of backup RapidAPI accounts, reused across every API that rotates through
# them (currently: the Spotify scraper and the async-CDN YouTube downloader — see
# spotify_service.py / youtube_service.py). One physical account/key can be subscribed to
# several RapidAPI products at once, so the same 7 accounts cover both. Labelled by the
# account's own email (per the user's own request, 2026-08-11: "j'associe l'adresse mail
# du compte à la clé... fais de même") purely so a human looking at logs or the
# /settings usage panel can tell which account is which — never used for auth itself.
#
# Slot 1 (the primary key) is intentionally NOT in this pool: it's each service's own
# existing single env var (RAPIDAPI_KEY for YouTube, RAPIDAPI_KEY_SPOTIFY for Spotify),
# since those predate this rotation system and already work.
POOL_ACCOUNTS = [
    ("777asthma@gmail.com", "RAPIDAPI_KEY_POOL_2"),
    ("pluggzhawkins@gmail.com", "RAPIDAPI_KEY_POOL_3"),
    ("ryuklol724@gmail.com", "RAPIDAPI_KEY_POOL_4"),
    ("lifemaxxing51@gmail.com", "RAPIDAPI_KEY_POOL_5"),
    ("deadboymenvce@gmail.com", "RAPIDAPI_KEY_POOL_6"),
    ("lemondedebrian27@gmail.com", "RAPIDAPI_KEY_POOL_7"),
    ("bryanquibo.d@gmail.com", "RAPIDAPI_KEY_POOL_8"),
    # Added 2026-12-19 (founder): every account above had spent or lacked real-time-spotify-data-scraper since 14:11 UTC.
    ("menace.ant1virus@gmail.com", "RAPIDAPI_KEY_POOL_9"),
]

# A key is retried this long after the reset RapidAPI announced, so a clock a few seconds off
# does not ask again just before the new month opens.
RESET_MARGIN_S = 60

# A 429 that carries no "quota at zero" header is the provider asking to slow down, not the end
# of the month: the key only steps aside for this long.
THROTTLE_PAUSE_S = 15 * 60


class KeyRotator:
    """
    Picks the RapidAPI account of every call: always the FIRST account of the ordered list
    (the primary, then the shared pool above) that is usable right now.

    An account steps aside on a real signal only, and always for a known time:
      * its own X-RateLimit-Requests-Remaining header reports 1 or fewer left: until the reset
        RapidAPI announces in X-RateLimit-Requests-Reset;
      * a 403, "not subscribed to this API": RESUBSCRIBE_RECHECK_S, because a human can
        subscribe the account at any moment;
      * a 429 with quota left: THROTTLE_PAUSE_S.

    When that time is over the account is usable again by itself, and since the list is read
    from the top on every call, the rotation comes back to the first account as soon as it has
    reset. No restart, no manual step (founder, 2026-12-17: before, a reset account was only
    picked up by the next restart of the engine).

    One instance per API (constructed with that API's own primary key + the shared pool), so
    two APIs rotating through the same physical accounts still track and switch independently.
    """

    def __init__(self, api_name, primary_label, primary_env_var, use_pool=True):
        self.api_name = api_name
        # use_pool=False: this one account only, no rotation (the downloader on its paid account since 2026-12-20, engine 2.0.15).
        accounts = [(primary_label, os.getenv(primary_env_var))] + ([
            (label, os.getenv(env_var)) for label, env_var in POOL_ACCOUNTS
        ] if use_pool else [])
        # Drop any slot whose env var isn't set yet, so the pool can be filled in gradually
        # without the rotator ever handing back an empty key.
        self.accounts = [(label, key) for label, key in accounts if key]
        # Every read and write of _spent_until happens under this lock: the enrichment runs 4
        # workers in parallel on the same rotator.
        self._lock = threading.Lock()
        # label -> epoch seconds at which the account may be used again. Seeded from
        # api_usage_status so a restart inherits what the previous process already learned.
        self._spent_until = fetch_spent_until(api_name)
        with self._lock:
            usable = self._usable_locked()
        if not self.accounts:
            logger.error(f"❌ KeyRotator for {api_name}: no keys configured at all (checked {primary_env_var} + the shared pool)")
        elif not usable:
            logger.error(f"❌ KeyRotator for {api_name}: all {len(self.accounts)} configured account(s) are set aside, next one back {self._next_back()}")
        else:
            labels = ', '.join(label for label, _ in self.accounts)
            aside = [l for l, _ in self.accounts if l in self._spent_until]
            logger.info(f"✅ KeyRotator for {api_name}: {len(self.accounts)} account(s) configured [{labels}], "
                        f"starting on {usable[0][0]}, set aside: [{', '.join(aside)}]")

    def _usable_locked(self):
        """Accounts usable right now, in order. Caller holds the lock. An account whose time
        is over comes back here: this is the only place, and every call goes through it."""
        now = time.time()
        for label in [l for l, until in self._spent_until.items() if now >= until]:
            del self._spent_until[label]
            logger.info(f"⏰ {self.api_name}: '{label}' is back in the rotation")
        return [(label, key) for label, key in self.accounts if label not in self._spent_until]

    def _next_back(self):
        if not self._spent_until:
            return 'unknown'
        return time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(min(self._spent_until.values())))

    def current(self):
        """(label, key) for the account this call should use right now. (None, None) when
        nothing is configured, or when every configured account is set aside."""
        with self._lock:
            usable = self._usable_locked()
        return usable[0] if usable else (None, None)

    def _set_aside(self, label, seconds, reason):
        """Take `label` out of the rotation for `seconds`. Returns (retry, fresh): `retry` is
        True when another account can take the call now, `fresh` when this very call is the one
        that set it aside. Safe for parallel workers: the second one to report the same account
        changes nothing, and is still told to retry on the next account."""
        with self._lock:
            fresh = label not in self._spent_until
            if fresh:
                self._spent_until[label] = time.time() + seconds
            usable = self._usable_locked()
            if fresh and usable:
                logger.warning(f"⚠️ {self.api_name}: '{label}' {reason} — switching to '{usable[0][0]}'")
            elif fresh:
                logger.error(f"❌ {self.api_name}: '{label}' {reason} and no account is left, next one back {self._next_back()}")
        return bool(usable), fresh

    def note_response(self, headers, used_label=None):
        """Call once per response, with the label that made the call. Records the quota the
        response reports, and sets the account aside until its reset when it is nearly empty.

        Returns True when an immediate retry on another account is worth making."""
        if used_label is None:
            used_label = self.current()[0]
        if used_label is None:
            return False
        record_api_usage(self.api_name, headers, key_label=used_label)

        def to_int(name):
            try:
                return int(headers.get(name))
            except (TypeError, ValueError):
                return None

        remaining = to_int('X-RateLimit-Requests-Remaining')
        if remaining is None or remaining > 1:
            return False

        reset = to_int('X-RateLimit-Requests-Reset')
        seconds = (max(reset, 0) + RESET_MARGIN_S) if reset is not None else RESUBSCRIBE_RECHECK_S
        retry, _ = self._set_aside(used_label, seconds, f"down to {remaining} request(s) left")
        return retry

    def mark_unusable(self, used_label, reason, throttled=False):
        """Set an account aside on a signal that carries no quota figure: a 403 (the account is
        not subscribed to this API), or with throttled=True a 429 while quota is left.

        Returns True when another account can take the call."""
        if used_label is None:
            return False
        retry, fresh = self._set_aside(
            used_label, THROTTLE_PAUSE_S if throttled else RESUBSCRIBE_RECHECK_S, reason)
        # Outside the lock: a network call, which must not block the 4 parallel workers.
        # Written so the next process knows too. Not for a throttle: that table would then
        # show the account as not subscribed.
        if fresh and not throttled:
            record_key_unusable(self.api_name, used_label)
        return retry

    def usable_accounts(self, limit=None):
        """Every account worth trying now, in order, without changing anything. For a caller
        that tries several keys inside a single operation: a failed download says nothing about
        the key's quota, so it must not set the account aside."""
        with self._lock:
            out = self._usable_locked()
        return out[:limit] if limit else out

    def all_spent(self):
        """True when no account is usable right now: callers stop retrying."""
        return self.current()[0] is None
