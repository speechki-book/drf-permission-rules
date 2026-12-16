from redis.exceptions import ConnectionError, TimeoutError

from permission_rules.app_settings import PERMISSION_RULES_SETTINGS
from permission_rules.connect import NON_RETRYABLE_ERRORS, create_redis_connect, get_redis_connect


def _delete_namespace(r, prefix: str, chunk_size: int) -> None:
    cursor = 0
    ns_keys = prefix + "*"
    # do/while: SCAN starts at cursor 0 and signals completion by returning cursor 0.
    while True:
        cursor, keys = r.scan(cursor=cursor, match=ns_keys, count=chunk_size)
        if keys:
            r.delete(*keys)
        if cursor == 0:
            break


def clear_cache(chunk_size: int = 100) -> bool:
    if not PERMISSION_RULES_SETTINGS["use_redis"]:
        return False

    prefix = PERMISSION_RULES_SETTINGS["prefix"]
    try:
        _delete_namespace(get_redis_connect(), prefix, chunk_size)
    except NON_RETRYABLE_ERRORS:
        raise
    except (ConnectionError, TimeoutError):
        # The connection dropped mid-way. The cursor belongs to the dead connection's scan, so restart from 0 on a
        # fresh client. Safe to repeat: deleting namespace keys is idempotent. A second failure is propagated.
        with create_redis_connect() as r:
            _delete_namespace(r, prefix, chunk_size)

    return True
