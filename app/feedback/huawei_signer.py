"""纯 Python 华为云 API Gateway SDK-HMAC-SHA256 签名器。

用于直接调用华为云 SIS（语音识别与合成）及华为云 OCR，无需安装臃肿依赖，
全链路仅由本地向外发起主动 HTTPS 请求。
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
from typing import Dict
from urllib.parse import quote, urlsplit


def _hmac_sha256(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def _hex_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sign_huawei_request(
    method: str,
    url: str,
    ak: str,
    sk: str,
    body: bytes = b"",
    extra_headers: Dict[str, str] | None = None,
) -> Dict[str, str]:
    parsed = urlsplit(url)
    host = parsed.netloc
    path = parsed.path or "/"
    if not path.endswith("/") and path == "":
        path = "/"
    canonical_uri = quote(path, safe="/~")
    if not canonical_uri.endswith("/"):
        canonical_uri += "/"

    canonical_query = ""
    if parsed.query:
        pairs = []
        for item in parsed.query.split("&"):
            if "=" in item:
                k, v = item.split("=", 1)
            else:
                k, v = item, ""
            pairs.append((quote(k, safe="~"), quote(v, safe="~")))
        pairs.sort()
        canonical_query = "&".join(f"{k}={v}" for k, v in pairs)

    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    headers: Dict[str, str] = {
        "Host": host,
        "X-Sdk-Date": now_utc,
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    lower_headers = {k.lower(): v.strip() for k, v in headers.items()}
    sorted_keys = sorted(lower_headers.keys())
    canonical_headers = "".join(f"{k}:{lower_headers[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)

    payload_hash = _hex_sha256(body)
    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    string_to_sign = "\n".join(
        [
            "SDK-HMAC-SHA256",
            now_utc,
            _hex_sha256(canonical_request.encode("utf-8")),
        ]
    )
    signature = hmac.new(sk.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers["Authorization"] = (
        f"SDK-HMAC-SHA256 Access={ak}, SignedHeaders={signed_headers}, Signature={signature}"
    )
    return headers
