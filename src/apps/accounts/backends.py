from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.core.cache import cache

from apps.core.cache import is_test_runtime

UserModel = get_user_model()
_USER_CACHE_TTL_SECONDS = 60


def get_auth_user_cache_key(user_id) -> str:
    return f"ps360:auth_user:{user_id}"


def invalidate_auth_user_cache(user_id) -> None:
    if user_id:
        cache.delete(get_auth_user_cache_key(user_id))


class CachedModelBackend(ModelBackend):
    """
    ModelBackend that preloads related role/org/vendor FKs in a single query
    and caches the authenticated User in Redis outside of test runs.
    """

    def get_user(self, user_id):
        use_cache = not is_test_runtime()
        cache_key = get_auth_user_cache_key(user_id)
        if use_cache:
            cached_user = cache.get(cache_key)
            if cached_user is not None:
                return cached_user if self.user_can_authenticate(cached_user) else None

        try:
            user = (
                UserModel._default_manager.select_related(
                    "role",
                    "organization",
                    "department",
                    "department__organization",
                    "cost_center",
                    "cost_center__department",
                    "cost_center__department__organization",
                    "vendor",
                )
                .get(pk=user_id)
            )
        except UserModel.DoesNotExist:
            return None

        if not self.user_can_authenticate(user):
            return None

        if use_cache:
            cache.set(cache_key, user, _USER_CACHE_TTL_SECONDS)
        return user
