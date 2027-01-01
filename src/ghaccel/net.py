"""网络取数层：只做通用的 HTTP/HTTPS 抓取，不含任何业务语义。

早期版本把 URL、重试、超时散落在 GUI 方法里；这里统一为
``fetch`` / ``fetch_first``（多镜像回退）两个入口，便于测试替换。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from .config import USER_AGENT


class FetchError(RuntimeError):
    pass


def fetch(url: str, timeout: float = 12.0, retries: int = 3, backoff: float = 1.5) -> bytes:
    """GET 单个 URL，带指数退避重试；全部失败抛出最后一个异常。"""
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - 统一向上抛出
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(backoff * (attempt + 1))
    if last_exc is None:
        raise RuntimeError("fetch called with zero attempts")
    raise last_exc


def fetch_first(urls: list[str], **kwargs) -> tuple[bytes, str]:
    """按顺序尝试多个地址（主源 + 镜像），返回 (内容, 命中URL)。"""
    errors = {}
    for url in urls:
        try:
            return fetch(url, **kwargs), url
        except Exception as exc:  # noqa: BLE001
            errors[url] = repr(exc)
    raise FetchError("所有源均失败: " + json.dumps(errors, ensure_ascii=False))


def http_get_json(url: str, timeout: float = 8.0, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post_bytes(url: str, data: bytes, content_type: str, timeout: float = 8.0) -> bytes:
    req = urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": USER_AGENT, "Content-Type": content_type, "Accept": content_type},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def looks_like_network_error(exc: Exception) -> bool:
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))


class _RedirectRecorder(urllib.request.HTTPRedirectHandler):
    """记录跳转链，供「开始测试」报告展示状态码路径。"""

    def __init__(self, max_redirects: int = 5) -> None:
        super().__init__()
        self.hops: list[dict] = []
        self.max_redirects = max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        self.hops.append({"code": int(code), "to": str(newurl)})
        if len(self.hops) >= self.max_redirects:
            return None  # 超过上限：交给 urllib 抛 HTTPError，由 probe 记为错误读数
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def probe(url: str, timeout: float = 6.0, max_redirects: int = 5,
          headers: dict | None = None) -> dict:
    """只读探测单个 URL：返回状态码、最终 URL、跳转链、字节数、耗时与错误原文。

    与 fetch 的区别：不做重试、不吞异常——HTTP 4xx/5xx 也是有效读数（status 字段有值），
    专门服务于「状态码是不是 200」这类排查问题。
    """
    recorder = _RedirectRecorder(max_redirects)
    opener = urllib.request.build_opener(recorder)
    started = time.perf_counter()
    result = {"url": url, "status": None, "final_url": url, "redirects": [],
              "bytes": 0, "elapsed_ms": 0.0, "error": None}
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*",
                     "Accept-Language": "en-US,en;q=0.9", **(headers or {})},
        )
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read()
            result["status"] = getattr(resp, "status", None) or resp.getcode()
            result["final_url"] = resp.geturl()
            result["bytes"] = len(body)
    except urllib.error.HTTPError as exc:
        result["status"] = exc.code
        result["error"] = f"HTTP {exc.code} {exc.reason}"
    except Exception as exc:  # noqa: BLE001
        result["error"] = repr(exc)[:200]
    finally:
        result["redirects"] = recorder.hops
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result
