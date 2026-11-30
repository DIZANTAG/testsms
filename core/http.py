"""HTTP-слой: запрос/ответ, маршрутизация, статика, сессии, CSRF."""
from __future__ import annotations

import html
import hmac
import json
import mimetypes
import pathlib
import re
import traceback
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from . import db
from .config import cfg
from .security import csrf_valid, hash_token, now_iso
from .template import render

STATIC_DIR = pathlib.Path(__file__).resolve().parents[1] / "static"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# POST-эндпоинты, которые принимают внешние вызовы и защищены подписью, а не CSRF
CSRF_EXEMPT = {"/api/payments/cryptobot/webhook", "/api/payments/xrocket/webhook"}


class HttpError(Exception):
    def __init__(self, status: int, message: str = "", redirect_to: str | None = None) -> None:
        super().__init__(message or str(status))
        self.status = status
        self.message = message
        self.redirect_to = redirect_to


class Response:
    def __init__(self, body: bytes = b"", status: int = 200,
                 content_type: str = "text/html; charset=utf-8") -> None:
        self.body = body
        self.status = status
        self.content_type = content_type
        self.headers: dict[str, str] = {}
        self.cookies: list[str] = []

    @classmethod
    def html(cls, text: str, status: int = 200) -> "Response":
        return cls(text.encode("utf-8"), status)

    @classmethod
    def json(cls, data: Any, status: int = 200) -> "Response":
        return cls(json.dumps(data, ensure_ascii=False).encode("utf-8"), status,
                   "application/json; charset=utf-8")

    @classmethod
    def redirect(cls, location: str, status: int = 303) -> "Response":
        resp = cls(b"", status)
        resp.headers["Location"] = location
        return resp

    @classmethod
    def text(cls, text: str, status: int = 200) -> "Response":
        return cls(text.encode("utf-8"), status, "text/plain; charset=utf-8")

    def set_cookie(self, name: str, value: str, *, max_age: int | None = None,
                   httponly: bool = True, path: str = "/") -> None:
        parts = [f"{name}={value}", f"Path={path}"]
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        if httponly:
            parts.append("HttpOnly")
        if cfg.COOKIE_SECURE:
            parts.append("Secure")
        parts.append("SameSite=Lax")
        self.cookies.append("; ".join(parts))

    def delete_cookie(self, name: str) -> None:
        self.set_cookie(name, "", max_age=0)


class Request:
    def __init__(self, method: str, path: str, query: dict[str, str],
                 headers: dict[str, str], cookies: dict[str, str], body: bytes,
                 client_ip: str) -> None:
        self.method = method.upper()
        self.path = path
        self.query = query
        self.headers = headers
        self.cookies = cookies
        self.body = body
        self.client_ip = client_ip
        self.user: dict | None = None
        self.session_token: str | None = None
        self._form: dict[str, str] | None = None
        self._json: dict | None = None
        self.flash_ok = ""
        self.flash_err = ""

    def form(self) -> dict[str, str]:
        if self._form is None:
            ctype = self.headers.get("content-type", "")
            if "application/json" in ctype:
                try:
                    data = json.loads(self.body.decode("utf-8") or "{}")
                    self._form = {k: str(v) for k, v in data.items()} if isinstance(data, dict) else {}
                except Exception:
                    self._form = {}
            else:
                parsed = urllib.parse.parse_qs(self.body.decode("utf-8", "replace"), keep_blank_values=True)
                self._form = {k: v[0] for k, v in parsed.items()}
        return self._form

    def json(self) -> dict:
        if self._json is None:
            try:
                data = json.loads(self.body.decode("utf-8") or "{}")
                self._json = data if isinstance(data, dict) else {}
            except Exception:
                self._json = {}
        return self._json

    def get(self, name: str, default: str = "") -> str:
        if name in self.query:
            return self.query[name]
        return self.form().get(name, default)


ROUTES: list[tuple[str, re.Pattern, Callable, str | None]] = []


def route(method: str, pattern: str, *, guard: str | None = "user") -> Callable:
    """Регистрирует обработчик. guard: 'user' | 'admin' | None."""
    compiled = re.compile("^" + pattern + "$")

    def decorator(fn: Callable) -> Callable:
        ROUTES.append((method.upper(), compiled, fn, guard))
        return fn

    return decorator


def _load_user(req: Request) -> None:
    token = req.cookies.get("sid")
    if not token:
        return
    req.session_token = token
    with db.read() as con:
        row = con.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token=? AND s.expires_at > ?", (hash_token(token), now_iso()),
        ).fetchone()
    if row is not None and row["is_active"]:
        req.user = dict(row)


def safe_path(value: str, fallback: str = "/") -> str:
    """Внутренний путь без перехода на чужой домен и без инъекции в заголовок."""
    if not value:
        return fallback
    value = value.strip()
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        return fallback
    if not value.startswith("/") or value.startswith("//") or value.startswith("/\\"):
        return fallback
    return value


def _csrf_ok(req: Request) -> bool:
    cookie = req.cookies.get("csrf", "")
    supplied = req.headers.get("x-csrf-token") or req.form().get("csrf", "")
    if not cookie or not supplied:
        return False
    return hmac.compare_digest(cookie, supplied) and csrf_valid(cookie)


