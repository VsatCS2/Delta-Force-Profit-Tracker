"""Full HTTP request/response logging, switched on per account from the admin
page (Users -> edit -> "Full HTTP debug log").

When ON, every request the app makes through `requests` (and the picture
downloads) is written, UNREDACTED, to the in-app debug log and to
http_debug.log in the app data folder: URL, all request headers (including the
Authorization bearer token), the request body, the status, the response headers
and the start of the response body.

Because that file contains live credentials it stays on this computer, is
capped in size, and is never uploaded. Don't share it without blanking the
Authorization / x-client-token lines first.
"""
import os
import threading
import time

import requests

from delta_force_paths import APP_DATA_DIR

LOG_FILE = APP_DATA_DIR / "http_debug.log"
MAX_FILE = 2_000_000
BODY_LIMIT = 4000

_lock = threading.Lock()
_state = {"on": os.environ.get("DF_HTTP_LOG", "").lower() in ("1", "true", "yes"),
          "sink": None, "installed": False}


def is_on() -> bool:
    return bool(_state["on"])


def set_sink(fn):
    """fn(text) is called for every logged request (any thread)."""
    _state["sink"] = fn


def set_enabled(on: bool):
    on = bool(on)
    if on and not _state["on"]:
        _state["on"] = True
        _emit("=== Full HTTP logging is ON (enabled from the admin panel). "
              f"Also saved to {LOG_FILE} ===")
    elif not on and _state["on"]:
        _emit("=== Full HTTP logging is OFF ===")
        _state["on"] = False


def install():
    """Hook requests.Session.send once; it costs nothing while logging is off."""
    if _state["installed"]:
        return
    _state["installed"] = True
    original = requests.Session.send

    def send(self, request, **kwargs):
        if not _state["on"]:
            return original(self, request, **kwargs)
        started = time.time()
        try:
            resp = original(self, request, **kwargs)
        except Exception as e:
            log_exchange(request.method, request.url, request.headers, request.body,
                         error=f"{type(e).__name__}: {e}", elapsed=time.time() - started)
            raise
        body = None if kwargs.get("stream") else _text(resp)
        log_exchange(request.method, request.url, request.headers, request.body,
                     status=resp.status_code, resp_headers=resp.headers, resp_body=body,
                     elapsed=time.time() - started)
        return resp

    requests.Session.send = send


def _text(resp):
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if ctype.startswith(("image/", "application/octet-stream", "video/", "audio/")):
        return f"<{len(resp.content)} bytes of {ctype or 'binary'}>"
    try:
        return resp.text
    except Exception:
        return "<unreadable body>"


def _fmt_body(b):
    if b is None or b == "":
        return "(none)"
    if isinstance(b, bytes):
        try:
            b = b.decode("utf-8")
        except UnicodeDecodeError:
            return f"<{len(b)} bytes>"
    b = str(b)
    return b if len(b) <= BODY_LIMIT else b[:BODY_LIMIT] + f"... [{len(b) - BODY_LIMIT} more chars]"


def log_exchange(method, url, req_headers, req_body, status=None, resp_headers=None,
                 resp_body=None, error=None, elapsed=0.0):
    if not _state["on"]:
        return
    lines = [f"--- {time.strftime('%H:%M:%S')}  {method} {url}",
             "request headers:"]
    lines += [f"    {k}: {v}" for k, v in dict(req_headers or {}).items()]
    lines.append(f"request body: {_fmt_body(req_body)}")
    if error:
        lines.append(f"FAILED after {elapsed:.2f}s: {error}")
    else:
        lines.append(f"response: HTTP {status}  ({elapsed:.2f}s)")
        lines.append("response headers:")
        lines += [f"    {k}: {v}" for k, v in dict(resp_headers or {}).items()]
        lines.append(f"response body: {_fmt_body(resp_body)}")
    _emit("\n".join(lines))


def _emit(text):
    sink = _state["sink"]
    if sink:
        try:
            sink(text)
        except Exception:
            pass
    try:
        with _lock:
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > MAX_FILE:
                LOG_FILE.replace(LOG_FILE.with_suffix(".old.log"))
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(text + "\n")
    except OSError:
        pass
