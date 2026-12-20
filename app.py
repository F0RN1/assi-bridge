"""Мост телефон <-> OpenCode. FastAPI + PWA + faster-whisper."""
import asyncio, base64, json, os, re, secrets, shutil, socket, subprocess, sys, tempfile, time, uuid, datetime, zipfile
from pathlib import Path

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

import dpapi
import group

ROOT = Path(__file__).parent
# Все журналы — в bridge\logs\ (создаётся при старте).
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)
# Экземпляр можно запускать по несколько: параметры через переменные окружения.
INSTANCE = os.environ.get("ASSI_INSTANCE", "assi")
STATE = ROOT / f"bridge{'' if INSTANCE == 'assi' else '-' + INSTANCE}.json"
INBOX = Path.home() / "Inbox" if INSTANCE == "assi" else Path.home() / "Inbox" / INSTANCE
OPENCODE_PORT = int(os.environ.get("ASSI_OPENCODE_PORT", 8790))
BIND = ("0.0.0.0", int(os.environ.get("ASSI_PORT", 8787)))
PUBLIC_URL = os.environ.get("ASSI_PUBLIC_URL", "https://assi.assi.pro")
# Владелец машины — только основной экземпляр "assi".
# Гостевые экземпляры (friend, slava) получают лишь чат: без проводника, питания и очереди файлов.
OWNER = INSTANCE == "assi"
MODEL = {"providerID": "opencode", "id": "deepseek-v4.1-flash-free"}
APP_VERSION = "1.6.3"
STARTED = time.time()
DEFAULT_AGENT = os.environ.get("ASSI_AGENT", "build")
AGENT = DEFAULT_AGENT
AGENTS_FALLBACK = ["build", "plan"]
PROMPT_TIMEOUT = 30.0        # сколько ждём постановку промпта в OpenCode, сек
PROMPT_TRIES = 3             # повторы с паузами 1, 2, 4 с
STREAM_CONNECT_TIMEOUT = 10.0
STREAM_TRIES = 5             # попыток переподключить SSE к OpenCode
STREAM_IDLE = 20.0           # если тишина дольше — ping и проверка очереди событий
_BRIDGE_EVENTS: list[dict] = []   # события от моста, которые отдаём в SSE


def current_agent() -> str:
    return str(state.get("agent") or AGENT).strip() or AGENT


def _clean_agent(name) -> str:
    """Допустимое имя агента: латиница/цифры/._-, до 40 символов."""
    s = str(name or "").strip()
    return s if len(s) <= 40 and re.fullmatch(r"[A-Za-z0-9_.\-]+", s) else ""


async def list_agents() -> list[str]:
    """Имена агентов OpenCode (build, plan, custom…). Недоступно — базовый список."""
    names: list[str] = []
    # Без ensure_server(): не ждём запуск OpenCode — нужен лишь быстрый список имён.
    for path in ("/api/agent", "/agent"):
        try:
            r = await api.get(path, timeout=5)
            if r.status_code != 200:
                continue
            data = r.json()
            data = data.get("data") if isinstance(data, dict) else data
            for a in data or []:
                n = a.get("name") if isinstance(a, dict) else str(a)
                if n and n not in names:
                    names.append(n)
            if names:
                break
        except Exception:
            continue
    for n in AGENTS_FALLBACK + [current_agent()]:
        if n and n not in names:
            names.append(n)
    return names


def push_bridge_event(message: str, kind: str = "bridge.error") -> None:
    """Событие моста для телефона (отдаётся в потоке /api/stream)."""
    _BRIDGE_EVENTS.append({"type": kind, "data": {"message": message}})
    if len(_BRIDGE_EVENTS) > 20:
        del _BRIDGE_EVENTS[:-20]


def drain_bridge_events() -> list[dict]:
    out = list(_BRIDGE_EVENTS)
    _BRIDGE_EVENTS.clear()
    return out
WORKDIR = str(Path.home())
# Какие кнопки питания реально включены на этом сервере.
# shutdown/reboot — только когда на машине заведомо работают права и политика; по умолчанию выключены.
POWER_ACTIONS = [a.strip() for a in
                 os.environ.get("ASSI_POWER_ACTIONS", "wake,sleep,lock").split(",") if a.strip()]

SECRET_KEYS = ("token", "tunnel_token", "password")


def _state_load() -> dict:
    d = json.loads(STATE.read_text("utf-8-sig")) if STATE.exists() else {}
    for k in SECRET_KEYS:
        if isinstance(d.get(k), str) and d[k]:
            d[k] = dpapi.unprotect(d[k])
    return d