def _try_static(path: str) -> Response | None:
    if not path.startswith("/static/"):
        return None
    rel = path[len("/static/"):]
    if ".." in rel or rel.startswith("/"):
        return None
    target = (STATIC_DIR / rel).resolve()
    if STATIC_DIR.resolve() not in target.parents or not target.is_file():
        return None
    ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    resp = Response(target.read_bytes(), 200, ctype)
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


def _back_to_form(req: Request) -> str:
    """Куда вернуть пользователя, если форма устарела."""
    referer = req.headers.get("referer", "")
    path = urllib.parse.urlsplit(referer).path if referer else ""
    target = safe_path(path, fallback="/")
    return target + ("&" if "?" in target else "?") + "err=" + urllib.parse.quote(
        "Форма устарела — попробуйте ещё раз", safe=""
    )


def _error_page(status: int, message: str) -> Response:
    try:
        body = render("error.html", status=status, message=message, brand=cfg.BRAND)
    except Exception:
        body = f"<h1>{status}</h1><p>{html.escape(message)}</p>"
    return Response.html(body, status)


def dispatch(req: Request) -> Response:
    _load_user(req)
    req.flash_ok = req.query.get("ok", "")
    req.flash_err = req.query.get("err", "")

    static = _try_static(req.path)
    if static is not None:
        return static

    for method, pattern, handler, guard in ROUTES:
        if method != req.method:
            continue
        match = pattern.match(req.path)
        if not match:
            continue
        kwargs = {k: urllib.parse.unquote(v) for k, v in match.groupdict().items()}

        if guard and req.user is None:
            return Response.redirect("/login?next=" + urllib.parse.quote(req.path))
        if guard == "admin" and req.user["role"] != "admin":
            raise HttpError(403, "Доступ только для администратора")

        if req.method not in SAFE_METHODS and req.path not in CSRF_EXEMPT and not _csrf_ok(req):
            # не показываем голую ошибку: возвращаем на форму, где токен уже будет новым
            return Response.redirect(_back_to_form(req))

        result = handler(req, **kwargs)
        if isinstance(result, Response):
            return result
        return Response.html(str(result))

    raise HttpError(404, "Страница не найдена")


class Handler(BaseHTTPRequestHandler):
    server_version = "smshub/1.0"
    protocol_version = "HTTP/1.1"

    def _handle(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
        cookies: dict[str, str] = {}
        raw_cookie = self.headers.get("Cookie")
        if raw_cookie:
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
                cookies = {k: m.value for k, m in jar.items()}
            except Exception:
                cookies = {}
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""

        # CSRF-токен живёт в отдельной cookie и попадает в каждую форму страницы.
        # Если кука осталась от старой версии или повреждена — сразу выдаём новую.
        need_csrf = "csrf" not in cookies or not csrf_valid(cookies["csrf"])
        if need_csrf:
            from .security import csrf_issue
            cookies["csrf"] = csrf_issue()

        client_ip = self.client_address[0]
        if cfg.TRUST_PROXY:
            forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if forwarded:
                client_ip = forwarded

        req = Request(
            method=self.command,
            path=urllib.parse.unquote(parsed.path),
            query=query,
            headers={k.lower(): v for k, v in self.headers.items()},
            cookies=cookies,
            body=body,
            client_ip=client_ip,
        )

        try:
            resp = dispatch(req)
        except HttpError as exc:
            if exc.redirect_to:
                resp = Response.redirect(exc.redirect_to)
            else:
                resp = _error_page(exc.status, exc.message)
        except Exception:
            traceback.print_exc()
            resp = _error_page(500, "Внутренняя ошибка. Мы уже смотрим логи.")

        if need_csrf:
            resp.set_cookie("csrf", cookies["csrf"], max_age=60 * 60 * 24 * 7, httponly=False)

        payload = resp.body
        self.send_response(resp.status)
        self.send_header("Content-Type", resp.content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'self'",
        )
        for key, value in resp.headers.items():
            self.send_header(key, value)
        for cookie in resp.cookies:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

    def log_message(self, fmt: str, *args) -> None:
        if cfg.HOST in ("127.0.0.1", "localhost"):
            print(f"[{self.log_date_time_string()}] {fmt % args}")


def site_render(name: str, req: Request, **ctx) -> str:
    """Рендер страницы с общим контекстом."""
    ctx.setdefault("brand", cfg.BRAND)
    ctx.setdefault("brand_mark", cfg.BRAND_MARK)
    ctx.setdefault("tagline", cfg.TAGLINE)
    ctx.setdefault("support", cfg.SUPPORT_CONTACT)
    ctx.setdefault("user", req.user)
    ctx.setdefault("is_admin", bool(req.user and req.user.get("role") == "admin"))
    ctx.setdefault("page_title", "")
    ctx.setdefault("ok", req.flash_ok)
    ctx.setdefault("err", req.flash_err)
    ctx.setdefault("csrf", req.cookies.get("csrf", ""))
    return render(name, **ctx)


class PanelServer(ThreadingHTTPServer):
    """Сервер, который не засоряет лог обрывами соединений от браузеров."""

    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        import sys as _sys
        exc = _sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def serve() -> None:
    server = PanelServer((cfg.HOST, cfg.PORT), Handler)
    server.daemon_threads = True
    print(f"  {cfg.BRAND} → http://{cfg.HOST}:{cfg.PORT}")
    print(f"  режим поставщика: {'MOCK (демо)' if cfg.FSM_MOCK else cfg.FSM_BASE_URL}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлено.")
    finally:
        server.server_close()
