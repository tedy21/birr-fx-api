"""A stand-in network between the app and the real test Redis, which can fail."""

import socket
import threading
import time
from urllib.parse import urlsplit


class RedisProxy:
    """Pass every byte to the real Redis and back, until a test breaks something.

    The app keeps the same address and connection pool all the time, as it would
    during a real outage. Only the Redis behind that address changes.
    """

    def __init__(self, redis_url: str) -> None:
        self._real = urlsplit(redis_url)
        self._flowing = threading.Event()
        self._flowing.set()
        self._lock = threading.Lock()
        self._open: set[socket.socket] = set()
        self._stopping = threading.Event()
        self.reply_delay = 0.0  # Seconds to hold back each reply.
        self.accepted = 0  # Connections accepted so far.
        self._port = 0  # Zero lets the system choose a free port.
        self.start()

    @property
    def url(self) -> str:
        login, at, _ = self._real.netloc.rpartition("@")
        netloc = f"{login}{at}127.0.0.1:{self._port}"
        return self._real._replace(netloc=netloc).geturl()

    @property
    def open_connections(self) -> int:
        with self._lock:
            return len(self._open)

    def start(self) -> None:
        """Accept connections, always on the same port."""
        self._stopping.clear()
        self._listener = socket.create_server(("127.0.0.1", self._port), backlog=200)
        self._listener.settimeout(0.02)
        self._port = self._listener.getsockname()[1]
        self._accepting = threading.Thread(target=self._accept, daemon=True)
        self._accepting.start()

    def stop(self) -> None:
        """Drop every connection and refuse new ones, like a stopped Redis."""
        self._stopping.set()
        self._accepting.join()
        self._listener.close()
        self.drop_connections()

    def drop_connections(self) -> None:
        """Close every open connection, like a restarted Redis."""
        with self._lock:
            connections = list(self._open)
        for connection in connections:
            _shut_down(connection)
        self.wait_until_closed()

    def freeze(self) -> None:
        """Keep accepting, but pass nothing on, like a Redis that hangs."""
        self._flowing.clear()

    def thaw(self) -> None:
        """Pass on everything that was held back, then work normally."""
        self._flowing.set()

    def close(self) -> None:
        self.thaw()
        self.stop()

    def wait_until_closed(self, seconds: float = 2) -> bool:
        """Whether every connection from the app is closed within this time."""
        deadline = time.monotonic() + seconds
        while self.open_connections and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.open_connections == 0

    def _accept(self) -> None:
        while not self._stopping.is_set():
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            with self._lock:
                self.accepted += 1
                self._open.add(client)
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        with client:
            real = (self._real.hostname, self._real.port or 6379)
            with socket.create_connection(real, timeout=5) as redis:
                redis.settimeout(None)
                replies = threading.Thread(
                    target=self._pass_on, args=(redis, client, True), daemon=True
                )
                replies.start()
                self._pass_on(client, redis, False)
                replies.join()
            with self._lock:
                self._open.discard(client)

    def _pass_on(
        self, source: socket.socket, target: socket.socket, are_replies: bool
    ) -> None:
        try:
            while data := source.recv(65536):
                if are_replies and self.reply_delay:
                    time.sleep(self.reply_delay)
                self._flowing.wait()
                target.sendall(data)
        except OSError:
            pass  # One side has gone. Both sockets are closed below.
        _shut_down(source)
        _shut_down(target)


def _shut_down(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # Already closed.
