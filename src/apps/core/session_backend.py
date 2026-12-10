import time

from django.contrib.sessions.backends.cached_db import SessionStore as CachedDBSessionStore

_DB_SYNC_INTERVAL_SECONDS = 60
_SLIDING_KEYS = frozenset({"_last_activity_ts", "_db_sync_ts"})


class SessionStore(CachedDBSessionStore):
    """
    Cached-DB session store that always updates Redis on save() while throttling
    redundant PostgreSQL UPDATEs when only sliding-window activity timestamps change.
    """

    def __setitem__(self, key, value):
        if key not in _SLIDING_KEYS:
            self._force_db_sync = True
        super().__setitem__(key, value)

    def __delitem__(self, key):
        if key not in _SLIDING_KEYS:
            self._force_db_sync = True
        super().__delitem__(key)

    def pop(self, key, *args):
        if key not in _SLIDING_KEYS:
            self._force_db_sync = True
        return super().pop(key, *args)

    def save(self, must_create=False):
        if must_create or not self.session_key:
            session_data = self._get_session(no_load=must_create)
            session_data["_db_sync_ts"] = time.time()
            self._force_db_sync = False
            return super().save(must_create=must_create)

        session_data = self._get_session(no_load=must_create)
        now = time.time()
        try:
            last_db_sync = float(session_data.get("_db_sync_ts") or 0)
        except (TypeError, ValueError):
            last_db_sync = 0.0

        if getattr(self, "_force_db_sync", False) or (now - last_db_sync) >= _DB_SYNC_INTERVAL_SECONDS:
            session_data["_db_sync_ts"] = now
            self._force_db_sync = False
            return super().save(must_create=False)

        self._cache.set(self.cache_key, session_data, self.get_expiry_age())
