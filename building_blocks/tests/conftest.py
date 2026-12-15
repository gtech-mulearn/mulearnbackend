"""Fixtures shared by the building_blocks tests."""

import socket
import threading

import pytest


@pytest.fixture
def silent_broker():
    """A broker URL whose server accepts connections and never answers, as a hung Redis does."""
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(0.2)
    held, closing = [], threading.Event()

    def accept():
        while not closing.is_set():
            try:
                held.append(server.accept()[0])
            except TimeoutError:
                continue
            except OSError:
                return

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield f"redis://127.0.0.1:{server.getsockname()[1]}/0"
    closing.set()
    thread.join(2)
    for connection in held:
        connection.close()
    server.close()
