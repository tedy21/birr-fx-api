"""A small RESP client for the single atomic Redis command used by rate limits."""

import socket
import ssl
from urllib.parse import unquote, urlsplit


class RedisUnavailable(Exception):
    """Redis could not be reached or returned an error."""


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


def increment_minute_counter(redis_url: str, key: str) -> tuple[int, int]:
    """Atomically increment a fixed 60 second window and return count and TTL."""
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
                script = (
                    "local n=redis.call('INCR',KEYS[1]); "
                    "if n==1 then redis.call('EXPIRE',KEYS[1],60) end; "
                    "return {n,redis.call('TTL',KEYS[1])}"
                )
                result = _command(stream, "EVAL", script, "1", key)
        return int(result[0]), max(1, int(result[1]))
    except (OSError, ValueError, TypeError, IndexError) as error:
        raise RedisUnavailable("Redis request failed") from error


def _command(stream, *parts: str):
    stream.write(_encode_command(*parts))
    stream.flush()
    return _read_response(stream)
