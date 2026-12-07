"""Home Assistant plumbing for the smoke test.

These tests run against a real Home Assistant (``pytest-homeassistant-custom-
component``), which is the only way to catch the class of bug the offline stubs
cannot: ``hass.async_call_later`` instead of ``async_call_later``, a missing
``async_forward_entry_setups`` platform, an entity that never reaches the state
machine.  They live in their own directory because ``tests/conftest.py``
replaces the whole ``homeassistant`` package with stubs.

Run them with::

    pip install pytest-homeassistant-custom-component
    pytest tests_ha
"""

from __future__ import annotations

import asyncio
import socket as _socket
import sys

import pytest

pytest_plugins = "pytest_homeassistant_custom_component"

if sys.platform == "win32":  # pragma: no cover - only on a Windows dev box
    # Home Assistant assumes a POSIX event loop; the proactor one cannot run
    # here.  ``pytest-socket`` also replaces ``socket.socket``, which breaks the
    # loop's self-pipe on Windows, so build that pair from the real class.
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    _real_socket = _socket.socket

    def _socketpair(*args, **kwargs):
        listener = _real_socket(_socket.AF_INET, _socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = _real_socket(_socket.AF_INET, _socket.SOCK_STREAM)
        client.connect(listener.getsockname())
        # ``accept()`` would wrap the fd through the guarded class again.
        fd, _ = listener._accept()
        server = _real_socket(_socket.AF_INET, _socket.SOCK_STREAM, fileno=fd)
        listener.close()
        return client, server

    _socket.socketpair = _socketpair


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load ``custom_components/robam_roki``."""
    yield


@pytest.fixture(autouse=True)
def allow_local_sockets(socket_enabled):
    """``pytest-socket`` blocks the socketpair Home Assistant itself creates."""
    yield
