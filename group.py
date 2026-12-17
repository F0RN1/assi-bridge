"""Группа: общий токен, участники, песочницы, пул ключей.

group.json (секреты шифруются DPAPI, как bridge.json):
  name, created, group_token,
  members: [{name, role, token, allow_pc, joined}],
  keys:    [{id, name, provider, key, by, ts}],
  sessions:{name: {current, all: [sid]}}
"""
import datetime
import json
import re
import secrets
import threading
import time
from pathlib import Path

import dpapi

ROOT = Path(__file__).parent
FILE = ROOT / "group.json"
SANDBOX = ROOT / "group"
LOG = ROOT / "logs" / "group.log"
_LOCK = threading.RLock()
_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def clean_name(raw) -> str:
    """Имя участника/папки: латиница, цифры, _ . - (1–24)."""
    n = _NAME_RE.sub("", str(raw or "").strip())[:24].strip(".-")
    if not n or n.lower() in ("owner", "assi", "admin", "system"):
        return ""
    return n


def log(msg: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {msg}\n")
    except OSError:
        pass


def _enc(v):
    return dpapi.protect(v) if isinstance(v, str) and v else v


def _dec(v):
    return dpapi.unprotect(v) if isinstance(v, str) and v else v


def load():
    """group.json с расшифрованными секретами; None — группы ещё нет."""
    with _LOCK:
        if not FILE.exists():
            return None
        try:
            d = json.loads(FILE.read_text("utf-8-sig"))
        except Exception:
            return None
        if not isinstance(d, dict) or not d.get("group_token"):
            return None
        d["group_token"] = _dec(d["group_token"])
        for m in d.get("members") or []:
            m["token"] = _dec(m.get("token"))
        for k in d.get("keys") or []:
            k["key"] = _dec(k.get("key"))
        d.setdefault("members", [])
        d.setdefault("keys", [])
        d.setdefault("sessions", {})
        d.setdefault("models", [])
        return d


def save(d: dict) -> None:
    with _LOCK:
        out = json.loads(json.dumps(d))
        out["group_token"] = _enc(out.get("group_token"))
        for m in out.get("members") or []:
            m["token"] = _enc(m.get("token"))
        for k in out.get("keys") or []:
            k["key"] = _enc(k.get("key"))
        tmp = FILE.with_name(FILE.name + ".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(FILE)


def create(name: str = "Группа", owner_token: str = "", owner_name: str = "owner") -> dict:
    """Создать группу (если уже есть — вернуть существующую)."""
    with _LOCK:
        d = load()
        if d:
            return d
        d = {
            "name": (name or "Группа").strip()[:60] or "Группа",
            "created": int(time.time()),
            "group_token": secrets.token_urlsafe(18),
            "members": [],
            "keys": [],
            "sessions": {},
        }
        if owner_token:
            d["members"].append({"name": "owner", "role": "owner", "token": owner_token,
                                 "allow_pc": True, "joined": int(time.time())})
        save(d)
        log(f"создана группа «{d['name']}»")
        return d


def add_member(d: dict, name: str) -> dict:
    n = clean_name(name)
    if not n:
        raise ValueError("имя: латиница/цифры/_-., 1–24 символа")
    for m in d["members"]:
        if m["name"].lower() == n.lower():
            raise ValueError("участник с таким именем уже есть")
    m = {"name": n, "role": "guest", "token": secrets.token_urlsafe(18),
         "allow_pc": False, "joined": int(time.time())}
    d["members"].append(m)
    save(d)
    sandbox(n)
    log(f"добавлен участник {n}")
    return m


def remove_member(d: dict, name: str) -> dict:
    """Выгнать участника. Групповой токен сразу меняется (старый перестаёт работать у всех)."""
    n = clean_name(name)
    for i, m in enumerate(d["members"]):
        if m["name"].lower() == (n or "").lower() and m.get("role") != "owner":
            del d["members"][i]
            d["group_token"] = secrets.token_urlsafe(18)
            save(d)
            log(f"участник {m['name']} удалён, групповой токен сменён")
            return m
    raise ValueError("нет такого участника")


def rotate(d: dict) -> str:
    d["group_token"] = secrets.token_urlsafe(18)
    save(d)
    log("групповой токен сменён")
    return d["group_token"]


def set_allow_pc(d: dict, name: str, allow: bool) -> dict:
    n = clean_name(name)
    for m in d["members"]:
        if m["name"].lower() == (n or "").lower() and m.get("role") != "owner":
            m["allow_pc"] = bool(allow)
            save(d)
            log(f"участник {m['name']}: доступ к ПК {'разрешён' if allow else 'закрыт'}")
            return m
    raise ValueError("нет такого участника")


def sandbox(name: str) -> Path:
    n = clean_name(name) or "guest"
    p = SANDBOX / n
    p.mkdir(parents=True, exist_ok=True)
    return p


def find_principal(token: str, member_hint: str = "") -> dict | None:
    """Личный токен участника или общий групповой токен → principal гостя."""
    if not token:
        return None
    d = load()
    if not d:
        return None
    for m in d["members"]:
        mt = str(m.get("token") or "")
        if mt and secrets.compare_digest(token, mt):
            return {"who": "member", "name": m["name"], "owner": False,
                    "allow_pc": bool(m.get("allow_pc")) and m.get("role") != "owner",
                    "role": m.get("role") or "guest"}
    if secrets.compare_digest(token, str(d.get("group_token") or "")):
        hint = clean_name(member_hint)
        allow = False
        if hint:
            for m in d["members"]:
                if m["name"].lower() == hint.lower():
                    allow = bool(m.get("allow_pc")) and m.get("role") != "owner"
                    break
        return {"who": "group", "name": hint or "guest", "owner": False,
                "allow_pc": allow, "role": "guest"}
    return None


# --- сессии гостя -----------------------------------------------------------

def get_current_session(d: dict, name: str) -> str | None:
    return ((d.get("sessions") or {}).get(name) or {}).get("current")


def set_current_session(d: dict, name: str, sid: str, add: bool = True) -> None:
    s = d.setdefault("sessions", {}).setdefault(name, {"current": None, "all": []})
    s["current"] = sid
    if add and sid not in s["all"]:
        s["all"].append(sid)
    save(d)


def member_sessions(d: dict, name: str) -> list[str]:
    return list(((d.get("sessions") or {}).get(name) or {}).get("all") or [])


# --- пул API-ключей ---------------------------------------------------------

def mask_key(key: str) -> str:
    k = str(key or "")
    return ("•" * 6 + k[-4:]) if len(k) > 4 else "•" * 6


def key_add(d: dict, name: str, provider: str, key: str, by: str) -> dict:
    key = (key or "").strip()
    if not key:
        raise ValueError("пустой ключ")
    k = {"id": "k" + secrets.token_hex(4),
         "name": (name or provider or "ключ").strip()[:40],
         "provider": (provider or "").strip()[:30], "key": key,
         "by": by or "?", "ts": int(time.time())}
    d.setdefault("keys", []).append(k)
    save(d)
    log(f"пул ключей: добавлен «{k['name']}» ({k['provider'] or '?'}) от {k['by']}")
    return k


def key_del(d: dict, kid: str) -> dict | None:
    for i, k in enumerate(d.get("keys") or []):
        if k["id"] == kid:
            del d["keys"][i]
            save(d)
            log(f"пул ключей: удалён «{k.get('name')}» (добавил {k.get('by')})")
            return k
    return None


def keys_public(d: dict) -> list[dict]:
    return [{"id": k["id"], "name": k.get("name"), "provider": k.get("provider"),
             "by": k.get("by"), "ts": k.get("ts"), "masked": mask_key(k.get("key"))}
            for k in d.get("keys") or []]


def log_key_use(k: dict, detail: str = "") -> None:
    log(f"пул ключей: используется «{k.get('name')}» ({k.get('provider') or '?'}, от {k.get('by')}) {detail}".strip())


# --- одобренные группой модели (последнее звено цепочки: free -> local -> group) ---

def models_public(d: dict) -> list[dict]:
    return [{"providerID": m.get("providerID"), "id": m.get("id"),
             "by": m.get("by"), "ts": m.get("ts")}
            for m in d.get("models") or []]


def model_approve(d: dict, provider_id, model_id, by: str = "") -> dict:
    pid = str(provider_id or "").strip()[:60]
    mid = str(model_id or "").strip()[:120]
    if not pid or not mid:
        raise ValueError("нужны провайдер и модель")
    for m in d.get("models") or []:
        if m.get("providerID") == pid and m.get("id") == mid:
            return m
    m = {"providerID": pid, "id": mid, "by": by or "?", "ts": int(time.time())}
    d.setdefault("models", []).append(m)
    save(d)
    log(f"одобрена модель группы: {pid}/{mid} (от {m['by']})")
    return m


def model_unapprove(d: dict, provider_id, model_id) -> bool:
    pid = str(provider_id or "").strip()
    mid = str(model_id or "").strip()
    ms = d.get("models") or []
    for i, m in enumerate(ms):
        if m.get("providerID") == pid and m.get("id") == mid:
            del ms[i]
            save(d)
            log(f"модель исключена из группы: {pid}/{mid}")
            return True
    return False
