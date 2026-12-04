#!/usr/bin/env python3
"""ara-link — связь компьютера с мобильной «Арой».

Подключается к серверу (канал /agent?token=<ключ устройства>), раз в ~3 с шлёт
снимок агентов (ara.snapshot) и выполняет команды с телефона, вызывая уже
существующие локальные скрипты «Ары» (ara-sessions, ara-transcript, ara-pc,
island-agent-send, island-ask, agent-telegram-bridge).

Одна зависимость: websockets (Arch: pacman -S python-websockets).
Конфиг: ~/.config/ara-link/config.json — {"apiUrl", "token", "device"}.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import shutil
import subprocess
import logging
import os
import re
import shlex
import signal
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from conversation_sync import ConversationSync
from pathlib import Path
from typing import Any

try:
    from websockets.asyncio.client import connect as ws_connect
except ImportError:  # websockets < 13
    from websockets import connect as ws_connect  # type: ignore

VERSION = "1.0.0"
log = logging.getLogger("ara-link")

CONFIG_PATH = Path(os.environ.get("ARA_LINK_CONFIG", "~/.config/ara-link/config.json")).expanduser()

# Пути от $HOME. Любой можно переопределить в конфиге ("scripts": {...}).
ICON_DIR = "~/.local/share/notch-island/project-icons"

SCRIPTS = {
    "sessions": "~/.config/quickshell/ara/scripts/ara-sessions",
    "transcript": "~/.config/quickshell/ara/scripts/ara-transcript",
    "pc": "~/.config/quickshell/ara/scripts/ara-pc",
    "send": "~/.config/quickshell/ii/modules/ii/notchIsland/scripts/island-agent-send",
    "ask": "~/.config/quickshell/ii/modules/ii/notchIsland/scripts/island-ask",
    "bridge": "~/.local/bin/agent-telegram-bridge",
    "limits": "~/.config/quickshell/ara/scripts/ara-limits",
}

DEFAULTS: dict[str, Any] = {
    "apiUrl": "https://aura.5.42.122.102.sslip.io",
    "wsUrl": None,  # по умолчанию apiUrl с ws(s):// + /agent
    "token": "",
    "device": "laptop",
    "snapshotInterval": 3.0,
    "watchInterval": 1.5,
    "transcriptLimit": 160,
    # Сюда кладутся фото с телефона (путь добавляется к тексту для агента)
    "inboxDir": "~/Pictures/ara-inbox",
    # ssh-хост ПК: нужен, только если ara-link работает на ноутбуке и должен
    # забирать картинки/видео агентов ПК или класть на ПК фото с телефона.
    "pcSsh": None,
    "pcInboxDir": "~/Pictures/ara-inbox",
    "maxFileMb": 400,
    # Команды внутри нового kitty на ноутбуке (fish). К ним добавятся --model и задача.
    "launch": {
        "claude": "exec claude --dangerously-skip-permissions",
        "codex": "exec codex --dangerously-bypass-approvals-and-sandbox",
    },
    "scripts": {},
}

MEDIA_RE = re.compile(r"\.(png|jpe?g|gif|webp|heic|mp4|mov|webm|m4v|mp3|m4a|wav|aac|ogg|flac)$", re.I)
PATH_RE = re.compile(r"(/[^\s\"'`<>()]+?\.(?:png|jpe?g|gif|webp|heic|mp4|mov|webm|m4v|mp3|m4a|wav|aac|ogg|flac))(?=$|[\s\"'`<>(),;:!?]|\.(?:\s|$))", re.I)
MAX_TRANSCRIPT_BYTES = 6 * 1024 * 1024  # сервер режет сообщения больше 8 МБ
MODEL_RE = re.compile(r"^[A-Za-z0-9._:\-\[\]]{1,80}$")


def media_paths(text: str) -> set[str]:
    return set(PATH_RE.findall(text or ""))


def _strs(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def phone_message(m: Any) -> dict | None:
    """A transcript row in the shapes the phone app knows: user, assistant, steps.

    ara-transcript on the PC grows new kinds of rows (role "notice": errors,
    /model and /context output…). The installed iPhone app renders any role it
    does not know as a steps row and reads .items, which crashed it (06.11:
    dialog «ГРАФ ЛАБ СТУДИО»). Unknown rows become assistant text here."""
    if not isinstance(m, dict):
        return None
    role = m.get("role")
    ts = m.get("ts") if isinstance(m.get("ts"), (int, float)) else None
    if role == "steps":
        items = [{**i, "text": i["text"] if isinstance(i.get("text"), str) else str(i.get("text") or "")}
                 for i in (m.get("items") or []) if isinstance(i, dict)] if isinstance(m.get("items"), list) else []
        if not items:
            return None
        out = {**m, "items": items}
        if not isinstance(out.get("more"), (int, float)):
            out.pop("more", None)
        return out
    text = m.get("text") if isinstance(m.get("text"), str) else ""
    if role not in ("user", "assistant"):
        act = m.get("act") if isinstance(m.get("act"), dict) else {}
        title = act.get("title") if isinstance(act.get("title"), str) else ""
        text = "\n\n".join(p for p in (f"**{title}**" if title else "", text.strip()) if p)
        role = "assistant"
        m = {"took": 0}
    out = {"role": role, "text": text, "images": _strs(m.get("images")), "videos": _strs(m.get("videos"))}
    if role == "assistant":
        out["sites"] = _strs(m.get("sites"))
        if isinstance(m.get("took"), (int, float)):
            out["took"] = m["took"]
    if ts is not None:
        out["ts"] = ts
    if not (out["text"] or out["images"] or out["videos"]):
        return None
    return out


def phone_transcript(data: dict) -> dict:
    messages = [p for p in (phone_message(m) for m in (data.get("messages") or [])) if p]
    return {**data, "messages": messages}


BLOCK_TINTS = ["#6fb6ff", "#3ccf7a", "#ff9f45", "#c08cff", "#ff7ac6", "#4fd1c5", "#f5c542"]


def annotate_blocks(live: list[dict], path: Path | None = None) -> None:
    """tito's blocks (folders of dialogs) on the phone: name, colour, folded.

    ara-blocks.json keeps {blocks: {"<device>:<agent>:<transcript>": name},
    folded: ["cwd|name"], colors: {name: "#hex"}} with the device names of
    ara-sessions (before the PC swap). Colours follow tito's blockTint()."""
    try:
        data = json.loads((path or Path.home() / ".local/share/notch-island/ara-blocks.json").read_text())
    except (OSError, ValueError):
        data = {}
    blocks = data.get("blocks") if isinstance(data.get("blocks"), dict) else {}
    folded = set(data.get("folded") or []) if isinstance(data.get("folded"), list) else set()
    colors = data.get("colors") if isinstance(data.get("colors"), dict) else {}
    names: list[str] = []
    for item in live:
        device = item.get("device") or "laptop"
        key = f"{device}:{item.get('agent')}:{item.get('transcript') or item.get('term')}"
        legacy = "t:" + ("pc:" if device == "pc" else "") + str(item.get("term"))
        name = blocks.get(key) or blocks.get(legacy) or ""
        if not isinstance(name, str) or not name:
            continue
        item["block"] = name[:60]
        if name not in names:
            names.append(name)
    free = [c for c in BLOCK_TINTS if c not in colors.values()] or BLOCK_TINTS
    auto = [n for n in names if not colors.get(n)]
    for item in live:
        name = item.get("block")
        if not name:
            continue
        color = colors.get(name)
        if not (isinstance(color, str) and color.startswith("#")):
            color = free[max(0, auto.index(name) if name in auto else 0) % len(free)]
        item["blockColor"] = color[:9]
        item["blockFolded"] = f"{item.get('cwd') or ''}|{name}" in folded


