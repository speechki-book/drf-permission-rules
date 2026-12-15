from functools import lru_cache

import redis
from redis.backoff import ConstantBackoff, NoBackoff
from redis.exceptions import AuthenticationError, AuthorizationError
from redis.retry import Retry

from permission_rules.app_settings import PERMISSION_RULES_SETTINGS

HOST = PERMISSION_RULES_SETTINGS["redis"]["host"]
PORT = PERMISSION_RULES_SETTINGS["redis"]["port"]
DB = PERMISSION_RULES_SETTINGS["redis"]["db"]
PASSWORD = PERMISSION_RULES_SETTINGS["redis"]["password"]
SSL = PERMISSION_RULES_SETTINGS["redis"].get("ssl", False)

# Safe defaults, each overridable via PERMISSION_RULES_SETTINGS["redis"]. Managed Redis (e.g. Azure) closes idle or
# recycled TCP connections, so ping idle ones, keep TCP alive and bound the connect time.
DEFAULT_HEALTH_CHECK_INTERVAL = 30
DEFAULT_SOCKET_KEEPALIVE = True
DEFAULT_SOCKET_CONNECT_TIMEOUT = 5
DEFAULT_CONNECT_RETRIES = 2
DEFAULT_CONNECT_RETRY_DELAY = 0.2

# Only transient failures are retried; a rejected password will not get better with a retry.
NON_RETRYABLE_ERRORS = (AuthenticationError, AuthorizationError)


def _fail_connect(connection, error):
    connection.disconnect()  # close only the broken socket; the next attempt gets a new one
    if isinstance(error, NON_RETRYABLE_ERRORS):
        raise error


class _ConnectRetryMixin:
    """Retry the whole connect + AUTH/HELLO/SELECT handshake on a fresh socket.

    redis-py's own retry is not usable for this: in 5.x it wraps only the socket connect (not AUTH), and in 8.x it
    is the same policy as for commands. The pool uses a separate zero-retry policy, so commands are never replayed.
    """

    connect_retry = Retry(ConstantBackoff(DEFAULT_CONNECT_RETRY_DELAY), DEFAULT_CONNECT_RETRIES)

    def connect(self):
        if self._sock:
            return
        self.connect_retry.call_with_retry(
            lambda: super(_ConnectRetryMixin, self).connect(),
            lambda error: _fail_connect(self, error),
        )


class _RetryingConnection(_ConnectRetryMixin, redis.Connection):
    pass


class _RetryingSSLConnection(_ConnectRetryMixin, redis.SSLConnection):
    pass


def create_redis_connect():
    """Build a new client with its own connection pool (the caller closes it)."""
    config = PERMISSION_RULES_SETTINGS["redis"]
    retries = config.get("connect_retries", DEFAULT_CONNECT_RETRIES)
    if retries < 0:
        raise ValueError("connect_retries must be non-negative")

    retry = Retry(
        ConstantBackoff(config.get("connect_retry_delay", DEFAULT_CONNECT_RETRY_DELAY)),
        retries,
    )
    # A subclass per client so that the retry policy is not shared through the class attribute.
    connection_class = _RetryingSSLConnection if SSL else _RetryingConnection
    connection_class = type(connection_class.__name__, (connection_class,), {"connect_retry": retry})
    kwargs = {
        "host": HOST,
        "port": PORT,
        "db": DB,
        "password": PASSWORD,
        "health_check_interval": config.get("health_check_interval", DEFAULT_HEALTH_CHECK_INTERVAL),
        "socket_keepalive": config.get("socket_keepalive", DEFAULT_SOCKET_KEEPALIVE),
        "socket_connect_timeout": config.get("socket_connect_timeout", DEFAULT_SOCKET_CONNECT_TIMEOUT),
    }
    if "socket_timeout" in config:
        kwargs["socket_timeout"] = config["socket_timeout"]
    pool = redis.ConnectionPool(connection_class=connection_class, retry=Retry(NoBackoff(), 0), **kwargs)
    return redis.Redis.from_pool(pool)


@lru_cache(maxsize=1)
def get_redis_connect():
    # One client (connection pool) per process instead of a new connection per call. redis-py pools are
    # thread-safe and reset their connections after fork, so this is safe for prefork workers.
    return create_redis_connect()


__all__ = ["create_redis_connect", "get_redis_connect"]
