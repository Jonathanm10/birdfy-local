from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import struct
import time
import urllib.error
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Iterator

from birdfy.http_pool import HTTPPool

DEFAULT_UCID = "513774810c"
LOCALWEB_BASE = "https://localweb.netvue.co/v1/"
API2_BASE = "https://api2.netvue.co/"
CENTRAL_BASE = "https://centralapi.nvts.co/"
WEB_ORIGIN = "https://my.birdfy.com"

SUPPORTED_SPECIES_LANGS = {
    "cs", "de", "en", "es", "fi", "fr", "hu", "it",
    "ja", "nb", "nl", "pl", "pt", "ru", "sk", "sv", "zh",
}

_XXTEA_DELTA = 0x9E3779B9
_RET_SIGNATURE_INVALID = 73
_RET_TIME_INVALID = 84
_RET_TOKEN_EXPIRED = 113


def _to_uint32_list(data: bytes, include_len: bool) -> list[int]:
    n = len(data)
    count = (n + 3) // 4
    padded = data + b"\x00" * (count * 4 - n)
    vals = list(struct.unpack(f"<{count}I", padded))
    if include_len:
        vals.append(n)
    return vals


def _to_bytes(vals: list[int], include_len: bool) -> bytes:
    n = len(vals) << 2
    if include_len:
        m = vals[-1]
        n -= 4
        if m < n - 3 or m > n:
            raise ValueError("Invalid XXTEA payload length")
        n = m
    return struct.pack(f"<{len(vals)}I", *vals)[:n]


