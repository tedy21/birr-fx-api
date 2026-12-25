"""A small RESP client for the single atomic Redis command used by rate limits."""

import math
import socket
import ssl
from urllib.parse import unquote, urlsplit

# Redis runs a script as one step, so no other command can run in the middle and a
# counter can never be left without an expiry. PTTL is negative for a counter that
# has none: normally a new one, whose window starts now.
_COUNT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
local ms_left = redis.call('PTTL', KEYS[1])
if ms_left < 0 then
  ms_left = tonumber(ARGV[1])
  redis.call('PEXPIRE', KEYS[1], ms_left)
end
return {count, ms_left}
"""


class RedisUnavailable(Exception):
    """Redis could not be reached or returned an error.

    The message is safe to log: it never includes the address or password.
    """


def _encode_command(*parts: str) -> bytes:
    encoded = [part.encode() for part in parts]
    return b"*%d\r\n%s" % (
        len(encoded),
        b"".join(b"$%d\r\n%s\r\n" % (len(part), part) for part in encoded),
    )


def _read_response(stream):
    prefix = stream.read(1)
    line = stream.readline()
    if not prefix or not line.endswith(b"\r\n"):
        raise RedisUnavailable("incomplete Redis response")
    value = line[:-2]
    if prefix == b"+":
        return value.decode()
    if prefix == b"-":
        raise RedisUnavailable("Redis returned an error")
    if prefix == b":":
        return int(value)
    if prefix == b"$":
        length = int(value)
        if length == -1:
            return None
        data = stream.read(length + 2)
        if len(data) != length + 2 or not data.endswith(b"\r\n"):
            raise RedisUnavailable("incomplete Redis response")
        return data[:-2]
    if prefix == b"*":
        length = int(value)
        return [_read_response(stream) for _ in range(length)]
    raise RedisUnavailable("invalid Redis response")


def increment_window_counter(
    redis_url: str, key: str, window_seconds: int
) -> tuple[int, int]:
    """Count one request in a window that starts with the first one.

    Returns the count and the whole seconds until the window ends, rounded up so
    that waiting that long is always enough.
    """
    parsed = urlsplit(redis_url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise RedisUnavailable("invalid Redis URL")
    try:
        database = int(parsed.path.lstrip("/") or "0")
        with socket.create_connection(
            (parsed.hostname, parsed.port or 6379), timeout=2
        ) as raw:
            connection = (
                ssl.create_default_context().wrap_socket(
                    raw, server_hostname=parsed.hostname
                )
                if parsed.scheme == "rediss"
                else raw
            )
            connection.settimeout(2)
            with connection.makefile("rwb") as stream:
                if parsed.password is not None:
                    username = (
                        unquote(parsed.username) if parsed.username else "default"
                    )
                    _command(stream, "AUTH", username, unquote(parsed.password))
                if database:
                    _command(stream, "SELECT", str(database))
                count, ms_left = _command(
                    stream, "EVAL", _COUNT_SCRIPT, "1", key, str(window_seconds * 1000)
                )
        return int(count), max(1, math.ceil(int(ms_left) / 1000))
    except (OSError, ValueError, TypeError) as error:
        # Only the type: the error's own message can include the address.
        raise RedisUnavailable(
            f"Redis request failed: {type(error).__name__}"
        ) from error


def _command(stream, *parts: str):
    stream.write(_encode_command(*parts))
    stream.flush()
    return _read_response(stream)
