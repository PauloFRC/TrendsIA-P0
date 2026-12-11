"""Fixtures that expose the stub LLM server."""

import socket
import sys
from collections.abc import Iterator

import pytest

from stub_server import StubServer


@pytest.fixture
def stub_server() -> Iterator[StubServer]:
    """A running stub on a free loopback port."""
    stub = StubServer()
    stub.start()
    try:
        yield stub
    finally:
        stub.shutdown()
        stub.server_close()
        stub.join()


@pytest.fixture
def refused_url() -> Iterator[str]:
    """A loopback URL whose port is bound but never listens."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        yield f"http://127.0.0.1:{port}/v1"


@pytest.fixture
def blackhole_url() -> Iterator[str]:
    """A loopback URL whose accept queue is full.

    Linux drops the SYN of a connection whose accept queue is full, which is what
    makes a client-side connect timeout observable. Other kernels answer instead.
    """
    if sys.platform != "linux":
        pytest.skip("the full accept queue only drops SYNs on Linux")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = int(listener.getsockname()[1])
        dummies: list[socket.socket] = []
        try:
            for index in range(8):
                dummy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                dummy.settimeout(0.2)
                try:
                    dummy.connect(("127.0.0.1", port))
                except TimeoutError:
                    dummy.close()
                    if index == 0:
                        pytest.fail("the first dummy timed out, so the queue was never full")
                    break
                except OSError:
                    dummy.close()
                    pytest.fail(
                        "connect to a full accept queue failed instead of hanging; "
                        "check net.ipv4.tcp_abort_on_overflow"
                    )
                dummies.append(dummy)
            else:
                pytest.fail("the loopback accept queue did not fill; connect timeout cannot fire")
            yield f"http://127.0.0.1:{port}/v1"
        finally:
            for dummy in dummies:
                dummy.close()
