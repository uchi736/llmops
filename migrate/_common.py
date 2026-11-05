"""migrate 共通の小道具(標準ライブラリのみ)。

- 鍵は環境変数ファイル(--src-env / --dst-env)から読む。値は画面にもログにも出さない。
- HTTP は urllib で行う(requests 等の追加導入を不要にするため)。
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

SECRET_NAME_RE = re.compile(r"PASSWORD|SECRET|KEY|TOKEN|SALT|AUTH", re.I)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def die(msg: str, code: int = 2) -> None:
    log(f"[中止] {msg}")
    raise SystemExit(code)


def load_env_file(path: str | None) -> dict[str, str]:
    """KEY=VALUE 形式の env ファイルを読む。値は返すだけで表示しない。"""
    if not path:
        return {}
    if not os.path.isfile(path):
        die(f"env ファイルが見つからない: {path}")
    env: dict[str, str] = {}
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            else:
                # 行末コメント(値の後ろの " #...")を落とす
                v = re.sub(r"\s+#.*$", "", v)
            env[k] = v
    return env


def describe_env(env: dict[str, str]) -> str:
    """env の中身を『名前と設定の有無』だけで表す(値は出さない)。"""
    parts = []
    for k in sorted(env):
        if SECRET_NAME_RE.search(k):
            parts.append(f"{k}=<{'設定あり' if env[k] else '空'}>")
        else:
            parts.append(f"{k}={env[k]}")
    return ", ".join(parts)


def require(env: dict[str, str], *names: str, where: str = "env") -> list[str]:
    missing = [n for n in names if not env.get(n)]
    if missing:
        die(f"{where} に必要な変数がない: {', '.join(missing)}")
    return [env[n] for n in names]


def basic_auth_header(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


class HttpError(Exception):
    def __init__(self, status: int, method: str, url: str, body: str):
        self.status = status
        self.method = method
        self.url = url
        self.body = body
        super().__init__(f"HTTP {status} {method} {redact_url(url)}: {body[:300]}")

    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except Exception:
            return None


def redact_url(url: str) -> str:
    """URL のクエリに鍵らしき値が入っていたら伏せる。"""
    p = urllib.parse.urlsplit(url)
    if not p.query:
        return url
    q = [(k, "***" if SECRET_NAME_RE.search(k) else v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), p.fragment))


class Http:
    """JSON 向けの最小 HTTP クライアント(再試行つき)。"""

    def __init__(self, base: str, headers: dict[str, str] | None = None, timeout: float = 60.0,
                 retries: int = 3):
        self.base = base.rstrip("/")
        self.headers = dict(headers or {})
        self.timeout = timeout
        self.retries = retries
        self.cookies: dict[str, str] = {}

    def url(self, path: str, query: dict[str, Any] | None = None) -> str:
        u = path if path.startswith("http://") or path.startswith("https://") else self.base + path
        if query:
            q = {k: v for k, v in query.items() if v is not None}
            u += ("&" if "?" in u else "?") + urllib.parse.urlencode(q, doseq=True)
        return u

    def raw(self, method: str, path: str, *, query: dict[str, Any] | None = None, body: bytes | None = None,
            headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        url = self.url(path, query)
        h = dict(self.headers)
        if headers:
            h.update(headers)
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        last: Exception | None = None
        # 再試行は冪等な要求(GET/PUT/DELETE/HEAD)だけ。POST/PATCH は取り込み先で二重に作る恐れがあるので、
        # 429(受け付ける前に断られた)以外では再試行しない
        idempotent = method.upper() in ("GET", "HEAD", "PUT", "DELETE")
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, data=body, method=method, headers=h)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    self._take_cookies(r.headers.get_all("Set-Cookie") or [])
                    return r.status, dict(r.headers), r.read()
            except urllib.error.HTTPError as e:
                data = e.read() or b""
                self._take_cookies(e.headers.get_all("Set-Cookie") or [] if e.headers else [])
                if attempt < self.retries and (e.code == 429 or (idempotent and e.code in (502, 503, 504))):
                    time.sleep(2 * (attempt + 1))
                    continue
                raise HttpError(e.code, method, url, data.decode("utf-8", "replace")) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last = e
                if attempt < self.retries and idempotent:
                    time.sleep(2 * (attempt + 1))
                    continue
        raise ConnectionError(f"{method} {redact_url(url)} に届かない: {last}")

    def _take_cookies(self, set_cookies: list[str]) -> None:
        for sc in set_cookies:
            first = sc.split(";", 1)[0]
            if "=" in first:
                k, v = first.split("=", 1)
                self.cookies[k.strip()] = v.strip()

    def request(self, method: str, path: str, *, query: dict[str, Any] | None = None, json_body: Any = None,
                headers: dict[str, str] | None = None) -> Any:
        body = None
        h = dict(headers or {})
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        status, rh, data = self.raw(method, path, query=query, body=body, headers=h)
        if not data:
            return None
        ctype = rh.get("Content-Type") or rh.get("content-type") or ""
        if "json" in ctype or data[:1] in (b"{", b"["):
            try:
                return json.loads(data)
            except json.JSONDecodeError:
                return data.decode("utf-8", "replace")
        return data

    def get(self, path: str, /, **query: Any) -> Any:
        return self.request("GET", path, query=query or None)

    def post(self, path: str, body: Any = None, **kw: Any) -> Any:
        return self.request("POST", path, json_body=body if body is not None else {}, **kw)

    def put(self, path: str, body: Any = None, **kw: Any) -> Any:
        return self.request("PUT", path, json_body=body if body is not None else {}, **kw)

    def patch(self, path: str, body: Any = None, **kw: Any) -> Any:
        return self.request("PATCH", path, json_body=body if body is not None else {}, **kw)

    def delete(self, path: str, body: Any = None, **kw: Any) -> Any:
        return self.request("DELETE", path, json_body=body, **kw)


def multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    """multipart/form-data の本文を作る。files = {field: (filename, bytes, mimetype)}"""
    boundary = "----llmops-migrate-" + uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n".encode()
        out += v.encode("utf-8") + b"\r\n"
    for k, (fname, data, mime) in files.items():
        quoted = urllib.parse.quote(fname)
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{quoted}\"; "
                f"filename*=UTF-8''{quoted}\r\nContent-Type: {mime or 'application/octet-stream'}\r\n\r\n").encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def safe_name(s: str, limit: int = 80) -> str:
    """ファイル名に使える形へ(日本語は残す、区切り文字だけ置換)。"""
    s = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", s).strip() or "_"
    return s[:limit]


def write_json(path: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=False)
        f.write("\n")
    os.replace(tmp, path)


def read_json(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


class Plan:
    """dry-run と apply の両方で使う『やること』の記録。"""

    def __init__(self, apply: bool):
        self.apply = apply
        self.rows: list[tuple[str, str, str]] = []  # (区分, 対象, 結果)

    def add(self, kind: str, target: str, result: str) -> None:
        self.rows.append((kind, target, result))
        log(f"  [{kind}] {target}: {result}")

    def summary(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for kind, _t, result in self.rows:
            key = result.split(" ", 1)[0].split("(", 1)[0]
            out.setdefault(kind, {}).setdefault(key, 0)
            out[kind][key] += 1
        return out

    def print_summary(self) -> None:
        mode = "実行(--apply)" if self.apply else "下見(--dry-run、書き込みなし)"
        log(f"== 集計: {mode} ==")
        for kind, counts in self.summary().items():
            log(f"  {kind}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
