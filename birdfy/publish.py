from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import os
import tempfile
import time
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from birdfy.dashboard import render_dashboard_html
from birdfy.http_pool import HTTPPool
from birdfy.store import BirdfyStore

DEFAULT_RETENTION_DAYS = 90
DEFAULT_HTTP_TIMEOUT_SECONDS = 60
DEFAULT_RETRY_ATTEMPTS = 2
RETRY_BACKOFF_BASE_SECONDS = 0.5
S3_NS = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _file_md5_hex(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _load_verified_media(path: Path) -> dict[str, list[int | str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_verified_media(path: Path, verified: dict[str, list[int | str]]) -> None:
    try:
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            temp_path = Path(tmp) / path.name
            temp_path.write_text(json.dumps(verified), encoding="utf-8")
            temp_path.replace(path)
    except OSError:
        # The cache is optional, including when the archive runs out of space.
        pass


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _content_type_for_key(key: str) -> str:
    if key.endswith(".html"):
        return "text/html; charset=utf-8"
    if key.endswith(".mp4"):
        return "video/mp4"
    if key.endswith(".jpg") or key.endswith(".jpeg"):
        return "image/jpeg"
    if key.endswith(".png"):
        return "image/png"
    if key.endswith(".webp"):
        return "image/webp"
    guessed, _ = mimetypes.guess_type(key)
    return guessed or "application/octet-stream"


def load_r2_config(config_path: str | Path) -> dict[str, Any]:
    path = Path(config_path)
    cfg: dict[str, Any] = {}
    if path.exists():
        cfg = json.loads(path.read_text(encoding="utf-8"))

    endpoint = os.environ.get("BIRDFY_R2_ENDPOINT") or cfg.get("endpoint")
    bucket = os.environ.get("BIRDFY_R2_BUCKET") or cfg.get("bucket")
    access_key_id = os.environ.get("BIRDFY_R2_ACCESS_KEY_ID") or cfg.get("access_key_id")
    secret_access_key = os.environ.get("BIRDFY_R2_SECRET_ACCESS_KEY") or cfg.get("secret_access_key")

    missing = [
        name
        for name, val in (
            ("endpoint", endpoint),
            ("bucket", bucket),
            ("access_key_id", access_key_id),
            ("secret_access_key", secret_access_key),
        )
        if not val
    ]
    if missing:
        raise ValueError(
            f"Missing R2 config fields ({', '.join(missing)}). "
            f"Configure {path} or set BIRDFY_R2_* environment variables."
        )

    return {
        "endpoint": str(endpoint).rstrip("/"),
        "bucket": str(bucket),
        "access_key_id": str(access_key_id),
        "secret_access_key": str(secret_access_key),
        "retention_days": int(cfg.get("retention_days", DEFAULT_RETENTION_DAYS)),
        "lang": str(cfg.get("lang") or "fr"),
        "public_url": cfg.get("public_url"),
    }


class R2Client:
    """Minimal zero-dependency S3 SigV4 client for Cloudflare R2."""

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = "auto",
        timeout: int = DEFAULT_HTTP_TIMEOUT_SECONDS,
        sleeper: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.bucket = bucket
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.region = region
        self.timeout = timeout
        self.sleeper = sleeper
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        parsed = urllib.parse.urlparse(self.endpoint)
        self.host = parsed.netloc
        self._http = HTTPPool()

    def close(self) -> None:
        self._http.close()

    def _signed_headers(
        self,
        method: str,
        canonical_uri: str,
        query_params: list[tuple[str, str]],
        payload_hash: str,
        extra_headers: dict[str, str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, str]:
        dt = now or self.now_fn()
        amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = dt.strftime("%Y%m%d")

        headers: dict[str, str] = {
            "host": self.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if extra_headers:
            for k, v in extra_headers.items():
                headers[k.lower()] = v.strip()

        sorted_header_keys = sorted(headers.keys())
        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted_header_keys)
        signed_headers = ";".join(sorted_header_keys)

        canonical_query = "&".join(
            f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
            for k, v in sorted(query_params)
        )
        canonical_request = "\n".join(
            [method, canonical_uri, canonical_query, canonical_headers, signed_headers, payload_hash]
        )

        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            ["AWS4-HMAC-SHA256", amz_date, credential_scope, _sha256_hex(canonical_request.encode("utf-8"))]
        )

        k_date = _hmac_sha256(f"AWS4{self.secret_access_key}".encode("utf-8"), date_stamp)
        k_region = _hmac_sha256(k_date, self.region)
        k_service = _hmac_sha256(k_region, "s3")
        k_signing = _hmac_sha256(k_service, "aws4_request")
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        auth_header = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

        out_headers = {
            "Host": self.host,
            "X-Amz-Content-Sha256": payload_hash,
            "X-Amz-Date": amz_date,
            "Authorization": auth_header,
        }
        if extra_headers:
            out_headers.update(extra_headers)
        return out_headers

    def _request(
        self,
        method: str,
        key: str = "",
        query_params: list[tuple[str, str]] | None = None,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
        retries: int = DEFAULT_RETRY_ATTEMPTS,
    ) -> bytes:
        params = query_params or []
        encoded_bucket = urllib.parse.quote(self.bucket, safe="-_.~")
        if key:
            encoded_key = urllib.parse.quote(key.lstrip("/"), safe="/-_.~")
            canonical_uri = f"/{encoded_bucket}/{encoded_key}"
        else:
            canonical_uri = f"/{encoded_bucket}"

        query_str = "&".join(
            f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
            for k, v in sorted(params)
        )
        url = f"{self.endpoint}{canonical_uri}"
        if query_str:
            url = f"{url}?{query_str}"

        payload_hash = _sha256_hex(body)
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            headers = self._signed_headers(method, canonical_uri, params, payload_hash, extra_headers=extra_headers)
            try:
                return self._http.request(
                    method,
                    url,
                    headers=headers,
                    body=body if method in ("PUT", "POST") else None,
                    timeout=self.timeout,
                    max_redirects=0,
                )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
                if exc.code >= 500 and attempt < retries:
                    self.sleeper(RETRY_BACKOFF_BASE_SECONDS * (attempt + 1))
                    last_exc = exc
                    continue
                raise RuntimeError(f"R2 {method} {key or '/'} failed ({exc.code}): {err_body}") from exc
            except urllib.error.URLError as exc:
                if attempt < retries:
                    self.sleeper(RETRY_BACKOFF_BASE_SECONDS * (attempt + 1))
                    last_exc = exc
                    continue
                raise RuntimeError(f"R2 {method} {key or '/'} network error: {exc}") from exc
        raise RuntimeError(f"R2 {method} {key or '/'} failed: {last_exc}")

    def list_objects(self) -> dict[str, dict[str, Any]]:
        objects: dict[str, dict[str, Any]] = {}
        continuation: str | None = None
        while True:
            params: list[tuple[str, str]] = [("list-type", "2")]
            if continuation:
                params.append(("continuation-token", continuation))
            raw = self._request("GET", query_params=params)
            root = ET.fromstring(raw)
            for item in root.findall("s3:Contents", S3_NS):
                key_el = item.find("s3:Key", S3_NS)
                size_el = item.find("s3:Size", S3_NS)
                etag_el = item.find("s3:ETag", S3_NS)
                if key_el is None or not key_el.text:
                    continue
                objects[key_el.text] = {
                    "size": int(size_el.text) if size_el is not None and size_el.text else 0,
                    "etag": (etag_el.text or "").strip('"') if etag_el is not None else "",
                }
            truncated_el = root.find("s3:IsTruncated", S3_NS)
            next_el = root.find("s3:NextContinuationToken", S3_NS)
            if truncated_el is not None and truncated_el.text == "true" and next_el is not None and next_el.text:
                continuation = next_el.text
            else:
                break
        return objects

    def put_bytes(self, key: str, data: bytes, content_type: str | None = None, cache_control: str | None = None) -> None:
        headers = {"Content-Type": content_type or _content_type_for_key(key)}
        if cache_control:
            headers["Cache-Control"] = cache_control
        self._request("PUT", key=key, body=data, extra_headers=headers)

    def put_file(self, key: str, path: Path, cache_control: str | None = None) -> None:
        self.put_bytes(key, path.read_bytes(), content_type=_content_type_for_key(key), cache_control=cache_control)

    def delete_object(self, key: str) -> None:
        self._request("DELETE", key=key)

    def delete_objects(self, keys: list[str], batch_size: int = 1000) -> None:
        if not keys:
            return
        for i in range(0, len(keys), batch_size):
            batch = keys[i : i + batch_size]
            root = ET.Element("Delete")
            quiet = ET.SubElement(root, "Quiet")
            quiet.text = "true"
            for key in batch:
                obj_el = ET.SubElement(root, "Object")
                key_el = ET.SubElement(obj_el, "Key")
                key_el.text = key
            body = ET.tostring(root, encoding="utf-8", xml_declaration=True).replace(b"\r", b"&#13;")
            content_md5 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
            raw = self._request(
                "POST",
                query_params=[("delete", "")],
                body=body,
                extra_headers={
                    "Content-Type": "application/xml",
                    "Content-MD5": content_md5,
                },
            )
            if raw:
                resp_root = ET.fromstring(raw)
                errors = resp_root.findall("s3:Error", S3_NS) + resp_root.findall("Error")
                if errors:
                    first = errors[0]
                    err_key = first.findtext("s3:Key", default="", namespaces=S3_NS) or first.findtext("Key") or ""
                    err_msg = (
                        first.findtext("s3:Message", default="", namespaces=S3_NS)
                        or first.findtext("Message")
                        or "unknown error"
                    )
                    raise RuntimeError(f"R2 batch delete failed for {len(errors)} key(s) (e.g. {err_key}): {err_msg}")


def _safe_relative_media_key(path_str: str | None, out_dir: Path) -> tuple[str, Path] | None:
    if not path_str:
        return None
    candidate = Path(path_str)
    if not candidate.is_file():
        return None

    rel: str | None = None
    raw_rel = Path(os.path.relpath(candidate, out_dir)).as_posix()
    if not raw_rel.startswith("..") and "/../" not in raw_rel:
        rel = raw_rel
    else:
        try:
            rel = candidate.resolve().relative_to(out_dir.resolve()).as_posix()
        except ValueError:
            return None

    if not (rel.startswith("thumbs/") or rel.startswith("media/")):
        return None
    return rel, candidate


def build_publish_bundle(
    store: BirdfyStore,
    out_dir: str | Path,
    lang: str = "fr",
    retention_days: int = DEFAULT_RETENTION_DAYS,
    today: date | None = None,
    stats: dict[str, Any] | None = None,
) -> tuple[bytes, dict[str, Path], int]:
    """Build published Carnet HTML bytes and exact allowlisted media map for the retention window."""
    out_path = Path(out_dir)
    cutoff: str | None = None
    if retention_days and retention_days > 0:
        ref_day = today or date.today()
        cutoff = (ref_day - timedelta(days=retention_days)).isoformat()

    stats = store.summary_stats(lang=lang) if stats is None else stats
    visits = store.dashboard_visits(lang=lang, since_date=cutoff)
    if cutoff is not None:
        stats = {
            **stats,
            "gallery": [g for g in stats.get("gallery", []) if (g.get("local_date") or "") >= cutoff],
        }

    media_files: dict[str, Path] = {}
    url_cache: dict[str, str | None] = {}
    resolved_cache: dict[str, tuple[str, Path] | None] = {}
    referenced_media_count = 0

    def _collect(path_str: str | None) -> None:
        nonlocal referenced_media_count
        if not path_str:
            return
        referenced_media_count += 1
        if path_str not in resolved_cache:
            resolved = _safe_relative_media_key(path_str, out_path)
            resolved_cache[path_str] = resolved
            if resolved:
                url_cache[path_str] = urllib.parse.quote(resolved[0])
        resolved = resolved_cache[path_str]
        if resolved:
            media_files[resolved[0]] = resolved[1]

    for visit in visits:
        for field in ("thumb_path", "pic_path", "video_path"):
            _collect(visit.get(field))

    for item in stats.get("gallery", []):
        for field in ("thumb_path", "local_pic_path", "local_video_path"):
            _collect(item.get(field))

    html_bytes = render_dashboard_html(
        stats,
        out_path,
        lang=lang,
        visits=visits,
        media_url_cache=url_cache,
    ).encode("utf-8")

    return html_bytes, media_files, referenced_media_count


def publish_to_r2(
    store: BirdfyStore,
    out_dir: str | Path,
    r2_client: R2Client,
    lang: str = "fr",
    retention_days: int = DEFAULT_RETENTION_DAYS,
    dry_run: bool = False,
    max_workers: int = 6,
    today: date | None = None,
    stats: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Incrementally sync allowlisted dashboard HTML and media to R2 and prune expired remote files."""
    html_bytes, media_files, referenced_media_count = build_publish_bundle(
        store,
        out_dir=out_dir,
        lang=lang,
        retention_days=retention_days,
        today=today,
        stats=stats,
    )
    remote = r2_client.list_objects()
    managed_remote_media = {k for k in remote if k.startswith(("thumbs/", "media/"))}
    total_archive_events = store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    if (total_archive_events == 0 or (not media_files and referenced_media_count > 0)) and (
        managed_remote_media or "index.html" in remote
    ):
        raise RuntimeError(
            "Refusing to overwrite a populated R2 bucket from an empty archive or missing local media directory."
        )

    cache_path = Path(out_dir) / ".birdfy-verified-media.json"
    cached = _load_verified_media(cache_path)
    verified: dict[str, list[int | str]] = {}
    to_upload: list[tuple[str, Path]] = []
    skipped = 0
    for key, local_path in sorted(media_files.items()):
        stat = local_path.stat()
        existing = remote.get(key)
        if existing and existing["size"] == stat.st_size:
            remote_etag = existing.get("etag", "")
            if not remote_etag or "-" in remote_etag:
                skipped += 1
                continue
            # Atomic replacements can preserve both the size and modification time.
            fingerprint: list[int | str] = [
                stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, remote_etag,
            ]
            if cached.get(key) == fingerprint or remote_etag == _file_md5_hex(local_path):
                verified[key] = fingerprint
                skipped += 1
                continue
        to_upload.append((key, local_path))

    html_etag = _md5_hex(html_bytes)
    existing_html = remote.get("index.html")
    upload_html = not (existing_html and existing_html["size"] == len(html_bytes) and existing_html.get("etag") == html_etag)

    desired_keys = set(media_files.keys()) | {"index.html"}
    to_delete = sorted(k for k in managed_remote_media if k not in desired_keys)
    retained_unmanaged = len(remote.keys() - managed_remote_media - {"index.html"})
    total_remote_after = len(desired_keys) + retained_unmanaged

    if dry_run:
        return {
            "media_uploaded": len(to_upload),
            "media_skipped": skipped,
            "html_uploaded": 1 if upload_html else 0,
            "deleted": len(to_delete),
            "total_remote_after": total_remote_after,
        }

    if to_upload:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(r2_client.put_file, key, local_path, "private, max-age=86400"): key
                for key, local_path in to_upload
            }
            for fut in as_completed(futures):
                fut.result()

    if upload_html:
        r2_client.put_bytes("index.html", html_bytes, content_type="text/html; charset=utf-8", cache_control="private, no-cache")

    if to_delete:
        r2_client.delete_objects(to_delete)

    if verified != cached:
        _save_verified_media(cache_path, verified)

    return {
        "media_uploaded": len(to_upload),
        "media_skipped": skipped,
        "html_uploaded": 1 if upload_html else 0,
        "deleted": len(to_delete),
        "total_remote_after": total_remote_after,
    }
