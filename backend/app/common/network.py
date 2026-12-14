"""Resolve loopback relay outages separately from remote proxy configuration."""
from __future__ import annotations

import os
import socket
import urllib.request
from urllib.parse import urlsplit


def local_proxy_address(proxy):
    """Return a socket address only for a configured local HTTP relay."""
    if not proxy:
        return None
    try:
        url = urlsplit(proxy)
        if url.scheme in ('http', 'https') and url.hostname in ('localhost', '127.0.0.1', '::1'):
            return url.hostname, url.port or (443 if url.scheme == 'https' else 80)
    except ValueError:
        pass
    return None


def collection_environment() -> dict:
    """Re-evaluate the relay for each new collection without changing server settings."""
    env = os.environ.copy()
    routes = urllib.request.getproxies()
    servers = {value for key, value in routes.items() if key in ('all', 'https', 'http') and value}
    if len(servers) == 1:
        address = local_proxy_address(servers.pop())
        if address:
            try:
                with socket.create_connection(address, timeout=0.5):
                    pass
            except OSError:
                env['NO_PROXY'] = env['no_proxy'] = '*'
    return env