PAUSED_PATH = Path.home() / ".local/share/notch-island/ara-paused.json"
SESSION_ID_RE = re.compile(r"^[0-9A-Za-z-]{8,80}$")


def sleeping_term(session_id: str) -> int:
    """23.11.2026: an asleep dialog has no terminal; the server and the phone need a number,
    so it gets a stable negative one (real terminals are pids, always positive)."""
    return -(int(hashlib.sha1(session_id.encode()).hexdigest()[:7], 16) + 1)


def load_paused() -> list[dict]:
    try:
        data = json.loads(PAUSED_PATH.read_text())
    except (OSError, ValueError):
        return []
    return [p for p in data if isinstance(p, dict) and SESSION_ID_RE.match(str(p.get("id") or ""))] if isinstance(data, list) else []


def drop_paused(session_id: str) -> None:
    """Same as tito's unpause(): the row leaves «asleep» (tito watches the file)."""
    try:
        data = json.loads(PAUSED_PATH.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(data, list):
        return
    kept = [p for p in data if not (isinstance(p, dict) and p.get("id") == session_id)]
    if len(kept) == len(data):
        return
    with tempfile.NamedTemporaryFile(mode="w", dir=PAUSED_PATH.parent, delete=False) as file:
        json.dump(kept, file, ensure_ascii=False)
    os.replace(file.name, PAUSED_PATH)


def add_sleeping(data: dict) -> dict[int, dict]:
    """Asleep dialogs (ara-paused.json) join the live list where tito shows them:
    in their folder, by tito's dialogOrder. Names as in ara-sessions: own = «laptop»."""
    live = data.get("live") or []
    have = {str(a.get("transcript") or "") for a in live}
    sleeping: dict[int, dict] = {}
    now = time.time()
    for p in load_paused():
        transcript = str(p.get("transcript") or "")
        if transcript and transcript in have:
            continue  # already awake again
        term = sleeping_term(p["id"])
        qwen = bool(p.get("qwen"))
        live.append({
            "device": "laptop", "agent": "codex" if p.get("agent") == "codex" else "claude",
            "project": p.get("project") or "", "cwd": p.get("cwd") or "", "term": term,
            "title": p.get("title") or "", "state": "old", "busy": False, "done": True, "said": "",
            "idle": max(0, int(now - (p.get("at") or now * 1000) / 1000)), "transcript": transcript,
            "icon": str(p.get("icon") or "").split("?")[0], "model": "qwen-local" if qwen else "",
            "paused": True, "id": p["id"], "qwen": qwen,
        })
        sleeping[term] = p
    if not sleeping:
        return sleeping
    try:
        order = json.loads((Path.home() / ".local/share/notch-island/ara-ui.json").read_text()).get("dialogOrder") or []
    except (OSError, ValueError, AttributeError):
        order = []
    place = {key: i for i, key in enumerate(order) if isinstance(key, str)}
    ranked, last = [], -1.0
    for i, item in enumerate(live):
        key = f"{item.get('device') or 'laptop'}:{item.get('agent')}:{item.get('transcript') or item.get('term')}"
        if key in place:
            rank = float(place[key])
        else:
            rank = last + 1e-3 if not item.get("paused") else 1e9 + i
        if not item.get("paused"):
            last = rank
        ranked.append((rank, i, item))
    data["live"] = [item for _, _, item in sorted(ranked, key=lambda x: (x[0], x[1]))]
    ids = {p["id"] for p in sleeping.values()}
    data["recent"] = [r for r in data.get("recent") or [] if r.get("id") not in ids]
    return sleeping


def fit_transcript(data: dict) -> dict:
    """Огромная переписка (длинные выводы команд) не должна рвать соединение."""
    if len(json.dumps(data, ensure_ascii=False).encode()) <= MAX_TRANSCRIPT_BYTES:
        return data
    messages = []
    for message in data.get("messages") or []:
        if isinstance(message.get("text"), str) and len(message["text"]) > 20_000:
            message = {**message, "text": message["text"][:20_000] + "\n\n…(обрезано)"}
        messages.append(message)
    data = {**data, "messages": messages}
    while len(messages) > 10 and len(json.dumps(data, ensure_ascii=False).encode()) > MAX_TRANSCRIPT_BYTES:
        messages = messages[len(messages) // 5:]
        data = {**data, "messages": messages}
    return data


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    cfg = {**DEFAULTS, **data}
    cfg["launch"] = {**DEFAULTS["launch"], **(data.get("launch") or {})}
    cfg["scripts"] = {**SCRIPTS, **(data.get("scripts") or {})}
    if cfg["device"] not in ("laptop", "pc"):
        raise SystemExit('config: device должен быть "laptop" или "pc"')
    if not cfg["token"]:
        raise SystemExit(f"config: нет token — впиши ключ устройства из приложения в {path}")
    return cfg


def ws_url(cfg: dict[str, Any]) -> str:
    base = cfg.get("wsUrl") or re.sub(r"^http", "ws", cfg["apiUrl"].rstrip("/")) + "/agent"
    return f"{base}?token={urllib.parse.quote(cfg['token'])}"


def safe_name(name: str) -> str:
    base = os.path.basename(name or "photo.jpg")
    base = re.sub(r"[^\w.\-]+", "_", base, flags=re.UNICODE).strip("._") or "photo.jpg"
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{base[-80:]}"


# Pictures Claude Code and Codex cannot read (iPhone HEIC): a JPEG beside them,
# otherwise the agent gets a bare path instead of a picture
AGENT_UNREADABLE = {".heic", ".heif", ".avif", ".tif", ".tiff", ".bmp"}


def agent_picture(path: Path) -> Path:
    if path.suffix.lower() not in AGENT_UNREADABLE:
        return path
    target = path.with_suffix(".jpg")
    try:
        subprocess.run(["magick", str(path), "-auto-orient", "-resize", "2560x2560>", "-quality", "88", str(target)],
                       check=True, capture_output=True, timeout=90)
    except (OSError, subprocess.SubprocessError) as error:
        log.warning("не перевёл %s в JPEG: %s", path.name, error)
        return path
    path.unlink(missing_ok=True)
    return target


def graphical_env() -> dict[str, str]:
    """Окружение для kitty, даже если systemd-юнит не получил переменные сессии."""
    env = dict(os.environ)
    runtime = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    env.setdefault("XDG_RUNTIME_DIR", str(runtime))
    if not env.get("WAYLAND_DISPLAY"):
        sockets = sorted(p.name for p in runtime.glob("wayland-*") if not p.name.endswith(".lock"))
        if sockets:
            env["WAYLAND_DISPLAY"] = sockets[0]
    if not env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        hypr = runtime / "hypr"
        if hypr.is_dir():
            dirs = sorted(hypr.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
            if dirs:
                env["HYPRLAND_INSTANCE_SIGNATURE"] = dirs[0].name
    return env


class AraLink:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.device: str = cfg["device"]
        self.api = cfg["apiUrl"].rstrip("/")
        self.ws = None
        self.watch: dict[str, dict] = {}
        self.tx_seen: dict[str, str] = {}  # key -> отпечаток последней отправленной переписки
        self.tx_mtime: dict[str, list[int]] = {}
        self.tx_polled: dict[str, float] = {}
        self.transcripts: dict[str, dict] = {}  # key -> последняя переписка (для проверки путей)
        self.ask_paths: dict[str, set[str]] = {}  # chatId -> пути к медиа из ответов Ары
        self.sessions: dict[str, Any] = {}
        self.local_errors: dict[str, str] = {}
        self.local_error_task: asyncio.Task | None = None
        self.wake = asyncio.Event()
        self.tasks: set[asyncio.Task] = set()
        self.stopping = False

    # ---------- утилиты ----------

    def script(self, name: str) -> str:
        return str(Path(self.cfg["scripts"][name]).expanduser())

    async def run(self, argv: list[str], stdin: str | None = None, timeout: float = 30, env=None) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except OSError as error:  # not found, no permission, E2BIG
            return 127, "", str(error)
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin is not None else None), timeout)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            return 124, "", f"{os.path.basename(argv[0])}: не ответил за {int(timeout)} с"
        return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")

    async def run_json(self, argv: list[str], stdin: str | None = None, timeout: float = 30, env=None) -> Any:
        code, out, err = await self.run(argv, stdin, timeout, env=env)
        if code != 0:
            raise RuntimeError((err or out).strip()[-300:] or f"{os.path.basename(argv[0])}: код {code}")
        text = out.strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # некоторые скрипты печатают лог до JSON — берём последнюю строку
            return json.loads(text.splitlines()[-1])

    async def send(self, event: dict) -> None:
        ws = self.ws
        if ws is None:
            return
        with contextlib.suppress(Exception):
            await ws.send(json.dumps(event, ensure_ascii=False))

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def remote(self, device: str | None) -> bool:
        """Агент живёт на ПК, а мы — на ноутбуке: ходим через ara-pc / ssh."""
        return device == "pc" and self.device != "pc"

    # ---------- снимок ----------

    async def snapshot(self) -> dict:
        data = await self.run_json([self.script("sessions")], timeout=20, env=graphical_env())
        self.sleeping = add_sleeping(data)
        live = data.get("live") or []
        try:
            mascots = json.loads((Path.home() / ".local/share/notch-island/ara-project-mascots.json").read_text())
        except (OSError, ValueError):
            mascots = {}
        for item in live + (data.get("recent") or []):
            cwd = item.get('cwd') or ''
            item["mascotId"] = mascots.get(cwd, mascots.get(f"laptop:{cwd}", mascots.get(f"pc:{cwd}", 0)))
        annotate_blocks(live)
        # ara-sessions names machines from where it runs: its own agents
        # "laptop", the other computer's "pc". On the PC that is the other way
        # round, so the names are swapped (the server keeps each agent from
        # its own computer when both report it).
        if self.device == "pc":
            for item in live + (data.get("recent") or []):
                item["device"] = "laptop" if item.get("device") == "pc" else "pc"
            data["pcOnline"] = True
        for agent in live:
            agent.setdefault("device", self.device)
        self.sessions = data
        if self.local_error_task is None or self.local_error_task.done():
            self.local_error_task = self.spawn(self.notify_local_errors(live))
        # subscription limits: the script caches for a minute, ask as rarely
        if time.monotonic() - getattr(self, "limits_at", -1e9) > 60:
            self.limits_at = time.monotonic()
            async def refresh_limits():
                with contextlib.suppress(Exception):
                    self.limits = await self.run_json([self.script("limits")], timeout=20)
            self.spawn(refresh_limits())
        # project icons: the phone loads them from the server by name
        for item in live + (data.get("recent") or []):
            icon = str(item.get("icon") or "")
            if icon.startswith(str(Path(ICON_DIR).expanduser())) and icon.endswith(".png"):
                item["iconName"] = Path(icon).name
                self.spawn(self.push_icon(icon))
        return {
            "type": "ara.snapshot",
            "device": self.device,
            "live": live,
            "recent": data.get("recent") or [],
            "pcOnline": bool(data.get("pcOnline")) or self.device == "pc",
            "limits": getattr(self, "limits", None),
        }

    async def push_icon(self, path: str) -> None:
        """Send a project icon to the server once per change (PUT /ara/icon/<name>)."""
        try:
            stamp = os.path.getmtime(path)
        except OSError:
            return
        sent = getattr(self, "icons_sent", None)
        if sent is None:
            sent = self.icons_sent = {}
        if sent.get(path) == stamp:
            return
        sent[path] = stamp

        def put() -> None:
            import urllib.request
            data = Path(path).read_bytes()
            url = f"{self.api}/ara/icon/{urllib.parse.quote(Path(path).name)}?token={urllib.parse.quote(self.cfg['token'])}"
            req = urllib.request.Request(url, data=data, method="PUT", headers={"content-type": "image/png"})
            urllib.request.urlopen(req, timeout=20).read()

        try:
            await asyncio.to_thread(put)
        except Exception as error:  # noqa: BLE001
            sent.pop(path, None)
            log.debug("иконка %s: %s", path, error)

    async def notify_local_errors(self, agents: list[dict]) -> None:
        current = {}
        for agent in agents:
            if agent.get("device") != self.device or agent.get("state") != "error":
                continue
            key = str(agent.get("term") or "") + ":" + str(agent.get("transcript") or "")
            reason = agent.get("error") or "Агент остановился с ошибкой. Откройте диалог."
            current[key] = reason
            if self.local_errors.get(key) == reason:
                continue
            event = {"agent": agent.get("agent") or "Агент", "kind": "error",
                     "title": (agent.get("title") or agent.get("project") or "Агент") + " · ошибка",
                     "body": reason, "terminal_pid": agent.get("term"), "device": self.device}
            code, _, _ = await self.run(
                [str(Path.home() / ".local/bin/agent-notify"), "--remote-event"],
                stdin=json.dumps(event, ensure_ascii=False), timeout=12, env=graphical_env())
            if code != 0:
                current.pop(key, None)  # Retry on the next snapshot, not silently lost.
        self.local_errors = current

    async def send_fresh_snapshot(self) -> None:
        try:
            await self.send(await self.snapshot())
        except Exception as error:
            log.debug("refresh: %s", error)

    async def snapshot_loop(self) -> None:
        failures = 0
        while True:
            try:
                await self.send(await self.snapshot())
                queue = getattr(self, "model_queue", {})
                for key, change in list(queue.items()):
                    target = change.get("agent") or {}
                    agent = next((a for a in self.sessions.get("live", []) if a.get("term") == target.get("term") and a.get("device") == target.get("device")), None)
                    if agent and not agent.get("busy"):
                        queue.pop(key, None)
                        self.spawn(self.apply_queued_model(change))
                failures = 0
            except Exception as error:  # noqa: BLE001 — скрипт мог упасть, живём дальше
                failures += 1
                if failures in (1, 10) or failures % 100 == 0:
                    log.warning("ara-sessions: %s", error)
            await asyncio.sleep(self.cfg["snapshotInterval"])

    # ---------- переписка ----------

    async def fetch_transcript(self, entry: dict) -> dict | None:
        path = entry.get("transcript") or ""
        if not path:
            return None
        limit = str(self.cfg["transcriptLimit"])
        if self.remote(entry.get("device")):
            return await self.run_json([self.script("pc"), "transcript", path, limit], timeout=25)
        return await self.run_json([self.script("transcript"), path, limit], timeout=20)

    def remember(self, key: str, data: dict) -> None:
        self.transcripts[key] = data

    async def poll_transcript(self, key: str, entry: dict, force: bool = False) -> None:
        path = entry.get("transcript") or ""
        now = time.monotonic()
        if self.remote(entry.get("device")):
            # файл на ПК — stat недоступен, спрашиваем реже
            if not force and now - self.tx_polled.get(key, 0) < max(3.0, self.cfg["watchInterval"]):
                return
        else:
            # A plan can change while the conversation log stays untouched.
            stem = Path(path).stem
            uuid = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", stem)
            plans = Path.home() / ".local/share/notch-island/plans"
            paths = [Path(path), plans / (stem + ".json"), Path.home() / ".cache/notch-island/codex-version.json"]
            if uuid:
                paths.append(plans / (uuid.group(0) + ".json"))
            stamp = []
            for watched in paths:
                try:
                    stamp.append(watched.stat().st_mtime_ns)
                except OSError:
                    stamp.append(-1)
            if not force and self.tx_mtime.get(key) == stamp:
                return
            self.tx_mtime[key] = stamp
        self.tx_polled[key] = now
        data = await self.fetch_transcript(entry)
        if not isinstance(data, dict) or data.get("same"):
            return
        data = fit_transcript(phone_transcript(data))
        # a model picked on the phone: the log still names the old one until the
        # agent answers again, and the phone showed the change being undone
        picked = getattr(self, "model_picked", {}).get(key)
        if picked:
            if data.get("model") == picked["model"] and (not picked.get("effort") or data.get("effort") == picked["effort"]):
                self.model_picked.pop(key, None)   # the log caught up (or it changed elsewhere)
            else:
                data = {**data, "model": picked["model"], "effort": picked.get("effort") or data.get("effort", "")}
        stamp = hashlib.sha1(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if not force and self.tx_seen.get(key) == stamp:
            return
        self.tx_seen[key] = stamp
        self.remember(key, data)
        log.debug("переписка %s → телефон (%d записей)", key, len(data.get("messages") or []))
        await self.send({"type": "ara.transcript", "agentKey": key, "data": data})

    async def watch_loop(self) -> None:
        while True:
            for key, entry in list(self.watch.items()):
                if self.tx_seen.get(key) == "error" and time.monotonic() - self.tx_polled.get(key, 0) < 10:
                    continue  # скрипт упал — повторим через 10 с, без спама в журнал
                try:
                    await self.poll_transcript(key, entry, force=self.tx_seen.get(key) in (None, "error"))
                except Exception as error:  # noqa: BLE001
                    log.warning("переписка %s: %s", key, error)
                    self.tx_seen[key] = "error"
                    self.tx_polled[key] = time.monotonic()
                    self.tx_mtime.pop(key, None)
            self.wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.wake.wait(), self.cfg["watchInterval"])

    def on_watch(self, agents: list[dict]) -> None:
        fresh = {a["key"]: a for a in agents if isinstance(a, dict) and a.get("key")}
        log.debug("смотрят: %s", ", ".join(fresh) or "никто")
        for key in list(self.tx_seen):
            if key not in fresh or fresh[key].get("transcript") != self.watch.get(key, {}).get("transcript"):
                # новый подписчик или новая сессия в том же терминале — отправить заново
                self.tx_seen.pop(key, None)
                self.tx_mtime.pop(key, None)
        self.watch = fresh
        self.wake.set()

    # ---------- команды ----------

    async def type_into(self, agent: dict, text: str) -> dict:
        term = str(agent.get("term"))
        if self.remote(agent.get("device")):
            result = await self.run_json([self.script("pc"), "send", term], stdin=text, timeout=30)
        else:
            # stdin, not argv: a prompt over 128 KB (MAX_ARG_STRLEN) fails exec with E2BIG
            result = await self.run_json([self.script("send"), term], stdin=text, timeout=30)
        if isinstance(result, dict) and result.get("ok") is False:
            raise RuntimeError(result.get("error") or "Терминал не принял текст")
        return result if isinstance(result, dict) else {}

    async def confirm_submission(self, agent: dict) -> None:
        """Контрольный Enter после длинной вставки.

        Мост уже нажимает Enter, но TUI может еще разбирать большой текст и пути
        к вложениям. Повтор через короткую паузу либо отправит оставшийся в поле
        текст, либо окажется безвредным во время уже начавшегося ответа.
        """
        await asyncio.sleep(0.8)
        term = str(agent.get("term"))
        if self.remote(agent.get("device")):
            result = await self.run_json([self.script("pc"), "key", term, "enter"], timeout=15)
        else:
            result = await self.run_json(
                [self.script("bridge"), "--terminal-action", "send-key", term, "enter"],
                timeout=15,
                env=graphical_env(),
            )
        if isinstance(result, dict) and result.get("ok") is False:
            raise RuntimeError(result.get("error") or "Терминал не подтвердил отправку")

    async def cmd_move(self, msg: dict) -> dict:
        """Move a dialog up or down inside its project: tito's own order, shared by every screen."""
        agent = msg.get("agent") or {}
        steps = msg.get("steps")
        if type(steps) is not int or not steps:
            raise RuntimeError("Некуда перемещать")
        if agent.get("device") != self.device:
            raise RuntimeError("Порядок меняется на том компьютере, где открыт диалог")
        live = list(self.sessions.get("live") or [])
        here = next((i for i, a in enumerate(live) if a.get("term") == agent.get("term") and a.get("device") == self.device), None)
        if here is None:
            raise RuntimeError("Диалог уже закрыт")
        mine = live[here]
        group = [i for i, a in enumerate(live) if a.get("cwd") == mine.get("cwd") and a.get("device") == mine.get("device")]
        at = group.index(here)
        to = max(0, min(len(group) - 1, at + steps))
        if to == at:
            return {}
        order = group[:]
        order.insert(to, order.pop(at))
        moved = live[:]
        for slot, source in zip(group, order):
            moved[slot] = live[source]
        path = Path.home() / ".local/share/notch-island/ara-ui.json"
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        # tito names machines from where it runs: its own dialogs are «laptop», the other computer's «pc»
        data["dialogOrder"] = [f"{'laptop' if a.get('device') == self.device else 'pc'}:{a.get('agent')}:{a.get('transcript') or a.get('term')}" for a in moved]
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
            json.dump(data, file, ensure_ascii=False)
        os.replace(file.name, path)
        self.sessions["live"] = moved
        return {}

    async def cmd_mascot(self, msg: dict) -> dict:
        agent = msg.get("agent") or {}
        ident = msg.get("mascotId")
        if type(ident) is not int or ident not in (0,3,4,5,6,8,11,12,13,14,15,16,19):
            raise RuntimeError("Неизвестный маскот")
        if self.remote(agent.get("device")):
            raise RuntimeError("Для смены маскота подключи компьютер напрямую")
        cwd = agent.get("cwd") or ""
        if not cwd.startswith("/"):
            raise RuntimeError("Не указан проект")
        path = Path.home() / ".local/share/notch-island/ara-project-mascots.json"
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            raise RuntimeError("Повреждён список маскотов")
        data.pop(f"laptop:{cwd}", None)
        data.pop(f"pc:{cwd}", None)
        data[cwd] = ident
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
            json.dump(data, file, ensure_ascii=False)
            temporary = file.name
        os.replace(temporary, path)
        # the other computer keeps the same file
        subprocess.Popen([str(Path.home() / ".config/quickshell/ara/scripts/ara-pc"), "put", str(path)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        await self.send_fresh_snapshot()
        return {"mascotId": ident}

    async def cmd_send(self, msg: dict) -> dict:
        agent = msg.get("agent") or {}
        text = (msg.get("text") or "").strip()
        images = [p for p in msg.get("images") or [] if isinstance(p, str) and p.startswith("/")]
        if images:
            text = (text + "\n\n" if text else "") + "\n".join(images)
        if not text:
            raise RuntimeError("Пустое сообщение")
        asleep = self.asleep(agent)
        if asleep:
            await self.wake_asleep(asleep, text)
            return {}
        delivery = await self.type_into(agent, text)
        if delivery.get("how") == "desktop":
            await self.confirm_submission(agent)
        self.wake.set()
        return {}

    def asleep(self, agent: dict) -> dict | None:
        """The asleep dialog this phone command is about (its negative term), if any."""
        if agent.get("device") != self.device:
            return None
        try:
            term = int(agent.get("term"))
        except (TypeError, ValueError):
            return None
        return (getattr(self, "sleeping", None) or {}).get(term) if term < 0 else None

    async def wake_asleep(self, entry: dict, text: str) -> None:
        """A message to an asleep dialog: continue that session in a new terminal with the
        message as its first prompt (tito's resume), and the row stops being asleep."""
        sid = entry["id"]
        directory = Path(entry.get("cwd") or "~").expanduser()
        if not directory.is_dir():
            raise RuntimeError(f"Папка не найдена: {directory}")
        if entry.get("agent") == "codex":
            command = self.cfg["launch"]["codex"]
            if entry.get("qwen"):
                command += " -m qwen-local --profile qwen-local -c model_reasoning_effort=low"
            command += f" resume {sid}"
        else:
            command = self.cfg["launch"]["claude"] + f" --resume {sid}"
        drop_paused(sid)
        try:
            await self.open_terminal(directory, command + " $ISLAND_TASK", text)
        except Exception:
            # back to sleep: the row must not vanish when the terminal did not open
            paused = load_paused()
            if not any(p.get("id") == sid for p in paused):
                with tempfile.NamedTemporaryFile(mode="w", dir=PAUSED_PATH.parent, delete=False) as file:
                    json.dump(paused + [entry], file, ensure_ascii=False)
                os.replace(file.name, PAUSED_PATH)
            raise
        self.spawn(self.send_fresh_snapshot())

    async def cmd_stop(self, msg: dict) -> dict:
        agent = msg.get("agent") or {}
        if self.asleep(agent):
            return {}  # asleep: nothing runs
        term = str(agent.get("term"))
        if self.remote(agent.get("device")):
            argv = [self.script("pc"), "stop", term]
        else:
            argv = [self.script("bridge"), "--terminal-action", "send-key", term, "escape"]
        code, out, err = await self.run(argv, timeout=15)
        if code != 0:
            raise RuntimeError((err or out).strip()[-300:] or "Не удалось остановить")
        return {}

    async def cmd_close(self, msg: dict) -> dict:
        """Закрыть терминал агента (окно kitty) — с телефона, по долгому нажатию."""
        agent = msg.get("agent") or {}
        asleep = self.asleep(agent)
        if asleep:
            drop_paused(asleep["id"])  # tito's «Закрыть» of an asleep row: it goes to «Недавние»
            self.spawn(self.send_fresh_snapshot())
            return {}
        term = str(agent.get("term") or "")
        if not term.isdigit():
            raise RuntimeError("Нет терминала")
        if self.remote(agent.get("device")):
            code, out, err = await self.run([self.script("pc"), "close", term], timeout=15)
            if code != 0:
                raise RuntimeError((err or out).strip()[-300:] or "ПК не закрыл терминал")
            return {}
        try:
            comm = Path(f"/proc/{term}/comm").read_text().strip()
        except OSError:
            raise RuntimeError("Терминал уже закрыт") from None
        if comm != "kitty":
            raise RuntimeError("Это не терминал агента")
        os.kill(int(term), 15)
        return {}

    async def cmd_transcribe(self, msg: dict) -> dict:
        """Голос с телефона → текст: Handy распознаёт файл той же моделью, что и диктовку."""
        url = str(msg.get("url") or "")
        if not url.startswith("/ara/blob/"):
            raise RuntimeError("Неверная ссылка на запись")
        model = ""
        with contextlib.suppress(OSError):
            model = Path("~/.config/handy-final-model").expanduser().read_text().strip()
        with tempfile.TemporaryDirectory(prefix="ara-voice-") as tmp:
            src = Path(tmp) / safe_name(str(msg.get("name") or "voice.m4a"))
            wav = Path(tmp) / "voice.wav"
            await asyncio.to_thread(self.download_blob, url, src)
            code, _, err = await self.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(src),
                                           "-ar", "16000", "-ac", "1", str(wav)], timeout=60)
            if code != 0:
                raise RuntimeError(err.strip()[-200:] or "Не удалось прочитать запись")
            # Handy lives in ~/.local/bin on the laptop and in /usr/bin on the PC
            handy = Path("~/.local/bin/handy").expanduser()
            argv = [str(handy) if handy.exists() else (shutil.which("handy") or "handy"), "-f", str(wav), "--json"]
            if model:
                argv += ["--model", model]
            code, out, err = await self.run(argv, timeout=120)
            if code != 0:
                raise RuntimeError(err.strip()[-200:] or "Handy не распознал запись")
            try:
                text = json.loads(out.strip().splitlines()[-1]).get("text", "")
            except (ValueError, IndexError):
                text = ""
        return {"text": text.strip()}

    async def cmd_key(self, msg: dict) -> dict:
        """Нажать клавиши в терминале агента: ответ на вопрос с вариантами."""
        agent = msg.get("agent") or {}
        term = str(agent.get("term") or "")
        if msg.get("menuId") and type(msg.get("selection")) is int:
            if self.remote(agent.get("device")):
                argv = [self.script("pc"), "choose", term, str(msg["selection"]), msg["menuId"]]
            else:
                argv = [self.script("send"), "--choose", term, str(msg["selection"]), msg["menuId"]]
            code, out, err = await self.run(argv, timeout=25, env=graphical_env())
            if code != 0:
                raise RuntimeError((err or out).strip()[-300:] or "Меню изменилось, обнови варианты")
            self.wake.set()
            return {}
        keys = [k for k in (msg.get("keys") or []) if isinstance(k, str)][:8]
        if not term.isdigit() or not keys:
            raise RuntimeError("Нечего нажимать")
        for key in keys:
            if self.remote(agent.get("device")):
                argv = [self.script("pc"), "key", term, key]
            else:
                argv = [self.script("bridge"), "--terminal-action", "send-key", term, key]
            code, out, err = await self.run(argv, timeout=15)
            if code != 0:
                raise RuntimeError((err or out).strip()[-300:] or "Терминал не принял клавишу")
            await asyncio.sleep(0.15)
        return {}

    async def apply_queued_model(self, msg: dict) -> None:
        try:
            await self.cmd_model({**msg, "_ready": True})
        except Exception as error:
            log.warning("queued model: %s", error)

    async def version_loop(self):
        while True:
            try:
                helper = Path.home() / ".config/quickshell/ara/scripts/ara-codex-version"
                if helper.is_file(): await self.run(["python3", str(helper)], timeout=12)
            except Exception as error:
                log.warning("Version check: %s", error)
            await asyncio.sleep(60)

    async def cmd_rename(self, msg: dict) -> dict:
        agent = msg.get("agent") or {}
        helper = Path.home() / ".config/quickshell/ara/scripts/ara-title"
        code, out, err = await self.run(["python3", str(helper), agent.get("transcript") or "", str(msg.get("title") or "")], timeout=5)
        if code: raise RuntimeError(err or "Не удалось переименовать диалог")
        await self.send_fresh_snapshot()
        return json.loads(out)

    async def cmd_model(self, msg: dict) -> dict:
        model = str(msg.get("model") or "")
        if not MODEL_RE.match(model):
            raise RuntimeError("Непонятная модель")
        agent = msg.get("agent") or {}
        effort = msg.get("effort") or ""
        if effort and effort not in ("low", "medium", "high", "xhigh", "max", "ultra"):
            raise RuntimeError("Непонятный уровень reasoning")
        current = next((a for a in self.sessions.get("live", []) if a.get("term") == agent.get("term") and a.get("device") == agent.get("device")), None)
        if not msg.get("_ready") and current and current.get("busy"):
            if not hasattr(self, "model_queue"):
                self.model_queue = {}
            self.model_queue[f"{agent.get('device')}:{agent.get('term')}"] = dict(msg)
            return {"queued": True, "requestedModel": model, "requestedEffort": effort}
        delivery = await self.type_into(agent, f"/model {model}" + (f" {effort}" if effort else ""))
        if delivery.get("model"):
            parts = delivery["model"].split()
            delivery["model"] = parts[0]
            effort = parts[1] if len(parts) > 1 else effort
        if delivery.get("model"):
            for key, entry in self.watch.items():
                if entry.get("term") == agent.get("term") and entry.get("device") == agent.get("device"):
                    cached = self.transcripts.get(key)
                    if not hasattr(self, "model_picked"):
                        self.model_picked = {}
                    self.model_picked[key] = {"model": delivery["model"], "effort": effort, "was": (cached or {}).get("model") or ""}
                    if cached:
                        data = {**cached, "model": delivery["model"], "effort": effort or cached.get("effort", "")}
                        self.remember(key, data)
                        await self.send({"type": "ara.transcript", "agentKey": key, "data": data})
        return {"model": delivery.get("model") or "", "effort": effort}

    async def cmd_launch(self, msg: dict) -> dict:
        agent = "codex" if msg.get("agent") == "codex" else "claude"
        device = msg.get("device") or self.device
        raw_dir = (msg.get("dir") or "~").strip()
        task = msg.get("task") or ""
        model = str(msg.get("model") or "")
        if model and not MODEL_RE.match(model):
            raise RuntimeError("Непонятная модель")

        if self.remote(device):
            result = await self.run_json([self.script("pc"), "launch", agent, raw_dir], stdin=task, timeout=40)
            if isinstance(result, dict) and result.get("ok") is False:
                raise RuntimeError(result.get("error") or "ПК не запустил агента")
            return {"device": "pc"}

        directory = Path(raw_dir).expanduser()
        if not directory.is_dir():
            raise RuntimeError(f"Папка не найдена: {raw_dir}")
        command = self.cfg["launch"][agent]
        if model:
            command += f" --model {shlex.quote(model)}"
        if task.strip():
            command += " $ISLAND_TASK"
        await self.open_terminal(directory, command, task)
        return {"device": self.device}

    async def open_terminal(self, directory: Path, command: str, task: str) -> None:
        env = graphical_env()
        env["ISLAND_TASK"] = task
        listen = f"unix:{env['XDG_RUNTIME_DIR']}/codex-agent-{{kitty_pid}}"
        # its own systemd scope: restarting ara-link must not close the agents
        argv = [
            "systemd-run", "--user", "--scope", "--collect", "-q", "--",
            "kitty", "--start-as=minimized", "-o", "allow_remote_control=socket-only", "--listen-on", listen,
            "--directory", str(directory), "fish", "-lc", command,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, env=env, cwd=str(directory),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE, start_new_session=True,
            )
        except FileNotFoundError as error:
            raise RuntimeError("kitty не найден") from error
        try:
            await asyncio.wait_for(proc.wait(), 1.5)
        except asyncio.TimeoutError:
            self.spawn(self.reap(proc))  # окно открылось и работает
            return {"device": self.device}
        err = (await proc.stderr.read()).decode(errors="replace") if proc.stderr else ""
        if proc.returncode:
            raise RuntimeError(err.strip()[-300:] or f"kitty завершился с кодом {proc.returncode}")
        return {"device": self.device}

    @staticmethod
    async def reap(proc) -> None:
        with contextlib.suppress(Exception):
            if proc.stderr:
                await proc.stderr.read()
            await proc.wait()

    async def cmd_ask(self, msg: dict) -> None:
        req = msg.get("reqId")
        chat = str(msg.get("chatId") or "")
        prompt = msg.get("prompt") or ""
        # Only actual uploads/assistant media in this chat can become readable attachments.
        requested = msg.get("attachments") or []
        approved = self.ask_paths.get(chat, set())
        files = []
        for path in requested:
            if path not in approved or not os.path.isfile(path):
                await self.send({"type": "ara.ask.error", "reqId": req, "error": "Вложение недоступно в этом чате. Прикрепи его ещё раз."})
                return
            if path not in files: files.append(path)
        history_text = "\n".join(str(m.get("text") or "") for m in msg.get("history") or [])
        for path in approved:
            if path not in files and path in history_text and os.path.isfile(path) and len(files) < 12: files.append(path)
        payload = {
            "prompt": prompt,
            "files": files,
            "history": msg.get("history") or [],
            "model": msg.get("model") or "sonnet",
            "style": "talk" if msg.get("style") == "talk" else "brief",
            "name": "Ара",
        }
        # Пути из ответа Ары потом можно запросить через ara.file. Текст телефона
        # (вопрос, история) сюда не попадает: иначе любой путь можно было бы
        # «упомянуть» и скачать.
        answer: list[str] = []

        def note(text: str) -> None:
            answer.append(text)
            if chat:
                paths = self.ask_paths.setdefault(chat, set())
                paths.update(media_paths("".join(answer)))
                if len(paths) > 500:
                    self.ask_paths[chat] = set(list(paths)[-500:])
        try:
            proc = await asyncio.create_subprocess_exec(
                self.script("ask"), json.dumps(payload, ensure_ascii=False),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=4 * 1024 * 1024,
            )
        except (FileNotFoundError, PermissionError) as error:
            await self.send({"type": "ara.ask.error", "reqId": req, "error": f"island-ask: {error}"})
            return
        finished = False
        got = False
        stderr = asyncio.create_task(proc.stderr.read()) if proc.stderr else None
        try:
            async def pump():
                nonlocal finished, got
                assert proc.stdout
                async for raw in proc.stdout:
                    line = raw.decode(errors="replace").strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    kind = item.get("t")
                    if kind == "delta":
                        got = True
                        note(item.get("text") or "")
                        await self.send({"type": "ara.ask.delta", "reqId": req, "text": item.get("text") or ""})
                    elif kind == "action":
                        await self.send({"type": "ara.ask.action", "reqId": req, "action": {k: v for k, v in item.items() if k != "t"}})
                    elif kind == "done":
                        finished = True
                        await self.send({"type": "ara.ask.done", "reqId": req})
                    elif kind == "error":
                        finished = True
                        await self.send({"type": "ara.ask.error", "reqId": req, "error": item.get("text") or "Ошибка Ары"})
                await proc.wait()

            await asyncio.wait_for(pump(), 900)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        err = ""
        if stderr:
            with contextlib.suppress(Exception):
                err = (await asyncio.wait_for(stderr, 5)).decode(errors="replace").strip()
        if not finished:
            if got and not proc.returncode:
                await self.send({"type": "ara.ask.done", "reqId": req})
            else:
                await self.send({"type": "ara.ask.error", "reqId": req, "error": err[-300:] or "Ара не ответила"})

    # ---------- файлы ----------

    def path_allowed(self, path: str, key: str | None, chat: str | None) -> bool:
        """Отдаём только медиа, которые показаны в переписке: точные пути из полей
        images/videos или целые пути из текста агента / ответа Ары. Текст,
        написанный с телефона, не считается — иначе можно «упомянуть» любой файл."""
        if not path.startswith("/") or "\x00" in path or not MEDIA_RE.search(path):
            return False
        allowed: set[str] = set()
        if chat:
            allowed |= self.ask_paths.get(chat, set())
        data = self.transcripts.get(key or "") or {}
        for message in data.get("messages") or []:
            for field in ("images", "videos"):
                allowed.update(p for p in message.get(field) or [] if isinstance(p, str))
            if message.get("role") == "assistant":
                allowed.update(media_paths(message.get("text") or ""))
        if path not in allowed:
            return False
        # Симлинк вроде shot.png -> ~/.ssh/id_ed25519 не пройдёт: цель тоже должна быть медиа
        return bool(MEDIA_RE.search(os.path.realpath(path)))

    async def cmd_file(self, msg: dict) -> None:
        req = msg.get("reqId")
        path = str(msg.get("path") or "")
        key = msg.get("agentKey")
        chat = msg.get("chatId")
        if key and key not in self.transcripts and key in self.watch:
            with contextlib.suppress(Exception):
                self.remember(key, await self.fetch_transcript(self.watch[key]) or {})
        if not self.path_allowed(path, key, chat):
            raise RuntimeError("Этот файл не упоминается в переписке")
        device = key.split(":")[1] if key and key.count(":") >= 2 else self.device
        limit = int(self.cfg["maxFileMb"]) * 1024 * 1024
        # ara-pc уже скачивает картинки ПК в ~/.cache/notch-island/pc и подменяет
        # пути в переписке на локальные: такие файлы берём с диска ноутбука
        if self.remote(device) and os.path.isfile(path):
            device = self.device
        if self.remote(device):
            host = self.cfg.get("pcSsh")
            if not host:
                raise RuntimeError("Файлы с ПК: задай pcSsh в конфиге ara-link")
            with tempfile.NamedTemporaryFile(prefix="ara-", suffix=Path(path).suffix, delete=False) as tmp:
                local = tmp.name
            try:
                code, _, err = await self.run(["sh", "-c", f"ssh -o BatchMode=yes {shlex.quote(host)} cat -- {shlex.quote(shlex.quote(path))} > {shlex.quote(local)}"], timeout=300)
                if code != 0:
                    raise RuntimeError(err.strip()[-300:] or "ПК не отдал файл")
                if os.path.getsize(local) > limit:
                    raise RuntimeError("Файл слишком большой")
                await asyncio.to_thread(self.upload_blob, local, req)
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(local)
            return
        if not os.path.isfile(path):
            raise RuntimeError("Файл не найден")
        if os.path.getsize(path) > limit:
            raise RuntimeError("Файл слишком большой")
        await asyncio.to_thread(self.upload_blob, path, req)

    def upload_blob(self, path: str, req: str) -> None:
        query = urllib.parse.urlencode({"token": self.cfg["token"], "reqId": req})
        size = os.path.getsize(path)
        with open(path, "rb") as body:
            request = urllib.request.Request(
                f"{self.api}/ara/blob?{query}", data=body, method="POST",
                headers={"Content-Type": "application/octet-stream", "Content-Length": str(size)},
            )
            try:
                with urllib.request.urlopen(request, timeout=600) as response:
                    response.read()
            except urllib.error.HTTPError as error:
                detail = error.read().decode(errors="replace")[:200]
                raise RuntimeError(f"Сервер не принял файл ({error.code}) {detail}") from error

    def download_blob(self, url: str, target: Path) -> None:
        sep = "&" if "?" in url else "?"
        full = f"{self.api}{url}{sep}token={urllib.parse.quote(self.cfg['token'])}"
        target.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(full, timeout=300) as response, open(target, "wb") as out:
            while chunk := response.read(1 << 16):
                out.write(chunk)

    async def cmd_upload(self, msg: dict) -> dict:
        url = str(msg.get("url") or "")
        if not url.startswith("/ara/blob/"):
            raise RuntimeError("Неверная ссылка на файл")
        name = safe_name(str(msg.get("name") or "photo.jpg"))
        device = msg.get("device") or self.device
        if self.remote(device):
            host = self.cfg.get("pcSsh")
            if not host:
                raise RuntimeError("Фото на ПК: задай pcSsh в конфиге ara-link")
            with tempfile.TemporaryDirectory(prefix="ara-") as tmp:
                local = Path(tmp) / name
                await asyncio.to_thread(self.download_blob, url, local)
                if name.endswith('.ara-review.json'):
                    self.validate_video_review(local)
                local = await asyncio.to_thread(agent_picture, local)
                name = local.name
                inbox = self.cfg["pcInboxDir"].replace("~", "$HOME", 1) if self.cfg["pcInboxDir"].startswith("~") else self.cfg["pcInboxDir"]
                remote_cmd = f'mkdir -p "{inbox}" && cat > "{inbox}/{name}" && realpath "{inbox}/{name}"'
                code, out, err = await self.run(
                    ["sh", "-c", f"ssh -o BatchMode=yes {shlex.quote(host)} {shlex.quote(remote_cmd)} < {shlex.quote(str(local))}"],
                    timeout=300,
                )
                if code != 0 or not out.strip():
                    raise RuntimeError(err.strip()[-300:] or "ПК не принял фото")
                target_path = out.strip().splitlines()[-1]
                if name.endswith('.ara-review.json'):
                    code, out, err = await self.run(['ssh', '-o', 'BatchMode=yes', host,
                        'python3 ~/.config/quickshell/ara/scripts/ara-video-review < ' + shlex.quote(target_path)], timeout=45)
                    result = json.loads(out or '{}')
                    if code or not result.get('path'):
                        raise RuntimeError(result.get('error') or err[-300:] or 'Не удалось сохранить кадр')
                    if msg.get("chatId"): self.ask_paths.setdefault(str(msg["chatId"]), set()).add(result["path"])
                    return result
                if msg.get("chatId"): self.ask_paths.setdefault(str(msg["chatId"]), set()).add(target_path)
                return {"path": target_path}
        target = Path(self.cfg["inboxDir"]).expanduser() / name
        await asyncio.to_thread(self.download_blob, url, target)
        target = await asyncio.to_thread(agent_picture, target)
        if name.endswith('.ara-review.json'):
            self.validate_video_review(target)
            helper = str(Path.home() / '.config/quickshell/ara/scripts/ara-video-review')
            code, out, err = await self.run(['sh', '-c', 'python3 ' + shlex.quote(helper) + ' < ' + shlex.quote(str(target))], timeout=45)
            result = json.loads(out or '{}')
            if code or not result.get('path'):
                raise RuntimeError(result.get('error') or err[-300:] or 'Не удалось сохранить кадр')
            if msg.get("chatId"): self.ask_paths.setdefault(str(msg["chatId"]), set()).add(result["path"])
            return result
        if msg.get("chatId"): self.ask_paths.setdefault(str(msg["chatId"]), set()).add(str(target))
        return {"path": str(target)}

    def validate_video_review(self, path: Path) -> None:
        if path.stat().st_size > 2_000_000:
            raise RuntimeError('Слишком большой рисунок')
        review = json.loads(path.read_text())
        source = str(review.get('source') or '')
        if not (any(self.path_allowed(source, key, None) for key in self.transcripts)
                or any(self.path_allowed(source, None, chat) for chat in self.ask_paths)):
            raise RuntimeError('Видео не упоминается в переписке')

    # ---------- приём сообщений ----------

    async def reply(self, msg: dict, handler) -> None:
        req = msg.get("reqId")
        try:
            extra = await handler(msg)
            if extra is not None:
                await self.send({"type": "ara.result", "reqId": req, "ok": True, **extra})
        except Exception as error:  # noqa: BLE001 — любую ошибку показываем на телефоне
            log.warning("%s: %s", msg.get("type"), error)
            await self.send({"type": "ara.result", "reqId": req, "ok": False, "error": str(error) or "Ошибка"})

    async def handle(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "ara.conversations":
            if getattr(self, "conversation_sync", None): self.conversation_sync.incoming = msg
        elif kind == "ara.peer-state":
            cache = Path.home() / ".cache/notch-island/pc-status.json"
            cache.parent.mkdir(parents=True, exist_ok=True)
            data = {k: msg.get(k) for k in ("sessions", "recent", "devices", "offline")}
            # 23.11: the other computer's asleep dialogs come with a negative term (for the phone);
            # tito shows them itself from ara-pc paused, so they must not turn up twice
            data["sessions"] = [a for a in data.get("sessions") or [] if not (isinstance(a, dict) and isinstance(a.get("term"), int) and a["term"] < 0)]
            for position, agent in enumerate(data.get("sessions") or []):
                agent["place"] = position
            data["relay"] = True
            with tempfile.NamedTemporaryFile(mode="w", dir=cache.parent, delete=False) as file:
                json.dump(data, file, ensure_ascii=False)
                temporary = file.name
            os.replace(temporary, cache)
        elif kind == "ara.watch":
            for entry in msg.get("agents") or []:
                if entry.get("device") == self.device and entry.get("transcript"):
                    marker = Path.home() / ".config/quickshell/ara/scripts/ara-touch"
                    if marker.is_file():
                        self.spawn(self.run([str(marker), entry["transcript"]], timeout=5))
            self.on_watch(msg.get("agents") or [])
        elif kind == "ara.refresh":
            if time.monotonic() - getattr(self, "refresh_at", -1e9) >= 1:
                self.refresh_at = time.monotonic()
                self.spawn(self.send_fresh_snapshot())
        elif kind == "ara.send":
            self.spawn(self.reply(msg, self.cmd_send))
        elif kind == "ara.stop":
            self.spawn(self.reply(msg, self.cmd_stop))
        elif kind == "ara.rename":
            self.spawn(self.reply(msg, self.cmd_rename))
        elif kind == "ara.model":
            self.spawn(self.reply(msg, self.cmd_model))
        elif kind == "ara.mascot":
            self.spawn(self.reply(msg, self.cmd_mascot))
        elif kind == "ara.move":
            self.spawn(self.reply(msg, self.cmd_move))
        elif kind == "ara.close":
            self.spawn(self.reply(msg, self.cmd_close))
        elif kind == "ara.key":
            self.spawn(self.reply(msg, self.cmd_key))
        elif kind == "ara.transcribe":
            self.spawn(self.reply(msg, self.cmd_transcribe))
        elif kind == "ara.launch":
            self.spawn(self.reply(msg, self.cmd_launch))
        elif kind == "ara.upload":
            self.spawn(self.reply(msg, self.cmd_upload))
        elif kind == "ara.file":
            async def file(m):
                await self.cmd_file(m)  # успех сервер сообщит сам, получив файл
            self.spawn(self.reply(msg, file))
        elif kind == "ara.ask":
            self.spawn(self.cmd_ask(msg))
        elif kind == "error":
            log.error("сервер: %s", msg.get("message"))

    async def session(self) -> None:
        async with ws_connect(ws_url(self.cfg), max_size=16 * 1024 * 1024, open_timeout=20, ping_interval=20, ping_timeout=30) as ws:
            self.ws = ws
            self.tx_seen.clear()
            self.tx_mtime.clear()
            self.watch = {}
            log.info("на связи с %s как %s", self.api, self.device)
            await self.send({"type": "ara.hello", "device": self.device, "version": VERSION})
            self.conversation_sync = ConversationSync(self.api, self.cfg["token"], self.device)
            loops = [asyncio.create_task(self.version_loop()), asyncio.create_task(self.snapshot_loop()), asyncio.create_task(self.watch_loop()), *([asyncio.create_task(self.conversation_sync.run())] if self.cfg.get("conversationSync", True) else [])]
            try:
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if isinstance(msg, dict):
                        await self.handle(msg)
            finally:
                self.ws = None
                for task in loops:
                    task.cancel()
                for task in loops:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task

    async def forever(self) -> None:
        delay = 1.0
        while not self.stopping:
            started = time.monotonic()
            try:
                await self.session()
                log.warning("сервер закрыл соединение")
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                code = getattr(getattr(error, "rcvd", None), "code", None)
                if code == 4401 or "invalid token" in str(error):
                    log.error("сервер не принял ключ устройства — выдай новый в приложении")
                    delay = 60
                else:
                    log.warning("нет связи: %s", error)
            if time.monotonic() - started > 60:
                delay = 1.0
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


def main() -> None:
    parser = argparse.ArgumentParser(description="ara-link: связь компьютера с мобильной «Арой»")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--check", action="store_true", help="напечатать снимок агентов и выйти")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if os.environ.get("ARA_LINK_DEBUG") else logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    link = AraLink(load_config(args.config))

    if args.check:
        print(json.dumps(asyncio.run(link.snapshot()), ensure_ascii=False, indent=2))
        return

    async def runner():
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, task.cancel)
        with contextlib.suppress(asyncio.CancelledError):
            await link.forever()

    asyncio.run(runner())


if __name__ == "__main__":
    main()