def xxtea_decrypt_b64(b64_str: str, key_str: str) -> str:
    """Decrypt a base64 XXTEA string as stored in my.birdfy.com localStorage."""
    raw = base64.b64decode(b64_str)
    v = _to_uint32_list(raw, False)
    k = _to_uint32_list(key_str.encode("utf-8"), False)
    while len(k) < 4:
        k.append(0)
    n = len(v) - 1
    z = v[n]
    y = v[0]
    q = 6 + 52 // (n + 1)
    s = (q * _XXTEA_DELTA) & 0xFFFFFFFF
    while s != 0:
        e = (s >> 2) & 3
        for p in range(n, 0, -1):
            z = v[p - 1]
            mx = (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ (
                (s ^ y) + (k[(p & 3) ^ e] ^ z)
            )
            v[p] = (v[p] - mx) & 0xFFFFFFFF
            y = v[p]
        z = v[n]
        mx = (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ (
            (s ^ y) + (k[(0 & 3) ^ e] ^ z)
        )
        v[0] = (v[0] - mx) & 0xFFFFFFFF
        y = v[0]
        s = (s - _XXTEA_DELTA) & 0xFFFFFFFF
    return _to_bytes(v, True).decode("utf-8")


def sign_nvs1(token: str, ucid: str, udid: str, user_id: str, timestamp_ms: str) -> str:
    """Compute Netvue/Birdfy x-nvs-signature (signature v2 chained HMAC-SHA256)."""
    key = ("nvs1" + token).encode("utf-8")
    for part in (ucid, udid, user_id, timestamp_ms, "nvs1_request"):
        key = hmac.new(key, part.encode("utf-8"), hashlib.sha256).hexdigest().encode("utf-8")
    return key.decode("utf-8")


def _normalize_login_response(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "userID": raw.get("userID") if raw.get("userID") is not None else raw.get("userId"),
        "localEndpoint": raw.get("localEndpoint", ""),
        "region": raw.get("region", ""),
        "iconBucket": raw.get("iconBucket", ""),
        "icon": raw.get("icon", ""),
        "nickName": raw.get("nickName", ""),
        "userName": raw.get("userName") or raw.get("username", ""),
        "token": raw.get("token", ""),
        "refreshToken": raw.get("refreshToken", ""),
    }


def save_session_file(session_path: str | Path, user_info: dict[str, Any], udid: str, ucid: str = DEFAULT_UCID) -> Path:
    path = Path(session_path)
    payload = {"ucid": ucid, "udid": udid, "user_info": user_info}
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


class BirdfyAPIError(RuntimeError):
    def __init__(self, status: int, ret: int | None, msg: str, body: str = ""):
        self.status = status
        self.ret = ret
        self.msg = msg
        self.body = body
        super().__init__(f"Birdfy API error HTTP {status} (ret={ret}): {msg}")


class BirdfyClient:
    def __init__(self, session_path: str | Path = ".birdfy-session.json", lang: str = "en") -> None:
        self.session_path = Path(session_path)
        self.lang = lang if lang in SUPPORTED_SPECIES_LANGS else "en"
        self.clock_skew_ms = 0
        self.last_iter_truncated = False
        self._http = HTTPPool()
        self._load_session()

    def close(self) -> None:
        self._http.close()

    def _load_session(self) -> None:
        if not self.session_path.exists():
            raise FileNotFoundError(
                f"Session file not found: {self.session_path}. "
                "Run `python3 birdfy_cli.py login` or `python3 birdfy_cli.py import-ls` first."
            )
        data = json.loads(self.session_path.read_text(encoding="utf-8"))
        self.ucid: str = data.get("ucid", DEFAULT_UCID)
        self.udid: str = data["udid"]
        self.user_info: dict[str, Any] = data["user_info"]

    def _save_session(self) -> None:
        save_session_file(self.session_path, self.user_info, self.udid, self.ucid)

    @staticmethod
    def _unauth_post(base_url: str, path: str, body: dict[str, Any], udid: str, ucid: str = DEFAULT_UCID, lang: str = "en") -> dict[str, Any]:
        url = base_url.rstrip("/") + "/" + path.lstrip("/")
        headers = {
            "x-nvs-ucid": ucid,
            "x-nvs-udid": udid,
            "accept-language": lang if lang == "en" else f"{lang},en;q=0.9",
            "content-type": "application/json",
            "user-agent": "Mozilla/5.0",
        }
        pool = HTTPPool()
        try:
            raw = pool.request(
                "POST",
                url,
                headers=headers,
                body=json.dumps(body).encode("utf-8"),
                timeout=30,
            ).decode("utf-8")
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", "ignore")
            ret = None
            msg = err_body
            try:
                parsed = json.loads(err_body)
                ret = parsed.get("ret")
                msg = parsed.get("msg", err_body)
            except Exception:
                pass
            raise BirdfyAPIError(exc.code, ret, str(msg), err_body) from exc
        finally:
            pool.close()

    @classmethod
    def login_with_password(
        cls,
        username: str,
        password: str,
        session_path: str | Path = ".birdfy-session.json",
        lang: str = "en",
    ) -> dict[str, Any]:
        udid = f"web-{uuid.uuid4()}"
        pw_md5 = hashlib.md5(password.encode("utf-8")).hexdigest()
        try:
            res = cls._unauth_post(
                API2_BASE,
                "users/login",
                {"username": username.lower().strip(), "password": pw_md5},
                udid=udid,
                lang=lang,
            )
        except BirdfyAPIError:
            res = cls._unauth_post(
                LOCALWEB_BASE,
                "users/login/v2",
                {"username": username.strip(), "password": pw_md5, "locale": lang, "platform": 0},
                udid=udid,
                lang=lang,
            )
        user_info = _normalize_login_response(res)
        if not user_info.get("token") or not user_info.get("userID"):
            raise BirdfyAPIError(200, None, "Login succeeded without token/userID in response.")
        save_session_file(session_path, user_info, udid)
        return user_info

    @classmethod
    def send_login_code(cls, username: str, udid: str | None = None, lang: str = "en") -> str:
        resolved_udid = udid or f"web-{uuid.uuid4()}"
        cls._unauth_post(
            API2_BASE,
            "users/send-code",
            {"username": username.lower().strip()},
            udid=resolved_udid,
            lang=lang,
        )
        return resolved_udid

    @classmethod
    def login_with_code(
        cls,
        username: str,
        code: str,
        udid: str | None = None,
        session_path: str | Path = ".birdfy-session.json",
        lang: str = "en",
    ) -> dict[str, Any]:
        resolved_udid = udid or f"web-{uuid.uuid4()}"
        res = cls._unauth_post(
            API2_BASE,
            "users/login",
            {"username": username.lower().strip(), "code": code.strip()},
            udid=resolved_udid,
            lang=lang,
        )
        user_info = _normalize_login_response(res)
        if not user_info.get("token") or not user_info.get("userID"):
            raise BirdfyAPIError(200, None, "OTP login succeeded without token/userID in response.")
        save_session_file(session_path, user_info, resolved_udid)
        return user_info

    @property
    def user_id(self) -> str:
        return str(self.user_info["userID"])

    @property
    def token(self) -> str:
        return str(self.user_info.get("token", ""))

    @property
    def refresh_token_value(self) -> str:
        return str(self.user_info.get("refreshToken", ""))

    @property
    def default_region(self) -> str:
        return str(self.user_info.get("region", ""))

    @staticmethod
    def regional_api2_url(region: str | None) -> str:
        if region:
            return f"https://{region}-api2.netvue.co/"
        return API2_BASE

    def _headers(self, signed: bool = True) -> dict[str, str]:
        headers = {
            "x-nvs-ucid": self.ucid,
            "x-nvs-udid": self.udid,
            "accept-language": self.lang if self.lang == "en" else f"{self.lang},en;q=0.9",
            "user-agent": "Mozilla/5.0",
        }
        if signed and self.token:
            ts = str(int(time.time() * 1000) - self.clock_skew_ms)
            headers["x-nvs-version"] = '{"signature":2}'
            headers["x-nvs-userid"] = self.user_id
            headers["x-nvs-time"] = ts
            headers["x-nvs-signature"] = sign_nvs1(
                self.token, self.ucid, self.udid, self.user_id, ts
            )
        return headers

    def _refresh_access_token(self) -> bool:
        if not self.token or not self.refresh_token_value:
            return False
        res = self._raw_request(
            "POST",
            LOCALWEB_BASE,
            "auth/refreshtoken",
            body={"token": self.token, "refreshToken": self.refresh_token_value},
            signed=True,
            allow_retry=False,
        )
        if isinstance(res, dict) and res.get("token"):
            self.user_info["token"] = res["token"]
            if res.get("refreshToken"):
                self.user_info["refreshToken"] = res["refreshToken"]
            self._save_session()
            return True
        return False

    def _raw_request(
        self,
        method: str,
        base_url: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        signed: bool = True,
        allow_retry: bool = True,
    ) -> Any:
        url = base_url.rstrip("/") + "/" + path.lstrip("/")
        if params:
            clean = {k: str(v) for k, v in params.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)

        headers = self._headers(signed=signed)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["content-type"] = "application/json"

        try:
            raw = self._http.request(
                method,
                url,
                headers=headers,
                body=data,
                timeout=30,
            ).decode("utf-8")
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", "ignore")
            ret = None
            msg = err_body
            try:
                parsed = json.loads(err_body)
                ret = parsed.get("ret")
                msg = parsed.get("msg", err_body)
            except Exception:
                pass

            if allow_retry:
                if ret == _RET_TIME_INVALID or (isinstance(msg, str) and '"time"' in msg):
                    try:
                        server_time = json.loads(msg).get("time")
                        if server_time:
                            self.clock_skew_ms = int(time.time() * 1000) - int(server_time)
                            return self._raw_request(
                                method, base_url, path, params, body, signed, allow_retry=False
                            )
                    except Exception:
                        pass
                if exc.code in (401, 403) or ret in (_RET_SIGNATURE_INVALID, _RET_TOKEN_EXPIRED):
                    if self._refresh_access_token():
                        return self._raw_request(
                            method, base_url, path, params, body, signed, allow_retry=False
                        )

            raise BirdfyAPIError(exc.code, ret, str(msg), err_body) from exc

    def list_devices(self) -> list[dict[str, Any]]:
        res = self._raw_request("GET", LOCALWEB_BASE, "devices/v3")
        return res.get("devices", []) if isinstance(res, dict) else []

    def get_event_counts(
        self, serial_number: str, from_yyyymmdd: str, limit: int = 90, tz: str = "+00:00", region: str | None = None
    ) -> list[dict[str, Any]]:
        res = self._raw_request(
            "GET",
            self.regional_api2_url(region or self.default_region),
            f"devices/{serial_number}/events/counts",
            params={"from": from_yyyymmdd, "limit": limit, "tz": tz},
        )
        return res.get("data", []) if isinstance(res, dict) else []

    def iter_events(
        self,
        serial_number: str,
        region: str | None = None,
        limit: int = 50,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        max_pages: int = 200,
    ) -> Iterator[dict[str, Any]]:
        base = self.regional_api2_url(region or self.default_region)
        start_key: str | None = None
        self.last_iter_truncated = False
        for _ in range(max_pages):
            params: dict[str, Any] = {
                "limit": limit,
                "reverse": 1,
                "ignoreAiLabels": "false",
            }
            if start_key:
                params["startKey"] = start_key
            if start_time_ms is not None:
                params["startTime"] = start_time_ms
            if end_time_ms is not None:
                params["endTime"] = end_time_ms
            res = self._raw_request("GET", base, f"devices/{serial_number}/events", params=params)
            events = res.get("events", []) if isinstance(res, dict) else []
            reached_cutoff = False
            for ev in events:
                ev_time = int(ev.get("alertTime") or 0)
                if start_time_ms is not None and ev_time and ev_time < start_time_ms:
                    reached_cutoff = True
                    continue
                yield ev
            start_key = res.get("startKey") if isinstance(res, dict) else None
            if reached_cutoff or not start_key or not events:
                return
        self.last_iter_truncated = True

    def get_bird_event_counts(
        self, serial_number: str, start_time_ms: int, end_time_ms: int, region: str | None = None
    ) -> list[dict[str, Any]]:
        res = self._raw_request(
            "GET",
            self.regional_api2_url(region or self.default_region),
            "birdData/eventCount",
            params={
                "serialnumber": serial_number,
                "startTime": start_time_ms,
                "endTime": end_time_ms,
            },
        )
        if not isinstance(res, dict):
            return []
        return res.get("birdCountList") or res.get("tagCountList") or res.get("counts") or []

    def get_tag_list(self, parent_id: int = 0, region: str | None = None) -> list[dict[str, Any]]:
        res = self._raw_request(
            "GET",
            self.regional_api2_url(region or self.default_region),
            "moments/tagList",
            params={"parentId": parent_id},
        )
        return res if isinstance(res, list) else []

    def get_download_links(self, event_requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
        res = self._raw_request(
            "POST",
            CENTRAL_BASE,
            "event/downloadLink",
            body={"eventList": event_requests},
        )
        return res.get("eventList", []) if isinstance(res, dict) else []

    @staticmethod
    def fetch_species_translations(lang: str = "en") -> dict[str, str]:
        """Fetch official localized species names from my.birdfy.com's public bundle."""
        code = lang if lang in SUPPORTED_SPECIES_LANGS else "en"
        pool = HTTPPool()
        try:
            html = pool.request("GET", WEB_ORIGIN + "/", timeout=20).decode("utf-8", "ignore")
            idx_match = re.search(r"src=(/js/index\.[0-9a-f]+\.js)", html)
            if not idx_match:
                return {}
            idx_js = pool.request("GET", WEB_ORIGIN + idx_match.group(1), timeout=20).decode("utf-8", "ignore")
            lang_match = re.search(rf'"moment-species-{re.escape(code)}":"([0-9a-f]{{8}})"', idx_js)
            if not lang_match:
                return {}
            bundle_url = f"{WEB_ORIGIN}/js/moment-species-{code}.{lang_match.group(1)}.js"
            bundle_js = pool.request("GET", bundle_url, timeout=20).decode("utf-8", "ignore")
        finally:
            pool.close()
        json_match = re.search(r"JSON\.parse\('((?:\\.|[^'])*)'\)", bundle_js)
        if not json_match:
            return {}
        raw_literal = json_match.group(1).replace("\\'", "'")
        return json.loads(raw_literal)
