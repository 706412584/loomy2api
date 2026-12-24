"""Thin HTTP helpers (stdlib only) with explicit proxy support.

``urllib`` reads ``http_proxy`` / ``https_proxy`` implicitly, which is usually
the opposite of what you want here: the upstreams are domestic Chinese
endpoints, so the default is *direct* and a proxy must be configured on
purpose.
"""

from __future__ import annotations

import base64
import json
import ssl
from http.client import HTTPConnection, HTTPSConnection
from typing import Dict, Optional, Tuple
from urllib.parse import unquote, urlparse

__all__ = ["request", "open_stream", "HttpResult"]

HttpResult = Tuple[int, Dict[str, str], bytes]


def _split(url: str):
    u = urlparse(url)
    if u.scheme not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme: {url}")
    return u


def proxy_auth_headers(proxy: str) -> Dict[str, str]:
    """``Proxy-Authorization`` for ``http://user:pass@host:port`` proxies."""
    p = _split(proxy)
    if not (p.username or p.password):
        return {}
    cred = f"{unquote(p.username or '')}:{unquote(p.password or '')}"
    token = base64.b64encode(cred.encode("utf-8")).decode("ascii")
    return {"Proxy-Authorization": f"Basic {token}"}


def _connect(url: str, timeout: float, proxy: str = "") -> HTTPConnection:
    """Open a connection, honouring ``proxy`` (``http://host:port``)."""
    u = _split(url)
    if proxy:
        p = _split(proxy)
        headers = {"Proxy-Connection": "keep-alive", **proxy_auth_headers(proxy)}
        if u.scheme == "https":
            # CONNECT tunnel: the socket must go to the *proxy*; http.client
            # then sends CONNECT to _tunnel_host and wraps TLS with the
            # target's hostname.  (Connecting to the target and tunnelling to
            # it — the old shape — skipped the proxy entirely and the target
            # answered the CONNECT with 400.)
            conn = HTTPSConnection(p.hostname, p.port or 80, timeout=timeout,
                                   context=ssl.create_default_context())
            conn.set_tunnel(u.hostname, u.port or 443, headers=headers)
            return conn
        conn = HTTPConnection(p.hostname, p.port or 80, timeout=timeout)
        # remember the proxy so the request line can carry the absolute URI
        conn._loomy_proxy_headers = headers          # type: ignore[attr-defined]
        return conn
    if u.scheme == "https":
        return HTTPSConnection(u.hostname, u.port or 443, timeout=timeout,
                               context=ssl.create_default_context())
    return HTTPConnection(u.hostname, u.port or 80, timeout=timeout)


def _request_target(url: str, conn: HTTPConnection) -> str:
    """Path for a direct/tunnelled request, absolute URI for a plain-http proxy."""
    if getattr(conn, "_loomy_proxy_headers", None):
        u = _split(url)
        return f"{u.scheme}://{u.netloc}{_path_with_query(url)}"
    return _path_with_query(url)


def _merged_headers(headers: Optional[dict], conn: HTTPConnection) -> dict:
    out = dict(headers or {})
    for key, value in (getattr(conn, "_loomy_proxy_headers", None) or {}).items():
        if key.lower() != "proxy-connection":
            out.setdefault(key, value)
    return out


def _path_with_query(url: str) -> str:
    u = _split(url)
    return u.path + (f"?{u.query}" if u.query else "")


def _proxy_scheme_ok(url: str, proxy: str) -> bool:  # pragma: no cover - helper
    return bool(proxy)


def request(url: str, *, method: str = "GET", headers: Optional[dict] = None,
            body: Optional[bytes] = None, timeout: float = 30,
            proxy: str = "") -> HttpResult:
    """Blocking request → ``(status, headers, body)``."""
    conn = _connect(url, timeout, proxy)
    try:
        conn.request(method, _request_target(url, conn), body=body,
                     headers=_merged_headers(headers, conn))
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k: v for k, v in resp.getheaders()}
        return resp.status, hdrs, data
    finally:
        conn.close()


def open_stream(url: str, *, method: str = "POST", headers: Optional[dict] = None,
                body: Optional[bytes] = None, timeout: float = 1200,
                proxy: str = "", first_timeout: Optional[float] = None):
    """Open a connection without consuming the body → ``(conn, response)``.

    ``first_timeout`` bounds the wait for the upstream *response headers*
    (connect + upload + header wait).  Once the headers arrive the socket
    timeout is restored to ``timeout`` for the steady-state stream read, so a
    slow prefill / reasoning model is not cut off after the connection was
    accepted.  The caller owns both objects and must close the connection.
    """
    header_timeout = (float(first_timeout) if first_timeout is not None
                      else float(timeout))
    conn = _connect(url, header_timeout, proxy)
    try:
        conn.request(method, _request_target(url, conn), body=body,
                     headers=_merged_headers(headers, conn))
        resp = conn.getresponse()
    except Exception:
        conn.close()
        raise
    sock = getattr(conn, "sock", None)
    if sock is None:
        raw = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
        sock = raw
    if sock is not None:
        try:
            sock.settimeout(float(timeout))
        except OSError:
            pass
    return conn, resp


def json_body(obj) -> Tuple[bytes, Dict[str, str]]:
    payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return payload, {"Content-Type": "application/json; charset=utf-8",
                     "Content-Length": str(len(payload))}
