from __future__ import annotations

import http.client
import io
import shutil
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import BinaryIO

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_IDEMPOTENT_METHODS = {"GET", "HEAD", "PUT", "DELETE", "OPTIONS"}
_SENSITIVE_HEADERS = {"authorization", "cookie", "x-nvs-signature", "x-nvs-userid"}
_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    ConnectionResetError,
    BrokenPipeError,
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


class HTTPPool:
    """Thread-local HTTP/1.1 keep-alive connection pool built on Python's stdlib."""

    def __init__(self) -> None:
        self._local = threading.local()
        self._ssl_ctx = ssl.create_default_context()
        self._lock = threading.Lock()
        self._all_conns: set[http.client.HTTPConnection] = set()

    def _conns(self) -> dict[tuple[str, str, int], http.client.HTTPConnection]:
        conns = getattr(self._local, "conns", None)
        if conns is None:
            conns = {}
            self._local.conns = conns
        return conns

    def _open(self, scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
        if scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, port, timeout=timeout, context=self._ssl_ctx
            )
        elif scheme == "http":
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        else:
            raise ValueError(f"Unsupported URL scheme: {scheme}")
        with self._lock:
            self._all_conns.add(conn)
        return conn

    def _drop(self, key: tuple[str, str, int], conn: http.client.HTTPConnection | None) -> None:
        self._conns().pop(key, None)
        if conn is not None:
            with self._lock:
                self._all_conns.discard(conn)
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        self._conns().clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def _use_proxy_fallback(self, scheme: str, host: str) -> bool:
        proxies = urllib.request.getproxies()
        if not (proxies.get(scheme) or proxies.get("all")):
            return False
        return not urllib.request.proxy_bypass(host)

    def _send_once(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[http.client.HTTPResponse, tuple[str, str, int], http.client.HTTPConnection]:
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname or ""
        port = parts.port or (443 if scheme == "https" else 80)
        target = parts.path or "/"
        if parts.query:
            target = f"{target}?{parts.query}"

        req_headers = dict(headers)
        if not any(k.lower() == "connection" for k in req_headers):
            req_headers["Connection"] = "keep-alive"

        key = (scheme, host, port)
        conns = self._conns()
        can_retry = method.upper() in _IDEMPOTENT_METHODS

        for attempt in range(2):
            conn = conns.get(key)
            reused = conn is not None
            if conn is None:
                conn = self._open(scheme, host, port, timeout)
                conns[key] = conn
            else:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
            try:
                conn.request(method, target, body=body, headers=req_headers)
                resp = conn.getresponse()
                return resp, key, conn
            except _STALE_CONN_ERRORS as exc:
                self._drop(key, conn)
                if reused and can_retry and attempt == 0:
                    continue
                raise urllib.error.URLError(exc) from exc
            except (OSError, http.client.HTTPException) as exc:
                self._drop(key, conn)
                raise urllib.error.URLError(exc) from exc

        raise urllib.error.URLError("HTTP connection retry exhausted")

    def _finish_response(
        self,
        resp: http.client.HTTPResponse,
        key: tuple[str, str, int],
        conn: http.client.HTTPConnection,
    ) -> None:
        conn_hdr = (resp.getheader("Connection") or "").lower()
        if resp.will_close or "close" in conn_hdr:
            self._drop(key, conn)

    def _next_redirect(
        self,
        method: str,
        url: str,
        status: int,
        location: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[str, str, dict[str, str], bytes | None] | None:
        next_url = urllib.parse.urljoin(url, location)
        old_parts = urllib.parse.urlsplit(url)
        new_parts = urllib.parse.urlsplit(next_url)
        cross_origin = (old_parts.scheme.lower(), old_parts.netloc) != (new_parts.scheme.lower(), new_parts.netloc)
        next_method = method
        next_body = body
        next_headers = dict(headers)
        if status == 303 or (status in (301, 302) and method not in ("GET", "HEAD")):
            next_method = "GET"
            next_body = None
            next_headers = {k: v for k, v in next_headers.items() if k.lower() not in ("content-type", "content-length")}
        if cross_origin:
            if next_body is not None:
                return None
            next_headers = {
                k: v for k, v in next_headers.items() if k.lower() not in _SENSITIVE_HEADERS and k.lower() != "host"
            }
        return next_method, next_url, next_headers, next_body

    def _proxy_open(self, req: urllib.request.Request, timeout: float, max_redirects: int):
        if max_redirects <= 0:
            return _NO_REDIRECT_OPENER.open(req, timeout=timeout)
        return urllib.request.urlopen(req, timeout=timeout)

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 30.0,
        max_redirects: int = 5,
    ) -> bytes:
        cur_method = method
        cur_url = url
        cur_headers = dict(headers or {})
        cur_body = body

        for redirect_idx in range(max_redirects + 1):
            parts = urllib.parse.urlsplit(cur_url)
            if self._use_proxy_fallback(parts.scheme.lower(), parts.hostname or ""):
                req = urllib.request.Request(cur_url, data=cur_body, headers=cur_headers, method=cur_method)
                with self._proxy_open(req, timeout, max_redirects - redirect_idx) as resp:
                    return resp.read()

            resp, key, conn = self._send_once(cur_method, cur_url, cur_headers, cur_body, timeout)
            try:
                data = resp.read()
            except (OSError, http.client.HTTPException) as exc:
                self._drop(key, conn)
                raise urllib.error.URLError(exc) from exc
            self._finish_response(resp, key, conn)

            if resp.status in _REDIRECT_STATUSES and redirect_idx < max_redirects:
                location = resp.getheader("Location")
                if location:
                    redirected = self._next_redirect(
                        cur_method, cur_url, resp.status, location, cur_headers, cur_body
                    )
                    if redirected is not None:
                        cur_method, cur_url, cur_headers, cur_body = redirected
                        continue

            if resp.status < 200 or resp.status >= 300:
                raise urllib.error.HTTPError(cur_url, resp.status, resp.reason, resp.headers, io.BytesIO(data))
            return data

        raise urllib.error.URLError(f"Too many redirects for {url}")

    def download_to_file(
        self,
        url: str,
        out_file: BinaryIO,
        headers: dict[str, str] | None = None,
        timeout: float = 45.0,
        max_redirects: int = 5,
    ) -> None:
        cur_method = "GET"
        cur_url = url
        cur_headers = dict(headers or {})
        cur_body: bytes | None = None

        for redirect_idx in range(max_redirects + 1):
            parts = urllib.parse.urlsplit(cur_url)
            if self._use_proxy_fallback(parts.scheme.lower(), parts.hostname or ""):
                req = urllib.request.Request(cur_url, headers=cur_headers, method="GET")
                with self._proxy_open(req, timeout, max_redirects - redirect_idx) as resp:
                    shutil.copyfileobj(resp, out_file)
                return

            resp, key, conn = self._send_once(cur_method, cur_url, cur_headers, cur_body, timeout)
            if resp.status in _REDIRECT_STATUSES and redirect_idx < max_redirects:
                location = resp.getheader("Location")
                try:
                    resp.read()
                except Exception:
                    self._drop(key, conn)
                else:
                    self._finish_response(resp, key, conn)
                if location:
                    redirected = self._next_redirect(
                        cur_method, cur_url, resp.status, location, cur_headers, cur_body
                    )
                    if redirected is not None:
                        cur_method, cur_url, cur_headers, cur_body = redirected
                        continue
                raise urllib.error.HTTPError(cur_url, resp.status, resp.reason, resp.headers, io.BytesIO(b""))

            if resp.status < 200 or resp.status >= 300:
                try:
                    err_data = resp.read()
                except Exception:
                    err_data = b""
                    self._drop(key, conn)
                else:
                    self._finish_response(resp, key, conn)
                raise urllib.error.HTTPError(cur_url, resp.status, resp.reason, resp.headers, io.BytesIO(err_data))

            try:
                shutil.copyfileobj(resp, out_file)
            except (OSError, http.client.HTTPException) as exc:
                self._drop(key, conn)
                raise urllib.error.URLError(exc) from exc
            self._finish_response(resp, key, conn)
            return

        raise urllib.error.URLError(f"Too many redirects for {url}")
