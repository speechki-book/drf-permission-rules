import socketserver
import threading

import pytest
import redis
from redis.exceptions import AuthenticationError, ConnectionError

from permission_rules import connect
from permission_rules.utils import clear_cache


PREFIX = b"test_permissions:"


def _scan_response(cursor, *keys):
    cursor = str(cursor).encode()
    result = b"*2\r\n$%d\r\n%s\r\n*%d\r\n" % (len(cursor), cursor, len(keys))
    return result + b"".join(b"$%d\r\n%s\r\n" % (len(key), key) for key in keys)


def _is_auth(args):
    return args[0] == b"AUTH" or args[:3] == (b"HELLO", b"3", b"AUTH")


class RedisRequestHandler(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            args = []
            for _ in range(int(line[1:])):
                size = int(self.rfile.readline()[1:])
                args.append(self.rfile.read(size))
                self.rfile.read(2)  # CRLF
            args = tuple(args)
            self.server.requests.append((self.client_address, args))
            response = self.server.respond(args)
            if response is None:
                return  # Close this TCP connection without replying to the command.
            self.wfile.write(response)


def _reply(args):
    if args[0] == b"HELLO":
        return b"%1\r\n+proto\r\n:3\r\n"
    if args[0] == b"PING":
        return b"+PONG\r\n"
    if args[0] == b"SCAN":
        return _scan_response(0)
    return b"+OK\r\n"  # AUTH and the optional CLIENT handshake commands.


@pytest.fixture
def redis_server(monkeypatch):
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), RedisRequestHandler) as server:
        server.daemon_threads = True
        server.requests = []
        server.respond = _reply
        monkeypatch.setattr(connect, "PORT", server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            connect.get_redis_connect().close()
            connect.get_redis_connect.cache_clear()
            server.shutdown()
            thread.join()


def test_clear_cache_recovers_from_disconnect_during_auth(redis_server):
    def respond(args):
        if _is_auth(args) and sum(_is_auth(cmd) for _, cmd in redis_server.requests) == 1:
            return None
        return _reply(args)

    redis_server.respond = respond
    client = connect.get_redis_connect()

    assert clear_cache() is True
    assert client.ping() is True

    first, second = [address for address, args in redis_server.requests if _is_auth(args)]
    assert first != second
    scans = [address for address, args in redis_server.requests if args[0] == b"SCAN"]
    assert scans == [second]
    # Success came from reconnecting the cached client, not from the SCAN/DELETE fallback.
    assert redis_server.requests[-1] == (second, (b"PING",))


@pytest.mark.parametrize("command", [b"SCAN", b"DEL"])
def test_clear_cache_restarts_scan_on_fresh_connection(redis_server, command):
    first_key, second_key = PREFIX + b"1", PREFIX + b"2"
    dropped = False
    keys = {first_key, second_key, b"other:1"}

    def respond(args):
        nonlocal dropped
        if args[0] == b"SCAN":
            if dropped and args[1] == b"0":
                return _scan_response(0, *(key for key in keys if key.startswith(PREFIX)))
            if args[1] == b"0":
                return _scan_response(7, first_key)
            if command == b"SCAN" and not dropped:
                dropped = True
                return None
            return _scan_response(0, second_key)
        if args[0] == b"DEL":
            keys.difference_update(args[1:])
            if command == b"DEL" and args[1:] == (second_key,) and not dropped:
                dropped = True
                return None  # DELETE took effect, but its reply was lost.
            return b":1\r\n"
        return _reply(args)

    redis_server.respond = respond
    client = connect.get_redis_connect()

    assert clear_cache(chunk_size=17) is True
    assert client.ping() is True

    scans = [(address, args) for address, args in redis_server.requests if args[0] == b"SCAN"]
    assert len(scans) == 3
    first, second, third = scans
    assert first[0] == second[0] != third[0]
    assert [args[1:] for _, args in scans] == [
        (cursor, b"MATCH", PREFIX + b"*", b"COUNT", b"17") for cursor in (b"0", b"7", b"0")
    ]
    assert redis_server.requests[-1][0] not in (first[0], third[0])
    assert keys == {b"other:1"}


def test_clear_cache_propagates_second_disconnect(redis_server):
    redis_server.respond = lambda args: None if args[0] == b"SCAN" else _reply(args)

    with pytest.raises(ConnectionError, match="Connection closed by server"):
        clear_cache()

    scans = [address for address, args in redis_server.requests if args[0] == b"SCAN"]
    assert len(scans) == 2
    first, second = scans
    assert first != second


def test_clear_cache_does_not_retry_bad_credentials(redis_server):
    def respond(args):
        return b"-WRONGPASS invalid username-password pair\r\n" if _is_auth(args) else _reply(args)

    redis_server.respond = respond

    with pytest.raises(AuthenticationError, match="invalid username-password pair"):
        clear_cache()

    assert sum(_is_auth(args) for _, args in redis_server.requests) == 1


def test_command_is_not_replayed(redis_server):
    redis_server.respond = lambda args: None if args[0] == b"SET" else _reply(args)

    with pytest.raises(ConnectionError, match="Connection closed by server"):
        connect.get_redis_connect().set(PREFIX + b"1", b"value")

    assert sum(args[0] == b"SET" for _, args in redis_server.requests) == 1


def test_connect_timeout_does_not_change_command_timeout(monkeypatch):
    config = connect.PERMISSION_RULES_SETTINGS["redis"]
    monkeypatch.setitem(config, "socket_timeout", 0.01)
    monkeypatch.setitem(config, "socket_connect_timeout", 1.25)

    with redis.Redis() as default_client, connect.create_redis_connect() as client:
        default_connection = default_client.connection_pool.make_connection()
        connection = client.connection_pool.make_connection()

        assert connection.socket_connect_timeout == 1.25
        assert connection.socket_timeout == default_connection.socket_timeout


def test_negative_connect_retries_are_rejected(monkeypatch):
    monkeypatch.setitem(connect.PERMISSION_RULES_SETTINGS["redis"], "connect_retries", -1)

    with pytest.raises(ValueError, match="connect_retries must be non-negative"):
        connect.create_redis_connect()


def test_zero_connect_retries_disables_handshake_retry(redis_server, monkeypatch):
    monkeypatch.setitem(connect.PERMISSION_RULES_SETTINGS["redis"], "connect_retries", 0)
    redis_server.respond = lambda args: None if _is_auth(args) else _reply(args)

    with pytest.raises(ConnectionError, match="Connection closed by server"):
        connect.get_redis_connect().ping()

    assert sum(_is_auth(args) for _, args in redis_server.requests) == 1