def save_state():
    """На диск секреты (token, tunnel_token, password) пишутся зашифрованными через DPAPI."""
    data = dict(state)
    for k in SECRET_KEYS:
        if isinstance(data.get(k), str) and data[k]:
            data[k] = dpapi.protect(data[k])
    tmp = STATE.with_name(STATE.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(STATE)


state = _state_load()

if "token" not in state:
    state["token"] = secrets.token_urlsafe(18)
    save_state()

TOKEN = state["token"]
if "public_url" not in state:
    state["public_url"] = PUBLIC_URL
    save_state()
if state.get("port") != BIND[1] or state.get("instance") != INSTANCE:
    state["port"] = BIND[1]
    state["instance"] = INSTANCE
    save_state()
api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{OPENCODE_PORT}", timeout=180)
_server: subprocess.Popen | None = None


async def ensure_server() -> None:
    """Поднять `opencode serve` и получить пароль из его stdout."""
    global _server
    if state.get("password"):
        api.auth = ("opencode", state["password"])
        try:
            (await api.get("/api/info")).raise_for_status()
            return
        except Exception:
            pass
    if _server is None:
        exe = shutil.which("opencode.exe") or os.path.expandvars(
            r"%APPDATA%\npm\node_modules\@opencode\cli\bin\opencode.exe")
        _server = subprocess.Popen(
            [exe, "serve", "--port", str(OPENCODE_PORT), "--hostname", "127.0.0.1"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", bufsize=1,
        )
    for _ in range(120):
        line = _server.stdout.readline()
        m = re.search(r"server password (\S+)", line or "")
        if m:
            state["password"] = m.group(1)
            save_state()
            api.auth = ("opencode", m.group(1))
            await asyncio.sleep(1.5)
            return
    raise RuntimeError("не удалось получить пароль opencode serve")


async def ensure_session(p: dict | None = None) -> str:
    await ensure_server()
    if p is not None and not p.get("owner"):
        d = group.load()
        if d is None:
            raise HTTPException(403, "группа не настроена")
        name = p.get("name") or "guest"
        cur = group.get_current_session(d, name)
        if cur:
            r = await api.get(f"/api/session/{cur}")
            if r.status_code == 200:
                return cur
        r = await api.post("/api/session", json={
            "title": f"Группа · {name}", "agent": "guest", "model": current_model(),
            "location": {"directory": str(group.sandbox(name))},
        })
        r.raise_for_status()
        sid = r.json()["data"]["id"]
        group.set_current_session(d, name, sid)
        return sid
    sid = state.get("session_id")
    if sid:
        r = await api.get(f"/api/session/{sid}")
        if r.status_code == 200:
            return sid
    r = await api.post("/api/session", json={
        "title": "Телефон", "agent": current_agent(), "model": current_model(),
        "location": {"directory": WORKDIR},
    })
    r.raise_for_status()
    state["session_id"] = r.json()["data"]["id"]
    save_state()
    return state["session_id"]


app = FastAPI(title="Bridge")


# --- доступ, защита от перебора токена и журнал действий --------------------
import threading

ACCESS_LOG = LOGS / (f"access{'' if INSTANCE == 'assi' else '-' + INSTANCE}.log")
_AUTH_LOCK = threading.Lock()
_AUTH_FAILS: dict[str, list] = {}   # ip -> [count, window_start, blocked_until]
AUTH_MAX_FAILS = 10
AUTH_WINDOW = 600      # окно подсчёта неудач, сек
AUTH_BLOCK = 900       # блокировка после перебора, сек


def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _auth_blocked(ip: str) -> int:
    """Сколько секунд ещё заблокирован (0 — не заблокирован)."""
    now = time.time()
    with _AUTH_LOCK:
        rec = _AUTH_FAILS.get(ip)
        if not rec:
            return 0
        if rec[2] > now:
            return int(rec[2] - now)
        if now - rec[1] > AUTH_WINDOW:
            _AUTH_FAILS.pop(ip, None)
        return 0


def _auth_failed(ip: str) -> bool:
    """Учесть неудачу; True — после неё IP заблокирован."""
    now = time.time()
    with _AUTH_LOCK:
        rec = _AUTH_FAILS.get(ip)
        if not rec or now - rec[1] > AUTH_WINDOW:
            rec = [0, now, 0]
        rec[0] += 1
        if rec[0] >= AUTH_MAX_FAILS:
            rec[2] = now + AUTH_BLOCK
        _AUTH_FAILS[ip] = rec
        return rec[2] > now


def _auth_ok(ip: str) -> None:
    with _AUTH_LOCK:
        _AUTH_FAILS.pop(ip, None)


def journal(request: Request, who: str, action: str, detail: str = "") -> None:
    """Журнал действий: кто, откуда, что сделал (без секретов)."""
    line = "%s %-10s ip=%-15s %s%s\n" % (
        datetime.datetime.now().isoformat(timespec="seconds"), who, _ip(request), action,
        (" " + detail[:200]) if detail else "")
    try:
        with ACCESS_LOG.open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


COOKIE_NAME = "assi_token"
MEMBER_COOKIE = "assi_member"
COOKIE_AGE = 60 * 60 * 24 * 30   # 30 дней


def _principal_for(t: str, member_hint: str = "") -> dict | None:
    """Владелец — по токену своего моста; иначе участник группы / гость по групповому токену."""
    t = (t or "").strip()
    if not t:
        return None
    if secrets.compare_digest(t, TOKEN):
        return {"who": "owner", "name": "owner", "owner": True, "allow_pc": True, "role": "owner"}
    return group.find_principal(t, member_hint)


def _member_hint(request: Request) -> str:
    return (request.headers.get("X-Group-Member") or request.cookies.get(MEMBER_COOKIE)
            or request.query_params.get("member") or "").strip()


@app.post("/api/auth")
async def auth_exchange(request: Request):
    """Обмен токена на HttpOnly cookie. Токен не живёт в URL: страница шлёт его один раз
    (из фрагмента #token=), получает cookie и чистит адресную строку."""
    ip = _ip(request)
    left = _auth_blocked(ip)
    if left:
        raise HTTPException(429, f"слишком много попыток, подожди {left} с")
    t, mname = "", ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            t = str(body.get("token") or "")
            mname = str(body.get("name") or body.get("member") or "")
    except Exception:
        pass
    t = (t or request.headers.get("X-Bridge-Token") or "").strip().strip(" \t\r\n\"'`«»")
    if "token=" in t:
        t = t[t.index("token=") + 6:].split("&")[0]
    principal = _principal_for(t, mname or _member_hint(request)) if t else None
    if principal is None:
        blocked = _auth_failed(ip)
        logc_local(f"401 /api/auth ip={ip}" + (" AUTH_BLOCK" if blocked else ""))
        raise HTTPException(401, "bad token")
    _auth_ok(ip)
    try:
        request.state.principal = principal
    except Exception:
        pass
    resp = JSONResponse({"ok": True, "owner": principal["owner"], "who": principal["who"],
                         "name": principal["name"], "owner_pc": OWNER})
    secure = (request.headers.get("x-forwarded-proto") == "https") or request.url.scheme == "https"
    resp.set_cookie(COOKIE_NAME, t, max_age=COOKIE_AGE, path="/",
                    httponly=True, samesite="lax", secure=secure)
    if principal["who"] != "owner" and principal.get("name"):
        resp.set_cookie(MEMBER_COOKIE, principal["name"], max_age=COOKIE_AGE, path="/",
                        httponly=True, samesite="lax", secure=secure)
    return resp


def auth(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")) -> dict:
    ip = _ip(request)
    left = _auth_blocked(ip)
    if left:
        logc_local(f"429 {request.url.path} ip={ip} blocked={left}s")
        raise HTTPException(429, f"слишком много попыток, подожди {left} с")
    t = (token or request.query_params.get("token") or request.cookies.get(COOKIE_NAME) or "").strip()
    if "token=" in t:
        t = t[t.index("token=") + 6:].split("&")[0]
    t = t.strip(" \t\r\n\"'`«»")
    principal = _principal_for(t, _member_hint(request))
    if principal is None:
        ua = request.headers.get("user-agent", "")[:60]
        got = (t or "")[:6] + "…" if t else "пусто"
        blocked = _auth_failed(ip)
        logc_local(f"401 {request.url.path} ip={ip} ua={ua} token={got} len={len(t or '')}" + (" AUTH_BLOCK" if blocked else ""))
        raise HTTPException(401, "bad token")
    _auth_ok(ip)
    try:
        request.state.principal = principal
    except Exception:
        pass
    return principal


def owner_only(principal: dict | None = None) -> None:
    """Всё, что трогает компьютер владельца, — только владелец (экземпляр "assi" и его токен)."""
    if principal is not None and not principal.get("owner"):
        raise HTTPException(403, "доступно только владельцу")
    if not OWNER:
        raise HTTPException(403, "гостевой режим: доступ к компьютеру закрыт")


@app.middleware("http")
async def _journal_mw(request: Request, call_next):
    """Пишет в журнал действий каждый успешный запрос с опознанным токеном (кроме шумного опроса)."""
    response = await call_next(request)
    p = getattr(request.state, "principal", None)
    noisy = ("/api/ping", "/api/stream", "/api/history", "/api/sessions", "/api/server",
             "/api/clientlog", "/api/wol-info")
    if p and request.url.path not in noisy:
        try:
            journal(request, p.get("who") or "?", f"{request.method} {request.url.path} -> {response.status_code}")
        except Exception:
            pass
    return response


@app.get("/api/ping")
async def ping(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    t = (token or request.query_params.get("token") or request.cookies.get(COOKIE_NAME) or "").strip()
    p = _principal_for(t, _member_hint(request)) if t else None
    return {"ok": True, "owner": bool(p and p.get("owner")) and OWNER, "owner_pc": OWNER,
            "instance": INSTANCE, "name": state.get("name") or INSTANCE,
            "guest": bool(p and not p.get("owner")),
            "guest_name": p.get("name") if p and not p.get("owner") else ""}


def _spawn_assi(action: str, delay: int = 2) -> None:
    """Выполнить assi.ps1 <action> отдельно от моста (мост при этом может быть убит)."""
    script = ROOT / "assi.ps1"
    cmd = (f"Start-Sleep {delay}; & '{script}' {action}")
    ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                      "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    # CREATE_NO_WINDOW (0x08000000), а не DETACHED_PROCESS: с DETACHED_PROCESS
    # PowerShell молча ничего не делает (проверено).
    flags = 0x08000000 | 0x00000200
    log = open(LOGS / "assi-spawn.log", "a", encoding="utf-8")
    subprocess.Popen([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
                     cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     creationflags=flags, close_fds=True)


@app.get("/api/server")
def server_status(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Состояние сервера для экрана «Сервер» в приложении.
    Синхронная функция: внутри вызывается tasklist, а он не должен держать event loop."""
    p = auth(request, token)
    owner_only(p)
    up = int(time.time() - STARTED)
    return {"ok": True, "instance": INSTANCE, "name": state.get("name") or INSTANCE,
            "public_url": (state.get("public_url") or "").rstrip("/"), "port": BIND[1],
            "pid": os.getpid(), "uptime": up, "uptime_text": _human_uptime(up),
            "tunnel": _tunnel_running(), "owner": OWNER, "version": APP_VERSION}


TUNNEL_CACHE = {"ts": 0.0, "val": False}


def _tunnel_running() -> bool:
    """Запущен ли cloudflared (кэш 30 секунд — tasklist не бесплатный)."""
    now = time.time()
    if now - TUNNEL_CACHE["ts"] < 30:
        return TUNNEL_CACHE["val"]
    val = False
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq cloudflared.exe", "/NH"],
                             capture_output=True, text=True, timeout=5,
                             creationflags=0x08000000).stdout
        val = "cloudflared" in (out or "").lower()
    except Exception:
        val = False
    TUNNEL_CACHE.update(ts=now, val=val)
    return val


def _human_uptime(sec: int) -> str:
    if sec < 60:
        return "меньше минуты"
    d, rem = divmod(max(0, sec), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d} д {h} ч {m} мин"
    if h:
        return f"{h} ч {m} мин"
    return f"{m} мин"


# --- Автообновление моста и APK, сторож туннеля ---------------------------
UPDATE_ZIP = "https://codeload.github.com/F0RN1/assi-bridge/zip/refs/heads/main"
UPDATE_APP_RAW = "https://raw.githubusercontent.com/F0RN1/assi-bridge/main/app.py"
APK_RELEASES_API = "https://api.github.com/repos/F0RN1/assi-app/releases/latest"
WATCH_LOG = LOGS / "watch.log"
# Что НИКОГДА не затирать при обновлении (состояние, секреты, логи, окружение).
UPD_KEEP_TOP = {".venv", "logs", "shared", ".git", "__pycache__", "connect.txt",
                "probe_last.json", ".env", "bridge.json", "bridge-friend.json"}
UPD_KEEP_NAME = re.compile(r"^(bridge.*\.json|.*\.log|client.*\.log|probe_last\.json)$", re.I)


def watch_log(msg: str) -> None:
    try:
        with open(WATCH_LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {msg}\n")
    except OSError:
        pass


def _ver_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))[:4])


_UPDATE_CACHE = {"ts": 0.0, "val": None}
_APK_CACHE = {"ts": 0.0, "val": None}


async def check_bridge_update(force: bool = False) -> dict:
    """Сравнить APP_VERSION с версией в GitHub main (кэш 10 минут)."""
    now = time.time()
    if not force and _UPDATE_CACHE["val"] and now - _UPDATE_CACHE["ts"] < 600:
        return _UPDATE_CACHE["val"]
    latest = ""
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as hc:
            r = await hc.get(UPDATE_APP_RAW)
            if r.status_code == 200:
                m = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', r.text, re.M)
                if m:
                    latest = m.group(1)
    except Exception as e:
        watch_log(f"update check error: {e}")
    res = {"current": APP_VERSION, "latest": latest,
           "available": bool(latest) and _ver_tuple(latest) > _ver_tuple(APP_VERSION)}
    _UPDATE_CACHE.update(ts=now, val=res)
    return res


async def apply_bridge_update() -> dict:
    """Скачать main.zip с GitHub, заменить файлы кода (кроме состояния и секретов), перезапустить мост."""
    info = await check_bridge_update(force=True)
    if not info["available"]:
        return {"ok": True, "updated": False, **info}
    tmp = Path(tempfile.mkdtemp(prefix="assi-upd-"))
    try:
        zpath = tmp / "main.zip"
        async with httpx.AsyncClient(timeout=180, follow_redirects=True) as hc:
            r = await hc.get(UPDATE_ZIP)
            r.raise_for_status()
            zpath.write_bytes(r.content)
        with zipfile.ZipFile(zpath) as z:
            z.extractall(tmp / "src")
            names = z.namelist()
        roots = {n.split("/", 1)[0] for n in names if "/" in n}
        src = tmp / "src" / next(iter(roots))
        if not (src / "app.py").exists():
            raise RuntimeError("в архиве нет app.py")
        copied = 0
        for item in src.rglob("*"):
            rel = item.relative_to(src)
            if rel.parts[0] in UPD_KEEP_TOP or UPD_KEEP_NAME.match(item.name):
                continue
            dest = ROOT / rel
            if item.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, dest)
                copied += 1
        watch_log(f"update applied: {APP_VERSION} -> {info['latest']} files={copied}")
        _spawn_assi("restart", delay=3)
        return {"ok": True, "updated": True, **info, "files": copied}
    except Exception as e:
        watch_log(f"update failed: {e}")
        return {"ok": False, "error": str(e), **info}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _tunnel_configured() -> bool:
    if state.get("tunnel_token"):
        return True
    return (Path.home() / ".cloudflared" / "config.yml").exists()


_TUNNEL_WD = {"last": 0.0, "count": 0, "window": 0.0}


def _tunnel_needs_restart() -> bool:
    """Туннель настроен, но cloudflared не запущен — пора поднимать (не чаще раза в 30 с, до 10/час)."""
    if not _tunnel_configured():
        return False
    if _tunnel_running():
        _TUNNEL_WD["count"] = 0
        return False
    now = time.time()
    if now - _TUNNEL_WD["last"] < 30:
        return False
    if now - _TUNNEL_WD["window"] > 3600:
        _TUNNEL_WD.update(window=now, count=0)
    if _TUNNEL_WD["count"] >= 10:
        return False
    _TUNNEL_WD.update(last=now)
    _TUNNEL_WD["count"] += 1
    return True


async def _watch_loop() -> None:
    """Сторож: переподнимает упавший туннель, раз в час проверяет обновление моста."""
    await asyncio.sleep(25)
    last_upd = time.time()
    while True:
        try:
            if OWNER and _tunnel_needs_restart():
                watch_log("туннель не запущен — поднимаю заново (assi.ps1 on)")
                _spawn_assi("on", delay=1)
            if OWNER and state.get("auto_update", True) and time.time() - last_upd > 3600:
                last_upd = time.time()
                info = await check_bridge_update()
                if info["available"]:
                    watch_log(f"найдено обновление {info['latest']} (сейчас {APP_VERSION}) — ставлю")
                    res = await apply_bridge_update()
                    watch_log(f"обновление: ok={res.get('ok')} updated={res.get('updated')} err={res.get('error', '')}")
        except Exception as e:
            watch_log(f"watch error: {e}")
        await asyncio.sleep(60)


GUEST_AGENT_SRC = ROOT / "guest-agent.md"


def ensure_guest_agent() -> None:
    """Кладёт агента guest (песочница группы) в конфиг OpenCode, если его там нет/он устарел."""
    try:
        if not GUEST_AGENT_SRC.exists():
            return
        dst = Path.home() / ".config" / "opencode" / "agents" / "guest.md"
        dst.parent.mkdir(parents=True, exist_ok=True)
        src = GUEST_AGENT_SRC.read_text("utf-8")
        if not dst.exists() or dst.read_text("utf-8", errors="replace") != src:
            dst.write_text(src, "utf-8")
    except Exception as e:
        watch_log(f"guest-agent: {e}")


@app.on_event("startup")
async def _on_startup() -> None:
    ensure_guest_agent()
    asyncio.create_task(_watch_loop())
    asyncio.create_task(_reminder_loop())


@app.get("/api/update")
async def update_check(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    owner_only(p)
    return await check_bridge_update(force=True)


@app.post("/api/update")
async def update_apply(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    owner_only(p)
    return await apply_bridge_update()


@app.get("/api/apk-latest")
async def apk_latest(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Последняя версия APK с GitHub Releases (кэш час) — для автообновления приложения."""
    auth(request, token)
    now = time.time()
    if _APK_CACHE["val"] and now - _APK_CACHE["ts"] < 3600:
        return _APK_CACHE["val"]
    ver, url, notes = "", APK_RELEASE_URL, ""
    try:
        async with httpx.AsyncClient(timeout=15) as hc:
            r = await hc.get(APK_RELEASES_API, headers={"User-Agent": "assi-bridge"})
            if r.status_code == 200:
                d = r.json()
                ver = str(d.get("tag_name") or "").lstrip("vV")
                for a in d.get("assets") or []:
                    if str(a.get("name", "")).endswith(".apk") and a.get("browser_download_url"):
                        url = a["browser_download_url"]
                        break
                notes = str(d.get("body") or "")[:400]
    except Exception as e:
        watch_log(f"apk-latest error: {e}")
    if not ver:
        return {"version": "", "url": url, "notes": ""}
    res = {"version": ver, "url": url, "notes": notes}
    _APK_CACHE.update(ts=now, val=res)
    return res


# --- Запасные модели: бесплатные -> локальные -> одобренные группой ---------
LOCAL_PROVIDERS = {x.strip().lower() for x in
                   os.environ.get("ASSI_LOCAL_PROVIDERS",
                                  "ollama,lmstudio,lm-studio,llamacpp,local").split(",")
                   if x.strip()}
MODEL_CACHE = {"ts": 0.0, "val": []}


def current_model() -> dict:
    m = state.get("model")
    if isinstance(m, dict) and m.get("providerID") and m.get("id"):
        return {"providerID": str(m["providerID"]), "id": str(m["id"])}
    return dict(MODEL)


async def fetch_models(force: bool = False) -> list[dict]:
    """Модели OpenCode (GET /api/model) с кэшем 10 минут."""
    now = time.time()
    if not force and MODEL_CACHE["val"] and now - MODEL_CACHE["ts"] < 600:
        return MODEL_CACHE["val"]
    try:
        await ensure_server()
        r = await api.get("/api/model", timeout=20)
        if r.status_code == 200:
            j = r.json()
            items = j.get("data") if isinstance(j, dict) else j
            out = []
            for m in items or []:
                if not isinstance(m, dict):
                    continue
                pid = str(m.get("providerID") or "")
                mid = str(m.get("modelID") or m.get("id") or "")
                if not pid or not mid:
                    continue
                if m.get("type") and m.get("type") != "chat":
                    continue
                out.append({"providerID": pid, "id": mid, "name": m.get("name") or mid,
                            "cost": m.get("cost") or []})
            if out:
                MODEL_CACHE.update(ts=now, val=out)
    except Exception as e:
        watch_log(f"models: не удалось получить список: {e}")
    return MODEL_CACHE["val"]


def _model_free(m: dict) -> bool:
    for c in m.get("cost") or []:
        try:
            if float(c.get("input") or 0) == 0 and float(c.get("output") or 0) == 0:
                return True
        except Exception:
            pass
    return False


def model_chain(models: list[dict], approved: list[dict], prefer: dict | None = None) -> list[dict]:
    """Порядок fallback: текущая (если есть) -> бесплатные -> локальные -> одобренные группой."""
    chain, seen = [], set()

    def add(pid, mid):
        pid, mid = str(pid or "").strip(), str(mid or "").strip()
        if pid and mid and (pid, mid) not in seen:
            seen.add((pid, mid))
            chain.append({"providerID": pid, "id": mid})

    if prefer:
        add(prefer.get("providerID"), prefer.get("id"))
    for m in models:
        if _model_free(m):
            add(m["providerID"], m["id"])
    for m in models:
        if str(m.get("providerID", "")).lower() in LOCAL_PROVIDERS:
            add(m["providerID"], m["id"])
    for m in approved or []:
        add(m.get("providerID"), m.get("id"))
    return chain


async def session_set_model(sid: str, model: dict) -> bool:
    try:
        r = await api.post(f"/api/session/{sid}/model",
                           json={"model": {"providerID": model["providerID"], "id": model["id"]}},
                           timeout=15)
        if r.status_code < 400:
            watch_log(f"модель сессии {sid}: {model['providerID']}/{model['id']}")
            return True
        watch_log(f"модель {model['providerID']}/{model['id']} не принята: {r.status_code} {r.text[:120]}")
    except Exception as e:
        watch_log(f"модель {model['providerID']}/{model['id']}: {e}")
    return False


async def switch_model(sid: str, tried: set | None = None) -> dict | None:
    """Переключить сессию на следующую модель цепочки (пропуская уже пробованные)."""
    models = await fetch_models()
    d = group.load()
    approved = (d or {}).get("models") or []
    cur = current_model()
    chain = model_chain(models, approved, prefer=cur)
    tried = tried or set()
    for m in chain:
        key = f"{m['providerID']}/{m['id']}"
        if key in tried:
            continue
        if await session_set_model(sid, m):
            state["model"] = {"providerID": m["providerID"], "id": m["id"]}
            save_state()
            return m
    return None


@app.get("/api/settings")
async def settings_get(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Текущие настройки агента: какой агент используется и какие есть."""
    auth(request, token)
    return {"agent": current_agent(), "agents": await list_agents(),
            "auto_update": bool(state.get("auto_update", True)),
            "model": current_model()}


@app.post("/api/settings")
async def settings_set(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Сменить агента по умолчанию (build / plan / guest / свой) и автообновление."""
    auth(request, token)
    body = await request.json()
    changed: dict = {}
    if "agent" in body:
        a = _clean_agent(body.get("agent"))
        if not a:
            raise HTTPException(400, "bad agent")
        state["agent"] = a
        changed["agent"] = a
    if "auto_update" in body:
        state["auto_update"] = bool(body.get("auto_update"))
        changed["auto_update"] = state["auto_update"]
    if changed:
        save_state()
    return {"ok": True, **changed}


# --- Управление питанием -------------------------------------------------
# WOL: Magic Packet на MAC Wi-Fi адаптера, чтобы разбудить уснувший ноут с телефона.
WOL_MAC = "30-E3-A4-D4-DD-2A"


def send_wol(mac: str = WOL_MAC) -> bool:
    """Шлёт magic packet (6x FF + MAC, повторённый 16 раз) на broadcast:9."""
    try:
        import socket
        addr = mac.replace("-", ":").replace(":", "")
        if len(addr) != 12:
            return False
        payload = b"\xff" * 6 + bytes.fromhex(addr) * 16
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(3):
            s.sendto(payload, ("255.255.255.255", 9))
        s.close()
        return True
    except Exception:
        return False


@app.get("/api/wol-info")
async def wol_info(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """MAC ноута и broadcast-адреса — приложение шлёт magic packet само, когда сервер спит."""
    p = auth(request, token)
    owner_only(p)
    bcasts = ["255.255.255.255"]
    try:
        for ip in lan_ips():
            if ip.startswith(("127.", "169.254.")):
                continue
            bcasts.append(ip.rsplit(".", 1)[0] + ".255")
    except Exception:
        pass
    return {"mac": WOL_MAC, "broadcasts": ",".join(dict.fromkeys(bcasts)),
            "actions": POWER_ACTIONS}


@app.post("/api/power")
async def power(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Действия: shutdown / reboot / sleep / lock / wake (magic packet)."""
    p = auth(request, token)
    owner_only(p)
    body = await request.json()
    action = body.get("action")
    if action not in POWER_ACTIONS:
        raise HTTPException(403, "action disabled")
    cmds = {
        "shutdown": ["shutdown.exe", "/s", "/t", "5", "/c", "Выключение с телефона"],
        "reboot": ["shutdown.exe", "/r", "/t", "5", "/c", "Перезагрузка с телефона"],
        "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
        "lock": ["rundll32.exe", "user32.dll,LockWorkStation"],
    }
    if action == "wake":
        ok = send_wol()
        return {"ok": ok, "action": action}
    if action not in cmds:
        raise HTTPException(400, "unknown action")
    subprocess.Popen(cmds[action], creationflags=subprocess.CREATE_NO_WINDOW)
    return {"ok": True, "action": action}


ASSETLINKS = [{
    "relation": ["delegate_permission/common.handle_all_urls"],
    "target": {
        "namespace": "android_app",
        "package_name": "ru.f0rn1.assibridge",
        "sha256_cert_fingerprints": [
            "03:59:D5:37:50:9A:E7:D5:0F:91:50:09:2D:D9:91:8C:23:10:BC:E0:D2:5D:EB:59:02:0E:C6:40:26:41:37:3D",
        ],
    },
}]


@app.get("/.well-known/assetlinks.json")
async def assetlinks():
    """Digital Asset Links: без этого Chrome не считает приложение доверенным и падает в Custom Tab."""
    return JSONResponse(ASSETLINKS)



CLIENT_LOG = LOGS / (f"client{'' if INSTANCE == 'assi' else '-' + INSTANCE}.log")
SHARE_DIR = ROOT / ("shared" if INSTANCE == "assi" else f"shared-{INSTANCE}")


@app.post("/api/clientlog")
async def clientlog(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Копилка сообщений с телефона — чтобы отлаживать, не подключаясь к консоли."""
    auth(request, token)
    body = await request.json()
    line = f"{datetime.datetime.now().isoformat(timespec='seconds')} {body.get('msg', '')[:800]}\n"
    with CLIENT_LOG.open("a", encoding="utf-8") as f:
        f.write(line)
    return {"ok": True}


@app.get("/api/clientlog")
async def clientlog_read(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    owner_only(p)
    return {"log": CLIENT_LOG.read_text(encoding="utf-8")[-4000:] if CLIENT_LOG.exists() else ""}


@app.post("/api/chat")
async def chat(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    body = await request.json()
    text = (body.get("text") or "").strip()
    files = body.get("files") or []
    if files:
        text += "\n\nФайлы (пользователь прислал с телефона, пути локальные):\n" + "\n".join(f"- {f}" for f in files)
    if not text:
        raise HTTPException(400, "empty")
    sid = await ensure_session(p)
    # Асинхронно: не ждём постановку промпта, чтобы телефон не держал долгий запрос
    # (мобильные сети режут длинные соединения — отсюда Failed to fetch).
    # Повторяем до PROMPT_TRIES раз с нарастающей паузой; 4xx (кроме 429) не повторяем.
    async def _send():
        delay, err, attempt = 1.0, "", 0
        for attempt in range(1, PROMPT_TRIES + 1):
            try:
                r = await api.post(f"/api/session/{sid}/prompt", json={"text": text},
                                   timeout=PROMPT_TIMEOUT)
                if r.status_code < 400:
                    if attempt > 1:
                        logc_local(f"prompt ok с попытки {attempt}")
                    return
                err = f"{r.status_code} {r.text[:200]}"
                if 400 <= r.status_code < 500 and r.status_code != 429:
                    break
            except Exception as e:
                err = str(e)
            logc_local(f"prompt попытка {attempt}/{PROMPT_TRIES}: {err}")
            if attempt < PROMPT_TRIES:
                await asyncio.sleep(delay)
                delay *= 2
        # похоже на недоступную модель/лимит — пробуем следующую из цепочки (free -> local -> группа)
        cm = current_model()
        nxt = await switch_model(sid, tried={f"{cm['providerID']}/{cm['id']}"})
        if nxt:
            try:
                r = await api.post(f"/api/session/{sid}/prompt", json={"text": text},
                                   timeout=PROMPT_TIMEOUT)
                if r.status_code < 400:
                    logc_local(f"prompt ok на запасной модели {nxt['providerID']}/{nxt['id']}")
                    push_bridge_event(f"модель недоступна — переключил на {nxt['providerID']}/{nxt['id']}", "model")
                    return
                err = f"{r.status_code} {r.text[:200]}"
                logc_local(f"prompt на запасной модели не прошёл: {err}")
            except Exception as e:
                err = str(e)
        push_bridge_event(f"не удалось отправить сообщение: {err}")
    asyncio.create_task(_send())
    return {"ok": True}


def logc_local(msg: str) -> None:
    """Пишем ошибки отправки в client.log, чтобы видеть проблемы с телефона."""
    try:
        with CLIENT_LOG.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} bridge: {msg}\n")
    except Exception:
        pass


FILE_BLOCK = "\n\nФайлы (пользователь прислал с телефона, пути локальные):\n"


def split_files(text: str) -> tuple[str, list[str]]:
    """Отделяет служебный блок с путями от текста сообщения."""
    if FILE_BLOCK not in text:
        return text, []
    head, _, tail = text.partition(FILE_BLOCK)
    files = [line.strip()[2:].strip() for line in tail.splitlines() if line.strip().startswith("- ")]
    return head.strip(), [f for f in files if f]


def render(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        if m["type"] == "user":
            text, files = split_files(m.get("text", ""))
            out.append({"id": m.get("id"), "role": "user", "text": text,
                        "time": m["time"]["created"], "files": files})
        elif m["type"] == "assistant":
            parts = [c.get("text", "") for c in m.get("content") or [] if c.get("type") == "text"]
            text = "".join(parts)
            # шаг агента без текста (вызов инструментов) в ленте не показываем:
            # иначе на телефоне висит пустой пузырь с точками
            if not text.strip() and not (m.get("error") or {}).get("message"):
                continue
            out.append({"id": m.get("id"), "role": "assistant", "text": text, "time": m["time"]["created"],
                        "done": bool(m["time"].get("completed")),
                        "error": (m.get("error") or {}).get("message")})
    return out


STREAM_EVENTS = [
    "session.text.started", "session.text.delta", "session.text.ended",
    "session.execution.succeeded", "session.execution.failed",
    "session.execution.interrupted",
]


@app.get("/api/stream")
async def stream(request: Request, t: str | None = None):
    """Прокси SSE от OpenCode: телефон видит ответ по мере генерации."""
    given = (t or request.cookies.get(COOKIE_NAME) or "").strip().strip(" \t\r\n\"'`«»")
    p = _principal_for(given, _member_hint(request))
    if p is None:
        raise HTTPException(401, "bad token")
    try:
        request.state.principal = p
    except Exception:
        pass
    sid = await ensure_session(p)

    def sse(obj: dict) -> str:
        return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

    async def gen():
        params = [("types", e) for e in STREAM_EVENTS]
        timeout = httpx.Timeout(connect=STREAM_CONNECT_TIMEOUT, read=None,
                                write=STREAM_CONNECT_TIMEOUT, pool=STREAM_CONNECT_TIMEOUT)
        for ev in drain_bridge_events():
            yield sse(ev)
        for attempt in range(1, STREAM_TRIES + 1):
            c = httpx.AsyncClient(base_url=f"http://127.0.0.1:{OPENCODE_PORT}",
                                  timeout=timeout, auth=("opencode", state.get("password")))
            try:
                async with c.stream("GET", "/api/event", params=params) as r:
                    if r.status_code != 200:
                        msg = f"upstream {r.status_code}"
                        if r.status_code >= 500 or r.status_code == 429:
                            raise RuntimeError(msg)
                        yield sse({"type": "bridge.error", "data": {"message": msg}})
                        return
                    ait = r.aiter_lines()
                    while True:
                        if await request.is_disconnected():
                            return
                        try:
                            line = await asyncio.wait_for(ait.__anext__(), STREAM_IDLE)
                        except asyncio.TimeoutError:
                            for ev in drain_bridge_events():
                                yield sse(ev)
                            yield ": ping\n\n"
                            continue
                        except StopAsyncIteration:
                            break
                        for ev in drain_bridge_events():
                            yield sse(ev)
                        if not line.startswith("data:"):
                            continue
                        try:
                            ev = json.loads(line[5:].strip())
                        except Exception:
                            continue
                        data = ev.get("data") or {}
                        if data.get("sessionID") not in (None, sid):
                            continue
                        yield sse({"type": ev.get("type"), "data": data})
                # поток закрылся со стороны OpenCode — пробуем переподключиться
                logc_local(f"stream закрыт апстримом (попытка {attempt}/{STREAM_TRIES})")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logc_local(f"stream ошибка (попытка {attempt}/{STREAM_TRIES}): {e}")
            finally:
                await c.aclose()
            if await request.is_disconnected():
                return
            if attempt < STREAM_TRIES:
                yield ": reconnect\n\n"
                await asyncio.sleep(min(2 ** (attempt - 1), 8))
            else:
                yield sse({"type": "bridge.error",
                           "data": {"message": "поток недоступен — переподключаюсь"}})
                return

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/history")
async def history(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    sid = await ensure_session(p)
    r = await api.get(f"/api/session/{sid}/message", params={"order": "asc"})
    r.raise_for_status()
    info = await api.get(f"/api/session/{sid}")
    title = (info.json().get("data") or {}).get("title") if info.status_code == 200 else None
    return {"messages": render(r.json()["data"]), "session": sid, "title": title}


@app.get("/api/sessions")
async def sessions(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Список чатов в OpenCode: свежие сверху."""
    p = auth(request, token)
    await ensure_session(p)
    r = await api.get("/api/session")
    r.raise_for_status()
    items = r.json()
    items = items.get("data") if isinstance(items, dict) else items
    out = []
    for s in items or []:
        t = (s.get("time") or {})
        out.append({
            "id": s.get("id"),
            "title": s.get("title") or "без названия",
            "updated": t.get("updated") or t.get("created") or 0,
            "busy": bool(t.get("busy")),
            "agent": s.get("agent"),
        })
    out.sort(key=lambda s: s["updated"], reverse=True)
    if not p.get("owner"):
        d = group.load() or {}
        name = p.get("name") or "guest"
        allowed = set(group.member_sessions(d, name))
        out = [s for s in out if s["id"] in allowed]
        return {"sessions": out[:60], "current": group.get_current_session(d, name),
                "guest": True, "name": name}
    return {"sessions": out[:60], "current": state.get("session_id")}


@app.post("/api/session/new")
async def session_new(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Новый чат."""
    p = auth(request, token)
    await ensure_server()
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    title = (body.get("title") or "").strip()
    if not p.get("owner"):
        d = group.load()
        if d is None:
            raise HTTPException(403, "группа не настроена")
        name = p.get("name") or "guest"
        title = title or f"Группа · {name}"
        r = await api.post("/api/session", json={
            "title": title, "agent": "guest", "model": current_model(),
            "location": {"directory": str(group.sandbox(name))},
        })
        if r.status_code >= 400:
            raise HTTPException(502, r.text[:300])
        sid = r.json()["data"]["id"]
        group.set_current_session(d, name, sid)
        return {"ok": True, "session": sid, "title": title}
    title = title or "Телефон " + datetime.datetime.now().strftime("%d.%m %H:%M")
    agent = _clean_agent(body.get("agent")) or current_agent()
    r = await api.post("/api/session", json={
        "title": title, "agent": agent, "model": current_model(),
        "location": {"directory": WORKDIR},
    })
    if r.status_code >= 400:
        raise HTTPException(502, r.text[:300])
    state["session_id"] = r.json()["data"]["id"]
    save_state()
    return {"ok": True, "session": state["session_id"], "title": title}


@app.post("/api/session/select")
async def session_select(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Переключиться на существующий чат."""
    p = auth(request, token)
    body = await request.json()
    sid = body.get("id") or ""
    if not sid.startswith("ses_"):
        raise HTTPException(400, "bad session id")
    await ensure_server()
    d = None
    name = p.get("name") or "guest"
    if not p.get("owner"):
        d = group.load()
        if d is None or sid not in group.member_sessions(d, name):
            raise HTTPException(403, "чужой чат")
    r = await api.get(f"/api/session/{sid}")
    if r.status_code != 200:
        raise HTTPException(404, "нет такого чата")
    if not p.get("owner"):
        group.set_current_session(d, name, sid, add=False)
    else:
        state["session_id"] = sid
        save_state()
    return {"ok": True, "session": sid}


MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
         ".gif": "image/gif", ".heic": "image/heic", ".mp4": "video/mp4", ".webm": "video/webm",
         ".pdf": "application/pdf", ".txt": "text/plain; charset=utf-8", ".mp3": "audio/mpeg",
         ".ogg": "audio/ogg", ".m4a": "audio/mp4"}


@app.get("/api/file")
async def get_file(request: Request, path: str, t: str | None = None, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Отдаёт присланный с телефона файл (только из Inbox). Токен можно передать ?t= для <img>."""
    auth(request, token or t)
    p = Path(path).resolve()
    try:
        p.relative_to(INBOX.resolve())
    except ValueError:
        raise HTTPException(403, "вне Inbox")
    if not p.is_file():
        raise HTTPException(404, "нет файла")
    return FileResponse(p, media_type=MEDIA.get(p.suffix.lower()))


# --- Группа ----------------------------------------------------------------
# Групповой токен — общий: кто с ним пришёл, тот гость. Личный токен участника — тот же гость,
# но со своим именем. Гостю — своя песочница server\group\<имя> и чтение хранилища Obsidian;
# весь ПК — только если владелец включил участнику разрешение (только чтение).


def _owner_principal(p: dict) -> None:
    if not p.get("owner"):
        raise HTTPException(403, "только владелец группы")


@app.get("/api/group")
async def group_info(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    d = group.load()
    if d is None:
        return {"exists": False, "is_owner": bool(p.get("owner"))}
    members = []
    for m in d["members"]:
        t = m.get("token") or ""
        members.append({"name": m["name"], "role": m.get("role"),
                        "allow_pc": bool(m.get("allow_pc")),
                        "token": t if p.get("owner") else "",
                        "token_masked": ("•" * 8 + t[-4:]) if t else "",
                        "sandbox": str(group.sandbox(m["name"])) if p.get("owner") else "",
                        "joined": m.get("joined")})
    return {"exists": True, "is_owner": bool(p.get("owner")), "name": d.get("name"),
            "group_token": d["group_token"] if p.get("owner") else "",
            "members": members,
            "keys": group.keys_public(d), "models": group.models_public(d),
            "me": {"name": p.get("name"), "who": p.get("who"), "allow_pc": bool(p.get("allow_pc")),
                   "sandbox": str(group.sandbox(p.get("name") or "guest")) if not p.get("owner") else ""}}


@app.post("/api/group")
async def group_create_endpoint(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    _owner_principal(p)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    d = group.create(str(body.get("name") or "Группа"), owner_token=TOKEN)
    return {"ok": True, "name": d["name"], "group_token": d["group_token"]}


@app.post("/api/group/members")
async def group_member_add(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    _owner_principal(p)
    d = group.load()
    if d is None:
        raise HTTPException(400, "сначала создай группу")
    body = await request.json()
    try:
        m = group.add_member(d, str(body.get("name") or ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "name": m["name"], "token": m["token"],
            "sandbox": str(group.sandbox(m["name"])), "allow_pc": False}


@app.delete("/api/group/members/{name}")
async def group_member_del(name: str, request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    _owner_principal(p)
    d = group.load()
    if d is None:
        raise HTTPException(400, "группы нет")
    try:
        m = group.remove_member(d, name)
    except ValueError as e:
        raise HTTPException(404, str(e))
    push_bridge_event(f"участник {m['name']} удалён из группы — групповой токен сменён", "group")
    return {"ok": True, "removed": m["name"], "group_token": d["group_token"]}


@app.post("/api/group/rotate")
async def group_rotate_endpoint(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    _owner_principal(p)
    d = group.load()
    if d is None:
        raise HTTPException(400, "группы нет")
    t = group.rotate(d)
    push_bridge_event("групповой токен сменён", "group")
    return {"ok": True, "group_token": t}


@app.post("/api/group/members/{name}/pc")
async def group_member_pc(name: str, request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    _owner_principal(p)
    d = group.load()
    if d is None:
        raise HTTPException(400, "группы нет")
    body = await request.json()
    allow = bool(body.get("allow"))
    try:
        m = group.set_allow_pc(d, name, allow)
    except ValueError as e:
        raise HTTPException(404, str(e))
    push_bridge_event(f"участник {m['name']}: доступ к ПК {'разрешён' if allow else 'закрыт'}", "group")
    return {"ok": True, "name": m["name"], "allow_pc": m["allow_pc"]}


@app.get("/api/group/keys")
async def group_keys(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    d = group.load()
    return {"exists": d is not None, "keys": group.keys_public(d) if d else []}


@app.post("/api/group/keys")
async def group_key_add(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    d = group.load()
    if d is None:
        raise HTTPException(400, "сначала создай группу")
    body = await request.json()
    try:
        k = group.key_add(d, str(body.get("name") or ""), str(body.get("provider") or ""),
                          str(body.get("key") or ""), p.get("name") or "owner")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "id": k["id"], "masked": group.mask_key(k["key"])}


@app.delete("/api/group/keys/{kid}")
async def group_key_del(kid: str, request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    d = group.load()
    if d is None:
        raise HTTPException(400, "группы нет")
    cur = next((k for k in d["keys"] if k["id"] == kid), None)
    if cur is None:
        raise HTTPException(404, "нет такого ключа")
    if not p.get("owner") and cur.get("by") != p.get("name"):
        raise HTTPException(403, "только свой ключ")
    group.key_del(d, kid)
    return {"ok": True, "removed": kid}


@app.get("/api/group/models")
async def group_models(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Модели, одобренные группой (запасные после бесплатных и локальных)."""
    auth(request, token)
    d = group.load()
    return {"exists": d is not None, "models": group.models_public(d) if d else []}


@app.post("/api/group/models")
async def group_model_add(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    d = group.load()
    if d is None:
        raise HTTPException(400, "сначала создай группу")
    body = await request.json()
    try:
        m = group.model_approve(d, body.get("providerID") or body.get("provider"),
                                body.get("id") or body.get("modelID"), p.get("name") or "owner")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "providerID": m["providerID"], "id": m["id"], "by": m["by"]}


@app.post("/api/group/models/remove")
async def group_model_remove(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    d = group.load()
    if d is None:
        raise HTTPException(400, "группы нет")
    body = await request.json()
    pid = str(body.get("providerID") or body.get("provider") or "").strip()
    mid = str(body.get("id") or body.get("modelID") or "").strip()
    cur = next((m for m in d.get("models") or []
                if m.get("providerID") == pid and m.get("id") == mid), None)
    if cur is None:
        raise HTTPException(404, "нет такой модели")
    if not p.get("owner") and cur.get("by") != p.get("name"):
        raise HTTPException(403, "только владелец или тот, кто одобрил")
    group.model_unapprove(d, pid, mid)
    return {"ok": True}


# ---------- файлы ПК -> телефон ----------

def _human_size(n: int) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.0f}"


def _fs_guard(raw: str) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        raise HTTPException(400, "нужен абсолютный путь")
    rp = p.resolve()
    if os.name == "nt":
        blocked = [Path(f"{d}:\\{s}") for d in "CDEFGHIJ" for s in ("Windows", "$Recycle.Bin", "System Volume Information")]
        for b in blocked:
            try:
                rp.relative_to(b)
                raise HTTPException(403, "системная папка")
            except ValueError:
                pass
    return rp


def _fs_guest(p: dict, raw: str) -> Path:
    """Гость: только своя песочница; весь ПК — если владелец разрешил (чтение)."""
    rp = Path(raw).expanduser().resolve()
    try:
        rp.relative_to(group.sandbox(p.get("name") or "guest").resolve())
        return rp
    except ValueError:
        pass
    if p.get("allow_pc"):
        return _fs_guard(raw)
    raise HTTPException(403, "только своя папка-песочница")


def _fs_guest_write(p: dict, raw: str) -> Path:
    """Гость пишет только в свою песочницу (даже с разрешённым просмотром ПК)."""
    rp = Path(raw).expanduser().resolve()
    try:
        rp.relative_to(group.sandbox(p.get("name") or "guest").resolve())
        return rp
    except ValueError:
        raise HTTPException(403, "писать можно только в свою песочницу")


@app.get("/api/fs/list")
async def fs_list(request: Request, path: str = "",
                  token: str | None = Header(default=None, alias="X-Bridge-Token"),
                  t: str | None = None):
    """Проводник по компьютеру: без path — список дисков и быстрых папок."""
    p = auth(request, token or t)
    guest = not p.get("owner")
    if not guest:
        owner_only(p)
    if not path.strip():
        entries = []
        if guest and not p.get("allow_pc"):
            box = group.sandbox(p.get("name") or "guest").resolve()
            return {"path": "", "parent": None, "entries": [
                {"name": "Моя песочница", "path": str(box), "dir": True, "quick": True}]}
        if guest:
            box = group.sandbox(p.get("name") or "guest").resolve()
            entries.append({"name": "Моя песочница", "path": str(box), "dir": True, "quick": True})
        if os.name == "nt":
            for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                d = Path(f"{letter}:\\")
                if d.exists():
                    entries.append({"name": f"Локальный диск ({letter}:)", "path": str(d), "dir": True})
        home = Path.home()
        for label, sub in (("Загрузки", "Downloads"), ("Изображения", "Pictures"),
                           ("Документы", "Documents"), ("Рабочий стол", "Desktop")):
            d = home / sub
            if d.is_dir():
                entries.append({"name": label, "path": str(d), "dir": True, "quick": True})
        entries.append({"name": "Домашняя папка", "path": str(home), "dir": True, "quick": True})
        return {"path": "", "parent": None, "entries": entries}

    fp = _fs_guest(p, path) if guest else _fs_guard(path)
    if not fp.is_dir():
        raise HTTPException(404, "нет такой папки")
    entries = []
    try:
        for it in fp.iterdir():
            try:
                st = it.stat()
                is_dir = it.is_dir()
                if it.name in ("$Recycle.Bin", "System Volume Information"):
                    continue
                entries.append({
                    "name": it.name,
                    "path": str(it),
                    "dir": is_dir,
                    "size": 0 if is_dir else st.st_size,
                    "size_text": "" if is_dir else _human_size(st.st_size),
                    "mtime": int(st.st_mtime),
                    "ext": "" if is_dir else it.suffix.lower().lstrip("."),
                })
            except (PermissionError, OSError):
                continue
    except PermissionError:
        raise HTTPException(403, "нет доступа")
    entries.sort(key=lambda e: (not e["dir"], e["name"].casefold()))
    parent = None
    if not (guest and not p.get("allow_pc")):
        parent = str(fp.parent) if fp.parent != fp else None
    return {"path": str(fp), "parent": parent, "entries": entries[:800]}


@app.get("/api/fs/download")
async def fs_download(request: Request, path: str, t: str | None = None,
                      token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Отдаёт файл с ПК на телефон (токен можно ?t= — так скачивает DownloadManager в приложении)."""
    p = auth(request, token or t)
    if p.get("owner"):
        owner_only(p)
        fp = _fs_guard(path)
    else:
        fp = _fs_guest(p, path)
    if not fp.is_file():
        raise HTTPException(404, "нет файла")
    return FileResponse(fp, media_type=MEDIA.get(fp.suffix.lower()),
                        filename=fp.name, headers={"X-Content-Type-Options": "nosniff"})


@app.post("/api/fs/upload")
async def fs_upload(request: Request, path: str, file: UploadFile = File(...),
                    t: str | None = None, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Кладёт файл с телефона прямо в выбранную папку компьютера — без участия агента."""
    p = auth(request, token or t)
    if p.get("owner"):
        owner_only(p)
        dest = _fs_guard(path)
    else:
        dest = _fs_guest_write(p, path)
    if not dest.is_dir():
        raise HTTPException(404, "нет такой папки")
    name = Path(file.filename or "file").name
    target = dest / name
    i = 1
    while target.exists():
        target = dest / f"{Path(name).stem}-{i}{Path(name).suffix}"
        i += 1
    try:
        with target.open("wb") as f:
            shutil.copyfileobj(file.file, f)
    except PermissionError:
        raise HTTPException(403, "нет доступа к папке")
    return {"ok": True, "name": target.name, "path": str(target),
            "size": target.stat().st_size, "size_text": _human_size(target.stat().st_size)}


@app.get("/api/fs/archive")
async def fs_archive(request: Request, path: str, t: str | None = None,
                     token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Папка (или файл) с ПК одним архивом .zip на телефон."""
    p = auth(request, token or t)
    if p.get("owner"):
        owner_only(p)
        src = _fs_guard(path)
    else:
        src = _fs_guest(p, path)
    if not src.exists():
        raise HTTPException(404, "нет такого пути")
    if src.is_file():
        return FileResponse(src, media_type=MEDIA.get(src.suffix.lower()),
                            filename=src.name, headers={"X-Content-Type-Options": "nosniff"})
    if not src.is_dir():
        raise HTTPException(404, "нет такой папки")
    fd, tmp_name = tempfile.mkstemp(prefix="assi-", suffix=".zip", dir=str(LOGS))
    os.close(fd)
    tmp = Path(tmp_name)

    def pack() -> None:
        total = 0
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as z:
            base = src.parent
            for root, dirs, files in os.walk(src):
                dirs[:] = [d for d in dirs if d not in ("$Recycle.Bin", "System Volume Information")]
                rel_dir = Path(root).relative_to(base)
                z.writestr(str(rel_dir).replace("\\", "/") + "/", "")
                for fn in files:
                    fp = Path(root) / fn
                    try:
                        if fp.is_symlink() or not fp.is_file():
                            continue
                        size = fp.stat().st_size
                        if total + size > 2 * 1024 ** 3:
                            raise HTTPException(413, "архив больше 2 ГБ")
                        z.write(fp, str(fp.relative_to(base)).replace("\\", "/"))
                        total += size
                    except (PermissionError, OSError):
                        continue

    try:
        await asyncio.to_thread(pack)
    except HTTPException:
        tmp.unlink(missing_ok=True)
        raise
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise HTTPException(500, f"не удалось собрать архив: {e}")
    return FileResponse(tmp, media_type="application/zip", filename=f"{src.name}.zip",
                        headers={"X-Content-Type-Options": "nosniff"},
                        background=BackgroundTask(lambda: tmp.unlink(missing_ok=True)))


# ---------- буфер обмена ПК и скриншот ----------

def _run_ps(cmd: str, stdin_text: str | None = None, timeout: float = 15) -> tuple[int, str, str]:
    """Запуск PowerShell (STA нужен для буфера обмена и WinForms)."""
    ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                      "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    r = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-STA", "-Command", cmd],
                       input=stdin_text, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout, creationflags=0x08000000)
    return r.returncode, r.stdout, r.stderr


@app.get("/api/clipboard")
async def clipboard_get(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Текст из буфера обмена компьютера."""
    p = auth(request, token)
    owner_only(p)
    code, out, err = await asyncio.to_thread(
        _run_ps, "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw")
    if code != 0:
        raise HTTPException(502, (err or "буфер обмена недоступен").strip()[:200])
    return {"ok": True, "text": out[:-1] if out.endswith("\n") else out}


@app.post("/api/clipboard")
async def clipboard_set(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Положить текст в буфер обмена компьютера."""
    p = auth(request, token)
    owner_only(p)
    body = await request.json()
    text = str(body.get("text") or "")
    if len(text) > 200_000:
        raise HTTPException(413, "слишком большой текст")
    cmd = ("[Console]::InputEncoding=[Text.Encoding]::UTF8; $t=[Console]::In.ReadToEnd(); "
           "Set-Clipboard -Value $t")
    code, out, err = await asyncio.to_thread(_run_ps, cmd, text, 15.0)
    if code != 0:
        raise HTTPException(502, (err or "буфер обмена недоступен").strip()[:200])
    return {"ok": True, "len": len(text)}


SHARED_CLIP_FILE = ROOT / ("sharedclip.json" if INSTANCE == "assi" else f"sharedclip-{INSTANCE}.json")
_SHCL_LOCK = threading.Lock()


def _shared_clip_load() -> dict:
    try:
        d = json.loads(SHARED_CLIP_FILE.read_text("utf-8-sig"))
        if isinstance(d, dict):
            return {"text": str(d.get("text") or ""), "by": str(d.get("by") or ""),
                    "ts": int(d.get("ts") or 0)}
    except Exception:
        pass
    return {"text": "", "by": "", "ts": 0}


def _shared_clip_save(text: str, by: str) -> int:
    ts = int(time.time())
    with _SHCL_LOCK:
        tmp = SHARED_CLIP_FILE.with_name(SHARED_CLIP_FILE.name + ".tmp")
        tmp.write_text(json.dumps({"text": text, "by": by, "ts": ts}, ensure_ascii=False), "utf-8")
        tmp.replace(SHARED_CLIP_FILE)
    return ts


@app.get("/api/shared-clip")
async def shared_clip_get(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Общий буфер: один текст на всех (владелец и участники группы)."""
    p = auth(request, token)
    d = _shared_clip_load()
    return {"ok": True, "text": d["text"], "by": d["by"], "ts": d["ts"],
            "you": p.get("name") or "owner"}


@app.post("/api/shared-clip")
async def shared_clip_set(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Положить текст в общий буфер. На ПК владельца он же кладётся в системный буфер."""
    p = auth(request, token)
    body = await request.json()
    text = str(body.get("text") or "")
    if len(text) > 200_000:
        raise HTTPException(413, "слишком большой текст")
    by = p.get("name") or "owner"
    ts = _shared_clip_save(text, by)
    if OWNER:
        try:
            await asyncio.to_thread(
                _run_ps, "[Console]::InputEncoding=[Text.Encoding]::UTF8; $t=[Console]::In.ReadToEnd(); Set-Clipboard -Value $t",
                text, 15.0)
        except Exception:
            pass
    push_bridge_event(f"{by}: {text[:1500]}", "clipboard")
    return {"ok": True, "by": by, "ts": ts, "len": len(text)}


SHOTS_DIR = LOGS / "shots"


@app.post("/api/screenshot")
async def screenshot(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Снимок экрана компьютера по кнопке с телефона."""
    p = auth(request, token)
    owner_only(p)
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    name = "shot-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + ".png"
    path = SHOTS_DIR / name
    cmd = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
           "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen; "
           "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height; "
           "$g=[System.Drawing.Graphics]::FromImage($bmp); "
           "$g.CopyFromScreen($b.Left,$b.Top,0,0,$bmp.Size); $g.Dispose(); "
           f"$bmp.Save('{path}',[System.Drawing.Imaging.ImageFormat]::Png); $bmp.Dispose()")
    code, out, err = await asyncio.to_thread(_run_ps, cmd, None, 20.0)
    if code != 0 or not path.exists():
        raise HTTPException(502, (err or "не удалось снять экран").strip()[:200])
    return {"ok": True, "path": str(path), "name": name, "size": path.stat().st_size}


# ---------- память: Obsidian через мост, быстрые заметки, напоминания ----------

VAULT = Path(os.environ.get("ASSI_VAULT", r"C:\Users\Forni\Assi\хранилище"))
QUICKNOTE_SUB = "Память ИИ/Заметки с телефона"
REMINDERS = ROOT / ("reminders.json" if INSTANCE == "assi" else f"reminders-{INSTANCE}.json")
_REM_LOCK = threading.Lock()
NOTE_MAX = 2 * 1024 * 1024


def _vault_guard(raw: str) -> Path:
    """Путь внутри хранилища Obsidian (относительный или абсолютный); наружу — 403."""
    base = VAULT.resolve()
    raw = (raw or "").strip()
    if not raw:
        return base
    p = Path(raw).expanduser()
    p = (p if p.is_absolute() else base / p).resolve()
    try:
        p.relative_to(base)
    except ValueError:
        raise HTTPException(403, "вне хранилища Obsidian")
    return p


def _vault_rel(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(VAULT.resolve())).replace("\\", "/")
    except Exception:
        return ""


@app.get("/api/vault/list")
async def vault_list(request: Request, path: str = "",
                     token: str | None = Header(default=None, alias="X-Bridge-Token"),
                     t: str | None = None):
    """Папки и .md-заметки Obsidian (только внутри хранилища)."""
    p = auth(request, token or t)
    if not VAULT.is_dir():
        raise HTTPException(503, "хранилище Obsidian не найдено")
    vp = _vault_guard(path)
    if not vp.is_dir():
        raise HTTPException(404, "нет такой папки")
    entries = []
    try:
        for it in vp.iterdir():
            if it.name.startswith("."):
                continue
            try:
                st = it.stat()
                is_dir = it.is_dir()
                if not is_dir and it.suffix.lower() != ".md":
                    continue
                entries.append({"name": it.name, "path": _vault_rel(it), "dir": is_dir,
                                "size": 0 if is_dir else st.st_size, "mtime": int(st.st_mtime)})
            except OSError:
                continue
    except PermissionError:
        raise HTTPException(403, "нет доступа")
    entries.sort(key=lambda e: (not e["dir"], e["name"].casefold()))
    relp = _vault_rel(vp)
    parent = "" if relp in ("", ".") else _vault_rel(vp.parent)
    return {"path": relp, "parent": parent, "entries": entries[:1000]}


@app.get("/api/vault/note")
async def vault_note(request: Request, path: str,
                     token: str | None = Header(default=None, alias="X-Bridge-Token"),
                     t: str | None = None):
    """Текст markdown-заметки из хранилища."""
    p = auth(request, token or t)
    fp = _vault_guard(path)
    if not fp.is_file():
        raise HTTPException(404, "нет такой заметки")
    if fp.suffix.lower() != ".md":
        raise HTTPException(400, "только .md")
    if fp.stat().st_size > NOTE_MAX:
        raise HTTPException(413, "заметка слишком большая")
    text = fp.read_text("utf-8-sig", errors="replace")
    return {"path": _vault_rel(fp), "name": fp.name, "text": text[:NOTE_MAX],
            "mtime": int(fp.stat().st_mtime)}


@app.get("/api/vault/search")
async def vault_search(request: Request, q: str = "", limit: int = 30,
                       token: str | None = Header(default=None, alias="X-Bridge-Token"),
                       t: str | None = None):
    """Поиск по заметкам Obsidian; пустой q — последние изменённые."""
    p = auth(request, token or t)
    if not VAULT.is_dir():
        raise HTTPException(503, "хранилище Obsidian не найдено")
    q = (q or "").strip()
    lim = max(1, min(int(limit or 30), 80))

    def run() -> list[dict]:
        base = VAULT.resolve()
        res: list[dict] = []
        if not q:
            files = []
            for fp in base.rglob("*.md"):
                if ".obsidian" in fp.parts:
                    continue
                try:
                    files.append((fp.stat().st_mtime, fp))
                except OSError:
                    continue
            files.sort(reverse=True)
            for mt, fp in files[:lim]:
                res.append({"path": _vault_rel(fp), "name": fp.name, "snippet": "", "mtime": int(mt)})
            return res
        ql = q.casefold()
        for fp in base.rglob("*.md"):
            if ".obsidian" in fp.parts:
                continue
            try:
                if fp.stat().st_size > NOTE_MAX:
                    continue
                txt = fp.read_text("utf-8-sig", errors="replace")
            except OSError:
                continue
            i = txt.casefold().find(ql)
            if i < 0 and ql not in fp.name.casefold():
                continue
            snip = ""
            if i >= 0:
                a = max(0, i - 60)
                b = min(len(txt), i + len(q) + 90)
                snip = ("…" if a else "") + txt[a:b].replace("\r", " ").replace("\n", " ") + ("…" if b < len(txt) else "")
            res.append({"path": _vault_rel(fp), "name": fp.name, "snippet": snip, "mtime": int(fp.stat().st_mtime)})
            if len(res) >= lim:
                break
        return res

    return {"q": q, "items": await asyncio.to_thread(run)}


@app.post("/api/vault/quick")
async def vault_quick(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Быстрая заметка с телефона — строка с временем в дневную заметку «Заметки с телефона»."""
    p = auth(request, token)
    owner_only(p)
    body = await request.json()
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "пусто")
    if len(text) > 20_000:
        raise HTTPException(413, "слишком длинно")
    now = datetime.datetime.now()
    rel = f"{QUICKNOTE_SUB}/{now.strftime('%Y-%m-%d')}.md"
    fp = _vault_guard(rel)
    fp.parent.mkdir(parents=True, exist_ok=True)
    new = not fp.exists()
    body_text = text.replace("\r\n", "\n").replace("\r", "\n")
    with fp.open("a", encoding="utf-8") as f:
        if new:
            f.write(f"# Заметки с телефона — {now.strftime('%Y-%m-%d')}\n\n")
        f.write(f"- {now.strftime('%H:%M')} — " + body_text.replace("\n", "\n  ") + "\n")
    return {"ok": True, "path": _vault_rel(fp), "name": fp.name}


def _rem_load() -> list[dict]:
    if not REMINDERS.exists():
        return []
    try:
        d = json.loads(REMINDERS.read_text("utf-8-sig"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _rem_save(items: list[dict]) -> None:
    tmp = REMINDERS.with_name(REMINDERS.name + ".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(REMINDERS)


def _rem_text(r: dict) -> dict:
    due = float(r.get("due") or 0)
    return {"id": r.get("id"), "text": r.get("text", ""), "due": due,
            "due_text": datetime.datetime.fromtimestamp(due).strftime("%d.%m %H:%M"),
            "done": bool(r.get("done"))}


@app.get("/api/reminders")
async def reminders_list(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    auth(request, token)
    now = time.time()
    with _REM_LOCK:
        items = [r for r in _rem_load() if not r.get("done") or float(r.get("due") or 0) > now - 86400]
    items.sort(key=lambda r: float(r.get("due") or 0))
    return {"now": now, "items": [_rem_text(r) for r in items]}


@app.post("/api/reminders")
async def reminders_add(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Напоминание: {text, in_min} или {text, due} (unix-время, сек)."""
    auth(request, token)
    body = await request.json()
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "пусто")
    try:
        if body.get("due"):
            due = float(body["due"])
        else:
            in_min = float(body.get("in_min") or 0)
            if in_min <= 0:
                raise HTTPException(400, "нужно время")
            due = time.time() + in_min * 60
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "плохое время")
    if due < time.time() - 5:
        raise HTTPException(400, "время уже прошло")
    rid = "r" + secrets.token_hex(4)
    with _REM_LOCK:
        items = _rem_load()
        if len(items) >= 200:
            raise HTTPException(413, "слишком много напоминаний")
        items.append({"id": rid, "text": text[:500], "due": due, "done": False})
        _rem_save(items)
    return {"ok": True, "id": rid, "due": due,
            "due_text": datetime.datetime.fromtimestamp(due).strftime("%d.%m %H:%M")}


@app.delete("/api/reminders/{rid}")
async def reminders_del(rid: str, request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token")):
    auth(request, token)
    with _REM_LOCK:
        items = _rem_load()
        left = [r for r in items if r.get("id") != rid]
        _rem_save(left)
    return {"ok": True, "removed": len(items) - len(left)}


async def _reminder_loop() -> None:
    """Раз в 15 с проверяет напоминания; сработавшее уходит в SSE-поток телефона."""
    await asyncio.sleep(10)
    while True:
        try:
            now = time.time()
            fired: list[dict] = []
            with _REM_LOCK:
                items = _rem_load()
                changed = False
                kept = []
                for r in items:
                    due = float(r.get("due") or 0)
                    if not r.get("done") and due <= now:
                        r["done"] = True
                        changed = True
                        fired.append(r)
                    if r.get("done") and due < now - 3 * 86400:
                        changed = True
                        continue
                    kept.append(r)
                if changed:
                    _rem_save(kept)
            for r in fired:
                push_bridge_event("⏰ " + str(r.get("text") or ""), "reminder")
        except Exception as e:
            logc_local(f"reminder loop: {e}")
        await asyncio.sleep(15)


@app.post("/api/share")
async def share_add(request: Request, file: UploadFile = File(...),
                    token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Компьютер → телефон: файл кладётся в очередь, приложение забирает его само."""
    p = auth(request, token)
    owner_only(p)
    SHARE_DIR.mkdir(parents=True, exist_ok=True)
    sid = uuid.uuid4().hex[:12]
    name = Path(file.filename or "file").name
    target = SHARE_DIR / f"{sid}__{name}"
    with target.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    item = {"id": sid, "name": name, "size": target.stat().st_size,
            "size_text": _human_size(target.stat().st_size), "ts": int(time.time())}
    state.setdefault("share", []).append(item)
    save_state()
    return {"ok": True, **item}


@app.get("/api/share")
async def share_list(request: Request, token: str | None = Header(default=None, alias="X-Bridge-Token"),
                     t: str | None = None):
    p = auth(request, token or t)
    owner_only(p)
    items = [it for it in state.get("share", []) if (SHARE_DIR / f"{it['id']}__{it['name']}").exists()]
    return {"items": items}


@app.get("/api/share/{sid}")
async def share_get(sid: str, request: Request, t: str | None = None,
                    token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token or t)
    owner_only(p)
    for it in state.get("share", []):
        if it["id"] == sid:
            p = SHARE_DIR / f"{sid}__{it['name']}"
            if p.is_file():
                return FileResponse(p, filename=it["name"],
                                    headers={"X-Content-Type-Options": "nosniff"})
    raise HTTPException(404, "нет файла")


@app.post("/api/share/{sid}/ack")
async def share_ack(sid: str, request: Request,
                    token: str | None = Header(default=None, alias="X-Bridge-Token")):
    p = auth(request, token)
    owner_only(p)
    kept = []
    for it in state.get("share", []):
        if it["id"] == sid:
            try:
                (SHARE_DIR / f"{sid}__{it['name']}").unlink(missing_ok=True)
            except OSError:
                pass
            continue
        kept.append(it)
    state["share"] = kept
    save_state()
    return {"ok": True}


@app.post("/api/upload")
async def upload(request: Request, file: UploadFile = File(...), token: str | None = Header(default=None, alias="X-Bridge-Token")):
    auth(request, token)
    day = INBOX / datetime.date.today().isoformat()
    day.mkdir(parents=True, exist_ok=True)
    name = Path(file.filename or "file").name
    dst = day / name
    i = 1
    while dst.exists():
        dst = day / f"{Path(name).stem}-{i}{Path(name).suffix}"
        i += 1
    with dst.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    return {"path": str(dst), "name": dst.name, "size": dst.stat().st_size,
            "media": MEDIA.get(dst.suffix.lower())}


_whisper = None


@app.post("/api/transcribe")
async def transcribe(request: Request, file: UploadFile = File(...), seconds: str | None = Form(default=None),
                     token: str | None = Header(default=None, alias="X-Bridge-Token")):
    auth(request, token)
    global _whisper
    if _whisper is None:
        from faster_whisper import WhisperModel
        _whisper = WhisperModel("small", device="cpu", compute_type="int8")
    # имя файла санитизируем (без .name путь с ..\ выносит запись вне каталога) + uuid от коллизий
    tmp = Path(tempfile.gettempdir()) / f"voice-{uuid.uuid4().hex}-{Path(file.filename or 'a.webm').name}"
    with tmp.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    try:
        segments, info = _whisper.transcribe(str(tmp), language="ru", vad_filter=True)
        text = " ".join(s.text.strip() for s in segments).strip()
        line = (f"{datetime.datetime.now().isoformat(timespec='seconds')} voice: client={seconds}s "
                f"audio={getattr(info, 'duration', 0):.1f}s vad={getattr(info, 'duration_after_vad', 0):.1f}s "
                f"bytes={tmp.stat().st_size} chars={len(text)}\n")
        with CLIENT_LOG.open("a", encoding="utf-8") as f:
            f.write(line)
    finally:
        tmp.unlink(missing_ok=True)
    return {"text": text}


@app.get("/")
async def index():
    # HTML не кэшируем: интерфейс обновляется с сервера, а WebView любит держать старую копию
    return FileResponse(ROOT / "static" / "index.html",
                        headers={"Cache-Control": "no-store, must-revalidate"})


FRONT = ROOT.parent
APK_PATHS = [
    FRONT / "apk" / "dist" / "app-release-signed.apk",
    FRONT / "apk" / "app" / "build" / "outputs" / "apk" / "release" / "app-release.apk",
]
APK_PATH = next((p for p in APK_PATHS if p.exists()), APK_PATHS[-1])
# постоянная ссылка на свежий APK в GitHub Releases (dist/ не в репозитории, у нового пользователя локального файла нет)
APK_RELEASE_URL = "https://github.com/F0RN1/assi-app/releases/latest/download/app-release.apk"


@app.api_route("/apk", methods=["GET", "HEAD"])
async def apk():
    """Свежий APK — чтобы ставить приложение на телефон без кабеля."""
    if not APK_PATH.exists():
        return RedirectResponse(APK_RELEASE_URL, status_code=302)
    return FileResponse(APK_PATH, filename="assi.apk", media_type="application/vnd.android.package-archive")


HUB_CSS = """
:root{
  --bg:#0a0a0c; --surface:#101216; --surface-2:#15181e; --line:rgba(255,255,255,.08);
  --text:#e8edf5; --muted:#7c8798; --lime:#bbf351; --cyan:#00bcff; --red:#ff5f57;
  --mono:"Cascadia Mono","Source Code Pro",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --sans:"Inter",-apple-system,"Segoe UI",Roboto,ui-sans-serif,sans-serif;
}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(1200px 500px at 50% -180px,#151a14,transparent 70%),var(--bg);
  color:var(--text);font:400 15px/1.55 var(--sans);-webkit-font-smoothing:antialiased;padding:28px 20px 56px}
.wrap{max-width:900px;margin:0 auto}
header{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-bottom:26px;flex-wrap:wrap}
h1{margin:0;font:600 26px/1.15 var(--mono);letter-spacing:-.02em}
h1 .dot{color:var(--lime)}
.sub{margin:6px 0 0;color:var(--muted);font:12px/1.4 var(--mono);letter-spacing:.06em;text-transform:uppercase}
.btn{display:inline-flex;align-items:center;gap:8px;min-height:40px;padding:0 16px;border-radius:10px;
  border:1px solid var(--line);background:var(--surface);color:var(--text);font:500 13px/1 var(--mono);
  text-decoration:none;cursor:pointer;transition:background .16s ease,border-color .16s ease,transform .16s ease}
.btn:hover{background:var(--surface-2);border-color:rgba(255,255,255,.16)}
.btn:active{transform:translateY(1px)}
.btn:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
.btn.primary{background:var(--lime);border-color:var(--lime);color:#0a0a0c;font-weight:600}
.btn.primary:hover{filter:brightness(1.06);background:var(--lime)}
.btn svg{width:16px;height:16px;flex:none}
.grid{display:grid;gap:14px;grid-template-columns:1fr}
@media(min-width:780px){.grid{grid-template-columns:1fr 1fr}}
.card{background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:18px;
  display:flex;flex-direction:column;gap:14px}
.card .top{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.name{font:600 14px/1 var(--mono);letter-spacing:.1em;text-transform:uppercase}
.pill{display:inline-flex;align-items:center;gap:6px;padding:4px 9px;border-radius:999px;
  font:500 11px/1 var(--mono);letter-spacing:.04em;border:1px solid transparent}
.pill i{width:6px;height:6px;border-radius:50%;background:currentColor;display:block}
.pill.ok{color:var(--lime);background:rgba(187,243,81,.1);border-color:rgba(187,243,81,.25)}
.pill.bad{color:var(--red);background:rgba(255,95,87,.1);border-color:rgba(255,95,87,.25)}
.port{margin-left:auto;color:var(--muted);font:12px/1 var(--mono)}
.field{display:flex;flex-direction:column;gap:5px}
.k{color:var(--muted);font:11px/1 var(--mono);letter-spacing:.08em;text-transform:uppercase}
.val{font:13px/1.5 var(--mono);word-break:break-all;color:var(--cyan)}
.mask{color:var(--muted);letter-spacing:.12em}
.acts{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.mini{min-height:32px;padding:0 10px;font-size:12px;border-radius:8px}
.qr{display:none;align-items:center;gap:14px;padding:12px;background:#fff;border-radius:12px;color:#0a0a0c}
.qr.on{display:flex}
.qr svg{width:132px;height:132px;display:block}
.qr .cap{font:12px/1.45 var(--mono);color:#0a0a0c}
footer{margin-top:26px;padding-top:18px;border-top:1px solid var(--line);color:var(--muted);font:12px/1.7 var(--mono)}
footer b{color:var(--text);font-weight:500}
.toast{position:fixed;left:50%;bottom:24px;transform:translate(-50%,16px);opacity:0;pointer-events:none;
  background:var(--lime);color:#0a0a0c;font:600 12px/1 var(--mono);padding:10px 16px;border-radius:999px;
  transition:opacity .18s ease,transform .18s ease}
.toast.on{opacity:1;transform:translate(-50%,0)}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
"""

HUB_JS = """
const toast=(t)=>{const el=document.getElementById('toast');el.textContent=t;el.classList.add('on');
  clearTimeout(window._tt);window._tt=setTimeout(()=>el.classList.remove('on'),1400)};
document.querySelectorAll('[data-copy]').forEach(b=>b.addEventListener('click',async()=>{
  const v=b.getAttribute('data-copy');
  try{await navigator.clipboard.writeText(v);}catch(_){
    const ta=document.createElement('textarea');ta.value=v;document.body.appendChild(ta);
    ta.select();document.execCommand('copy');ta.remove();
  }
  toast('скопировано');
}));
document.querySelectorAll('[data-reveal]').forEach(b=>b.addEventListener('click',()=>{
  const el=document.getElementById(b.getAttribute('data-reveal'));
  const full=el.getAttribute('data-token')||'';
  const hide=!el.classList.contains('mask');
  el.textContent = hide ? '•'.repeat(Math.min(full.length,20)) : full;
  el.classList.toggle('mask', hide);
  b.textContent = hide ? 'показать' : 'скрыть';
}));
document.querySelectorAll('[data-qr]').forEach(b=>b.addEventListener('click',()=>{
  const el=document.getElementById(b.getAttribute('data-qr'));el.classList.toggle('on');
}));
"""

HUB_UPD_JS = """
(function(){
  var b = document.getElementById('updchk'), out = document.getElementById('updres');
  if (!b) return;
  function tok() {
    var e = document.querySelector('.mask[data-token], [data-token]');
    return e ? (e.getAttribute('data-token') || '') : '';
  }
  function jfetch(method) {
    return fetch('/api/update', { method: method, headers: { 'X-Bridge-Token': tok() } }).then(function(r){ return r.json(); });
  }
  b.addEventListener('click', function(){
    b.disabled = true; out.textContent = 'проверяю…';
    jfetch('GET').then(function(j){
      if (j.available) {
        out.innerHTML = 'доступно ' + j.latest + ' (сейчас ' + j.current + ') ';
        var g = document.createElement('button');
        g.className = 'btn mini primary'; g.type = 'button'; g.textContent = 'обновить';
        g.onclick = function(){
          out.textContent = 'скачиваю и ставлю ' + j.latest + '…';
          jfetch('POST').then(function(x){
            out.textContent = x.ok ? (x.updated ? 'обновлено до ' + x.latest + ' — мост перезапускается…' : 'уже последняя версия')
                                   : ('ошибка: ' + (x.error || ''));
          }).catch(function(e){ out.textContent = 'ошибка: ' + e; });
        };
        out.appendChild(g);
      } else {
        out.textContent = j.latest ? ('последняя версия (' + j.current + ')') : ('не удалось узнать, сейчас ' + j.current);
      }
      b.disabled = false;
    }).catch(function(e){ out.textContent = 'ошибка: ' + e; b.disabled = false; });
  });
})();
(function(){
  document.querySelectorAll('[data-pc]').forEach(function(b){
    b.addEventListener('click', function(){
      var u = b.getAttribute('data-pc');
      if (u) window.open(u, 'assi_pc_window', 'width=1150,height=880,menubar=no,toolbar=no');
    });
  });
})();
"""

HUB_SET_JS = """
(function(){
  var sel = document.getElementById('agset'), out = document.getElementById('agres');
  if (!sel) return;
  function tok() {
    var e = document.querySelector('.mask[data-token], [data-token]');
    return e ? (e.getAttribute('data-token') || '') : '';
  }
  fetch('/api/settings', {headers: {'X-Bridge-Token': tok()}}).then(function(r){ return r.json(); }).then(function(j){
    if (!j || !j.agents) return;
    sel.innerHTML = '';
    j.agents.forEach(function(a){
      var o = document.createElement('option');
      o.value = a; o.textContent = a; if (a === j.agent) o.selected = true;
      sel.appendChild(o);
    });
  }).catch(function(){});
  sel.addEventListener('change', function(){
    if (out) out.textContent = 'сохраняю…';
    fetch('/api/settings', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Bridge-Token': tok()},
                            body: JSON.stringify({agent: sel.value})})
      .then(function(r){ return r.json(); })
      .then(function(j){ if (out) out.textContent = j.ok ? ('сохранено: ' + j.agent) : ('ошибка: ' + (j.detail || '')); })
      .catch(function(e){ if (out) out.textContent = 'ошибка: ' + e; });
  });
})();
"""

COPY_ICON = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" '
             'stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="11" height="11" rx="2"/>'
             '<path d="M5 15V5a2 2 0 0 1 2-2h8"/></svg>')
OPEN_ICON = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" '
             'stroke-linecap="round" stroke-linejoin="round"><path d="M14 4h6v6"/><path d="M20 4 10 14"/>'
             '<path d="M18 14v4a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4"/></svg>')
APK_ICON = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" '
            'stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12"/><path d="m7 10 5 5 5-5"/>'
            '<path d="M5 21h14"/></svg>')


def qr_svg(data: str) -> str:
    """QR-код локально, без обращения к внешним сервисам (токен никуда не уходит)."""
    try:
        import segno
        return segno.make(data, error="m").svg_inline(scale=4, border=2,
                                                      dark="#0a0a0c", light="#ffffff")
    except Exception:
        return ""


def hub_instances() -> list[dict]:
    """Все мосты на этом ПК: адрес, токен, состояние. Страница открывается только владельцу."""
    found = []
    for p in sorted(ROOT.glob("bridge*.json")):
        try:
            st = json.loads(p.read_text("utf-8-sig"))
        except Exception:
            continue
        for k in SECRET_KEYS:
            if isinstance(st.get(k), str) and st[k]:
                st[k] = dpapi.unprotect(st[k])
        name = "assi" if p.name == "bridge.json" else p.stem.split("-", 1)[1]
        found.append({"name": name, "st": st})
    found.sort(key=lambda x: (x["name"] != INSTANCE, x["name"]))
    return found


def _is_owner_request(request: Request, token: str | None = None,
                      t: str | None = None) -> bool:
    """Владелец — это localhost или тот, кто знает токен своего моста."""
    host = request.client.host if request.client else ""
    if host in ("127.0.0.1", "::1", "localhost"):
        return True
    given = (token or t or request.query_params.get("token") or request.query_params.get("t")
             or request.cookies.get(COOKIE_NAME) or "")
    return bool(given) and secrets.compare_digest(given, TOKEN)


HUB_GROUP_JS = """
(function(){
  var body=document.getElementById('gbody'), st=document.getElementById('gstate');
  if(!body) return;
  function tok(){ var e=document.querySelector('[data-token]'); return e?e.getAttribute('data-token')||'':''; }
  function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g, function(c){
    return c==='&'?'&amp;':c==='<'?'&lt;':c==='>'?'&gt;':c==='"'?'&quot;':'&#39;'; }); }
  function api(method, url, data){
    var o={method:method, headers:{'X-Bridge-Token':tok()}};
    if(data!==undefined){ o.headers['Content-Type']='application/json'; o.body=JSON.stringify(data); }
    return fetch(url,o).then(function(r){
      return r.json().then(function(j){ if(!r.ok) throw new Error(j.detail||('HTTP '+r.status)); return j; },
        function(){ throw new Error('HTTP '+r.status); });
    });
  }
  function toast2(t){ var el=document.getElementById('toast'); if(el){ el.textContent=t; el.classList.add('on'); clearTimeout(window._gt); window._gt=setTimeout(function(){el.classList.remove('on');},1600);} }
  window.gCopy=function(v){ if(!v) return; if(navigator.clipboard) navigator.clipboard.writeText(v).catch(function(){}); toast2('скопировано'); };
  var IN='background:#1a1a20;color:inherit;border:1px solid #333;border-radius:6px;padding:4px 8px;font:inherit';
  function render(){
    api('GET','/api/group').then(function(j){
      if(!j.exists){
        st.className='pill'; st.innerHTML='<i></i>не создана';
        body.innerHTML='<p>Группы пока нет. Создай — появится общий токен, личные токены участников и песочницы.</p>'+
          '<button class="btn mini primary" type="button" onclick="gCreate()">создать группу</button>';
        return;
      }
      st.className='pill ok'; st.innerHTML='<i></i>'+esc(j.name);
      var h='', me=j.me||{};
      if(j.is_owner){
        h+='<div class="field"><span class="k">групповой токен</span><span class="val"><code>'+esc(j.group_token)+'</code> '+
           '<button class="btn mini" type="button" onclick="gCopy(\\''+esc(j.group_token)+'\\')">копировать</button> '+
           '<button class="btn mini" type="button" onclick="gRotate()">сменить</button></span></div>';
        h+='<table style="border-collapse:collapse;margin:8px 0;font:13px/1.5 var(--mono)"><tr><th style="text-align:left;padding:2px 8px 2px 0">участник</th><th style="text-align:left;padding:2px 8px 2px 0">личный токен</th><th style="text-align:left;padding:2px 8px 2px 0">песочница</th><th style="text-align:left;padding:2px 8px 2px 0">ПК</th><th></th></tr>';
        (j.members||[]).forEach(function(m){
          if(m.role==='owner'){
            h+='<tr><td style="padding:2px 8px 2px 0">'+esc(m.name)+' <span style="color:var(--muted)">(владелец)</span></td><td colspan="4"></td></tr>';
            return;
          }
          h+='<tr><td style="padding:2px 8px 2px 0">'+esc(m.name)+'</td>'+
             '<td style="padding:2px 8px 2px 0"><code>'+esc(m.token)+'</code> <button class="btn mini" type="button" onclick="gCopy(\\''+esc(m.token)+'\\')">копировать</button> '+
             '<button class="btn mini" type="button" title="ссылка-код с групповым токеном и именем" onclick="gCopy(\\''+esc(location.origin+'/#token='+j.group_token+'&name='+m.name)+'\\')">код</button></td>'+
             '<td style="padding:2px 8px 2px 0;color:var(--muted)">'+esc(m.sandbox)+'</td>'+
             '<td style="padding:2px 8px 2px 0"><label><input type="checkbox" '+(m.allow_pc?'checked':'')+' onchange="gPc(\\''+esc(m.name)+'\\',this.checked)"> разрешить</label></td>'+
             '<td><button class="btn mini" type="button" onclick="gKick(\\''+esc(m.name)+'\\')">выгнать</button></td></tr>';
        });
        h+='</table>';
        h+='<div style="margin:8px 0"><input id="gname" placeholder="имя участника (латиница)" style="'+IN+'"> '+
           '<button class="btn mini primary" type="button" onclick="gAdd()">добавить участника</button></div>';
      } else {
        h+='<div style="color:var(--muted)">Ты в группе как <b>'+esc(me.name||'guest')+'</b>. Песочница: <code>'+esc(me.sandbox||'')+'</code>. Доступ к ПК: '+(me.allow_pc?'разрешён':'только песочница')+'.</div>';
      }
      h+='<div style="margin-top:14px"><b>Пул API-ключей</b> <span style="color:var(--muted)">(добровольно; использование пишется в журнал группы)</span>';
      var ks=j.keys||[];
      if(!ks.length) h+='<div style="color:var(--muted)">пусто</div>';
      ks.forEach(function(k){
        h+='<div class="field"><span class="val">'+esc(k.name)+' · '+esc(k.provider||'?')+' · <code>'+esc(k.masked)+'</code> · от '+esc(k.by)+' '+
           '<button class="btn mini" type="button" onclick="gKeyDel(\\''+esc(k.id)+'\\')">удалить</button></span></div>';
      });
      h+='<div style="margin-top:8px"><input id="gkname" placeholder="название" style="'+IN+'"> <input id="gkprov" placeholder="провайдер" style="'+IN+'"> <input id="gkkey" placeholder="API-ключ" style="'+IN+'"> <button class="btn mini primary" type="button" onclick="gKeyAdd()">отдать в пул</button></div></div>';
      h+='<div style="margin-top:14px"><b>Одобренные модели</b> <span style="color:var(--muted)">(запасные после бесплатных и локальных)</span>';
      var ms=j.models||[];
      if(!ms.length) h+='<div style="color:var(--muted)">пусто</div>';
      ms.forEach(function(m){
        h+='<div class="field"><span class="val"><code>'+esc(m.providerID)+'/'+esc(m.id)+'</code> · от '+esc(m.by)+' <button class="btn mini" type="button" onclick="gModelDel(\\''+esc(m.providerID)+'\\',\\''+esc(m.id)+'\\')">убрать</button></span></div>';
      });
      h+='<div style="margin-top:8px"><input id="gmprov" placeholder="провайдер (openai, zai...)" style="'+IN+'"> <input id="gmmodel" placeholder="id модели" style="'+IN+'"> <button class="btn mini primary" type="button" onclick="gModelAdd()">одобрить</button></div></div>';
      body.innerHTML=h;
    }).catch(function(e){ st.className='pill bad'; st.innerHTML='<i></i>ошибка'; body.textContent=String(e.message||e); });
  }
  window.gCreate=function(){ api('POST','/api/group',{name:'Группа'}).then(render).catch(function(e){toast2(e.message);}); };
  window.gRotate=function(){ if(!confirm('Сменить групповой токен? Старый перестанет работать у всех.')) return;
    api('POST','/api/group/rotate',{}).then(function(){toast2('токен сменён'); render();}).catch(function(e){toast2(e.message);}); };
  window.gAdd=function(){ var el=document.getElementById('gname'); var n=el?el.value.trim():''; if(!n) return;
    api('POST','/api/group/members',{name:n}).then(function(r){ toast2('добавлен '+r.name); render(); }).catch(function(e){toast2(e.message);}); };
  window.gKick=function(n){ if(!confirm('Выгнать '+n+'? Групповой токен сменится у всех.')) return;
    api('DELETE','/api/group/members/'+encodeURIComponent(n)).then(function(){toast2('выгнан'); render();}).catch(function(e){toast2(e.message);}); };
  window.gPc=function(n,on){ api('POST','/api/group/members/'+encodeURIComponent(n)+'/pc',{allow:!!on}).then(function(){toast2(n+': '+ (on?'ПК разрешён':'только песочница'));}).catch(function(e){toast2(e.message);}); };
  window.gKeyAdd=function(){ var g=function(id){var e=document.getElementById(id);return e?e.value.trim():'';};
    var name=g('gkname'), prov=g('gkprov'), key=g('gkkey'); if(!key){toast2('нужен ключ');return;}
    api('POST','/api/group/keys',{name:name,provider:prov,key:key}).then(function(){toast2('ключ в пуле'); render();}).catch(function(e){toast2(e.message);}); };
  window.gKeyDel=function(id){ if(!confirm('Удалить ключ из пула?')) return;
    api('DELETE','/api/group/keys/'+encodeURIComponent(id)).then(function(){toast2('удалён'); render();}).catch(function(e){toast2(e.message);}); };
  window.gModelAdd=function(){ var g=function(id){var e=document.getElementById(id);return e?e.value.trim():'';};
    var prov=g('gmprov'), mid=g('gmmodel'); if(!prov||!mid){toast2('нужны провайдер и модель');return;}
    api('POST','/api/group/models',{providerID:prov,id:mid}).then(function(){toast2('модель одобрена'); render();}).catch(function(e){toast2(e.message);}); };
  window.gModelDel=function(prov,mid){ if(!confirm('Убрать модель из группы?')) return;
    api('POST','/api/group/models/remove',{providerID:prov,id:mid}).then(function(){toast2('убрана'); render();}).catch(function(e){toast2(e.message);}); };
  render();
})();
"""


# --- Расход токенов (OpenCode) --------------------------------------------

def _usage_num(v) -> int:
    try:
        return int(v or 0)
    except Exception:
        return 0


async def _usage_stats(period: str = "today") -> dict:
    """Статистика OpenCode за период: today | 7d | 30d | all."""
    await ensure_server()
    now = datetime.datetime.now()
    if period == "all":
        params = {"tools": "none"}
    else:
        days = {"today": 0, "7d": 7, "30d": 30}.get(period, 0)
        start = (now.replace(hour=0, minute=0, second=0, microsecond=0) if days == 0
                 else now - datetime.timedelta(days=days))
        params = {"from": str(int(start.timestamp() * 1000)),
                  "to": str(int(now.timestamp() * 1000)), "tools": "none"}
    r = await api.get("/api/experimental/session/stats", params=params, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"stats {r.status_code}")
    d = r.json().get("data") or {}
    tk = d.get("tokens") or {}
    cache = tk.get("cache") or {}
    inp, out, rea = _usage_num(tk.get("input")), _usage_num(tk.get("output")), _usage_num(tk.get("reasoning"))
    cr, cw = _usage_num(cache.get("read")), _usage_num(cache.get("write"))
    models = []
    for m in (d.get("models") or [])[:8]:
        mr = m.get("model") or {}
        mt = m.get("tokens") or {}
        mc = mt.get("cache") or {}
        models.append({"providerID": mr.get("providerID"), "id": mr.get("id"),
                       "variant": mr.get("variant"), "steps": _usage_num(m.get("steps")),
                       "input": _usage_num(mt.get("input")), "output": _usage_num(mt.get("output")),
                       "reasoning": _usage_num(mt.get("reasoning")),
                       "cache_read": _usage_num(mc.get("read")), "cost": m.get("cost") or 0})
    return {"period": period, "sessions": d.get("sessions", 0), "subagents": d.get("subagents", 0),
            "prompts": d.get("prompts", 0), "steps": d.get("steps", 0),
            "tokens": {"input": inp, "output": out, "reasoning": rea,
                       "cache_read": cr, "cache_write": cw, "total": inp + out + rea + cw},
            "cost": d.get("cost") or 0,
            "activity": d.get("activity") or [], "models": models}


@app.get("/api/usage")
async def usage(request: Request, period: str = "today",
                token: str | None = Header(default=None, alias="X-Bridge-Token")):
    """Расход токенов OpenCode: today / 7d / 30d / all (+ лимиты, если OpenCode их отдаёт)."""
    p = auth(request, token)
    if period not in ("today", "7d", "30d", "all"):
        raise HTTPException(400, "period: today|7d|30d|all")
    try:
        res = await _usage_stats(period)
    except Exception as e:
        raise HTTPException(502, f"usage: {e}")
    limits = None
    try:
        r = await api.get("/api/experimental/usage/limits", timeout=6)
        if r.status_code == 200:
            limits = (r.json() or {}).get("data")
    except Exception:
        pass
    res["ok"] = True
    res["limits"] = limits
    if not p.get("owner"):
        res.pop("limits", None)
        res.pop("models", None)
        res.pop("activity", None)
    return res


HUB_USAGE_JS = """
(function(){
  var out = document.getElementById('useout');
  if (!out) return;
  var per = 'today';
  function tok(){ var e = document.querySelector('[data-token]'); return e ? (e.getAttribute('data-token') || '') : ''; }
  function fmt(n){ n = Number(n || 0);
    if (n >= 1e9) return (n / 1e9).toFixed(2) + ' млрд';
    if (n >= 1e6) return (n / 1e6).toFixed(2) + ' млн';
    if (n >= 1e3) return (n / 1e3).toFixed(1) + ' тыс';
    return String(n); }
  function esc(s){ return String(s == null ? '' : s).replace(/[&<>"]/g, function(c){ return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }
  function render(j){
    if (!j || !j.ok) { out.textContent = 'не удалось получить расход'; return; }
    var t = j.tokens || {};
    var label = {today:'сегодня', '7d':'7 дней', '30d':'30 дней', all:'всё время'}[j.period] || j.period;
    var h = '<b>' + label + ':</b> вход ' + fmt(t.input) + ' · выход ' + fmt(t.output) +
      ' · reasoning ' + fmt(t.reasoning) + ' · кэш ' + fmt(t.cache_read) +
      '<br>шагов ' + (j.steps || 0) + ' · промптов ' + (j.prompts || 0) +
      ' · сессий ' + (j.sessions || 0) + ' · субагентов ' + (j.subagents || 0) +
      ' · стоимость ' + (j.cost ? ('$' + j.cost) : '0 (бесплатные)');
    if (j.limits && j.limits.go) {
      var g = j.limits.go;
      function m(x){ return x ? (Math.round(x.percent) + '%' + (x.limited ? ' (лимит)' : '')) : '?'; }
      h += '<br><b>лимиты OpenCode Go:</b> скользящий ' + m(g.rolling) + ' · недельный ' + m(g.weekly) + ' · месячный ' + m(g.monthly);
    } else {
      h += '<br><span style="color:var(--muted)">лимиты бесплатных моделей OpenCode через API не отдаются — ориентир: шаги/промпты/токены выше; при исчерпании придёт ошибка refusal.</span>';
    }
    if (j.models && j.models.length) {
      h += '<br><b>по моделям:</b><br>' + j.models.map(function(m){
        return '· ' + esc((m.providerID || '?') + '/' + (m.id || '?')) + (m.variant ? (' [' + esc(m.variant) + ']') : '') +
          ' — шагов ' + (m.steps || 0) + ', вход ' + fmt(m.input) + ', выход ' + fmt(m.output) + ', reasoning ' + fmt(m.reasoning);
      }).join('<br>');
    }
    out.innerHTML = h;
  }
  function load(){
    out.textContent = 'считаю…';
    fetch('/api/usage?period=' + encodeURIComponent(per), { headers: { 'X-Bridge-Token': tok() } })
      .then(function(r){ return r.json(); })
      .then(render)
      .catch(function(e){ out.textContent = 'ошибка: ' + e; });
  }
  document.querySelectorAll('[data-use]').forEach(function(b){
    b.addEventListener('click', function(){ per = b.getAttribute('data-use') || 'today'; load(); });
  });
  load();
})();
"""


@app.get("/local")
async def local_info(request: Request, token: str | None = None, t: str | None = None):
    """Служебная страница владельца: все мосты, токены, QR. Только экземпляр assi и только по токену или с localhost."""
    if not OWNER:
        raise HTTPException(404, "not found")
    if not _is_owner_request(request, token, t):
        # Ссылка вида /local#token=…: фрагмент сервер не видит — отдаём пустую страницу,
        # она меняет токен на cookie и перезагружает /local (тот же приём, что на главной).
        return HTMLResponse("""<!doctype html><meta charset="utf-8"><title>Assi Hub</title>
<script>
if (location.hash.indexOf('token=') >= 0) {
  var _t = location.hash.slice(location.hash.indexOf('token=') + 6).split('&')[0];
  fetch('/api/auth', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({token:_t})})
    .then(function(r){ if (r.ok) location.replace('/local'); else document.body.textContent = '404 Not Found'; })
    .catch(function(){ document.body.textContent = '404 Not Found'; });
} else { document.body.textContent = '404 Not Found'; }
</script>""")

    from html import escape
    cards = []
    for item in hub_instances():
        st = item["st"]
        name = escape(item["name"])
        pub = (st.get("public_url") or "").rstrip("/")
        port = st.get("port") or (8787 if item["name"] == "assi" else "")
        tok = st.get("token") or ""
        link = f"{pub}/#token={tok}" if pub and tok else ""
        code = link or (f"http://127.0.0.1:{port}/#token={tok}" if tok else "")
        alive = False
        if port:
            try:
                async with httpx.AsyncClient(timeout=2) as hc:
                    r = await hc.get(f"http://127.0.0.1:{port}/api/ping")
                    alive = r.status_code == 200 and '"ok"' in r.text
            except Exception:
                alive = False
        pill = ('<span class="pill ok"><i></i>отвечает</span>' if alive
                else '<span class="pill bad"><i></i>не отвечает</span>')
        qr_id = "qr-" + item["name"]
        cards.append(f"""
        <article class="card">
          <div class="top">
            <span class="name">{name}</span>{pill}
            <span class="port">{'порт ' + str(port) if port else ''}</span>
          </div>
          <div class="field"><span class="k">адрес сервера</span>
            <span class="val">{escape(pub or '—')}</span></div>
          <div class="field"><span class="k">токен</span>
            <span class="val"><span id="tok-{name}" class="mask" data-token="{escape(tok)}">{'•' * 14}</span></span></div>
          <div class="field"><span class="k">код подключения</span>
            <span class="val">{escape(code or '—')}</span></div>
          <div class="acts">
            <button class="btn mini" data-reveal="tok-{name}" type="button">показать</button>
            <button class="btn mini" data-copy="{escape(code or tok)}" type="button">{COPY_ICON}скопировать код</button>
            {f'<button class="btn mini" data-pc="{escape(code)}" type="button">окно чата на ПК</button>' if code else ''}
            {f'<a class="btn mini primary" href="{escape(link)}" target="_blank" rel="noopener">{OPEN_ICON}открыть чат</a>' if link else ''}
            {f'<button class="btn mini" data-qr="{qr_id}" type="button">QR</button>' if link else ''}
          </div>
          {f'<div class="qr" id="{qr_id}">{qr_svg(link)}<div class="cap">наведи камеру телефона —<br>страница откроется с токеном</div></div>' if link else ''}
        </article>""")

    apk_note = ""
    if APK_PATH.exists():
        kb = APK_PATH.stat().st_size // 1024
        when = datetime.datetime.fromtimestamp(APK_PATH.stat().st_mtime).strftime("%d.%m %H:%M")
        apk_note = f"{kb} КБ · собран {when}"
    else:
        apk_note = "APK — с GitHub Releases"
    apk_href = "/apk" if APK_PATH.exists() else APK_RELEASE_URL

    journal_tail = ""
    try:
        if ACCESS_LOG.exists():
            journal_tail = "\n".join(ACCESS_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-40:])
    except OSError:
        journal_tail = ""
    journal_html = ('<div style="margin:22px 0 0"><b style="font:600 13px/1 var(--mono)">Журнал действий</b>'
                    '<pre style="margin:8px 0 0;white-space:pre-wrap;font:12px/1.45 var(--mono);color:var(--muted);'
                    'max-height:320px;overflow:auto">' + escape(journal_tail or "пусто") + '</pre></div>')

    group_html = ('<article class="card" id="groupcard" style="margin:22px 0 0">'
                  '<div class="top"><span class="name">Группа</span>'
                  '<span id="gstate" class="pill"><i></i>…</span></div>'
                  '<div id="gbody" style="font:13px/1.6 var(--mono);margin-top:10px">загружаю…</div>'
                  '</article>')

    usage_html = ('<article class="card" id="usagecard" style="margin:22px 0 0">'
                  '<div class="top"><span class="name">Токены</span><span class="pill"><i></i>OpenCode</span></div>'
                  '<div style="margin-top:10px">'
                  '<button class="btn mini" data-use="today" type="button">сегодня</button> '
                  '<button class="btn mini" data-use="7d" type="button">7 дней</button> '
                  '<button class="btn mini" data-use="30d" type="button">30 дней</button> '
                  '<button class="btn mini" data-use="all" type="button">всё</button></div>'
                  '<div id="useout" style="font:13px/1.6 var(--mono);margin-top:10px">загружаю…</div></article>')

    lan = ""
    ips = lan_ips()
    for pref in ("192.168.", "10.", "172."):
        hit = next((ip for ip in ips if ip.startswith(pref)), None)
        if hit:
            lan = hit
            break
    html_page = f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<title>Assi Hub — мосты на этом компьютере</title>
<style>{HUB_CSS}</style></head>
<body><div class="wrap">
<header>
  <div>
    <h1><span class="dot">◆</span> Assi Hub</h1>
    <p class="sub">мосты и токены · только этот компьютер</p>
  </div>
  <a class="btn primary" href="{apk_href}" target="_blank" rel="noopener">{APK_ICON}скачать APK</a>
</header>
<div class="grid">{''.join(cards)}</div>
{journal_html}
{group_html}
{usage_html}
<footer>
  <b>Приложение:</b> адрес — строка «адрес сервера», токен — кнопкой «копировать». {apk_note}<br>
  <b>Та же сеть без туннеля:</b> {f'http://{escape(lan)}:{BIND[1]} — если телефон в одном Wi-Fi с ноутом.' if lan else 'нет сетевого адреса.'}<br>
  <b>Мост:</b> версия {APP_VERSION} · <button class="btn mini" id="updchk" type="button">проверить обновление</button> <span id="updres"></span><br>
  <b>Агент по умолчанию:</b> <select id="agset" style="background:#1a1a20;color:inherit;border:1px solid #333;border-radius:6px;padding:3px 6px;font:inherit"><option>{escape(current_agent())}</option></select> <span id="agres"></span><br>
  <b>Наружу:</b> через cloudflared-туннель, домены вида https://assi.assi.pro.
</footer>
</div><div id="toast" class="toast"></div>
<script>{HUB_JS}</script>
<script>{HUB_UPD_JS}</script>
<script>{HUB_SET_JS}</script>
<script>{HUB_GROUP_JS}</script>
<script>{HUB_USAGE_JS}</script>
<script>
if (location.hash.indexOf('token=') >= 0) {{
  var _t = location.hash.slice(location.hash.indexOf('token=') + 6).split('&')[0];
  fetch('/api/auth', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body:JSON.stringify({{token:_t}})}})
    .then(function(r){{ if (r.ok) location.replace(location.pathname); }});
}}
</script></body></html>"""
    return HTMLResponse(html_page)


app.mount("/", StaticFiles(directory=ROOT / "static"), name="static")


def lan_ips() -> list[str]:
    """Все IPv4 адреса машины во всех сетях (Wi-Fi, хотспот, Ethernet)."""
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    # адрес основного маршрута (UDP-соединение ничего не отправляет)
    for probe in ("8.8.8.8", "10.255.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe, 1))
                ips.add(s.getsockname()[0])
        except OSError:
            pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


if __name__ == "__main__":
    import uvicorn

    print(f"token: {TOKEN}", flush=True)
    print("адреса для телефона:", flush=True)
    for ip in lan_ips():
        print(f"  http://{ip}:{BIND[1]}/", flush=True)
    uvicorn.run(app, host=BIND[0], port=BIND[1], log_level="info")
