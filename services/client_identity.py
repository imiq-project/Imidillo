"""
Who a request counts against in the rate limiter.

The limiter used the direct peer address. Behind the dashboard gateway or a
reverse proxy that address is the PROXY's, so every user shared one bucket.
Kept free of FastAPI so the rules can be tested on their own
(tests/test_client_identity.py).
"""

from __future__ import annotations

import ipaddress
from typing import Mapping, Optional


def is_proxy_address(host: str) -> bool:
    """Loopback or private address: the peer is a reverse proxy / gateway in
    front of the app (the dashboard gateway, the container network), not a
    browser."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def rate_limit_key(peer: Optional[str], headers: Mapping[str, str],
                   session_id: Optional[str] = None) -> str:
    """The bucket a request belongs to.

      * a public peer            -> that address;
      * a proxy peer             -> the client address the proxy forwarded
        (X-Forwarded-For / X-Real-IP). The header is only believed when the
        peer is a proxy, and it is read from the right — the first address
        that is not itself a proxy — so a client cannot pick its own bucket
        by sending a forged header;
      * a proxy that forwards no -> "<proxy>|<session>": one bucket per
        client address              conversation, so users still don't
                                    throttle each other.

    `headers` is any case-insensitive mapping (Starlette's Headers) or a dict
    with lower-case keys.
    """
    peer = peer or "unknown"
    if not is_proxy_address(peer):
        return peer
    forwarded = [p.strip() for p in (headers.get("x-forwarded-for") or "").split(",") if p.strip()]
    real_ip = (headers.get("x-real-ip") or "").strip()
    if real_ip:
        forwarded.append(real_ip)
    valid = []
    for part in forwarded:
        try:
            ipaddress.ip_address(part)
            valid.append(part)
        except ValueError:
            continue
    for part in reversed(valid):
        if not is_proxy_address(part):
            return part
    if valid:
        return valid[0]          # an all-private chain: a LAN client
    if session_id:
        return f"{peer}|{session_id}"
    return peer
