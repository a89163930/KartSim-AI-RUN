#!/usr/bin/env python3
"""kart-arena 赛事服务：房间大厅 + 凑人开赛 + race-probe 权威跑图 + 观战回放。

  python3 arena_server.py [--port 8899] [--host 0.0.0.0]

只在本机/局域网自测用；公网映射尚未开启。
一张图锁死 village_R01（v1 先不做选图），车型在 0(练习车)/1587(疾影迅) 里二选一。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
TRAIN = HERE.parent                       # kart-train/
WEBCLONE = TRAIN / "webclone"
RACE_PROBE = WEBCLONE / "bench" / "race_probe.py"
CLIENT = WEBCLONE / "KartSim-src" / "client"
DRIVERS = WEBCLONE / "live" / "drivers"
DATA = HERE / "data"
ROOMS = DATA / "rooms"
WEB = HERE / "web"

LOCKED_TRACK = "village_R01"
LOCKED_TRACK_NAME = "城镇 高速公路"
LOCKED_LAPS = 2
LOCKED_KART = 1587                              # 疾影迅，国服标准速度、无改无宠裸车
LOCKED_KART_NAME = "疾影 迅"
KARTS = {LOCKED_KART: LOCKED_KART_NAME}         # 本届只允许这一辆
BASELINE = DRIVERS / "village_R01-k1587.json"   # 补位用的官方基准车
CAPACITIES = (2, 4, 6, 8)
MAX_DRIVER = 16 * 1024 * 1024
AUTOSTART_DELAY = 10.0                    # 凑够人后倒计时秒数
RACE_SECONDS = 260
CONTROL_KEYS = [None, None]               # 运行时填充，见 data/control_keys.txt

state_lock = threading.RLock()
queue: "list[str]" = []
STATE: dict = {"teams": {}, "rooms": {}, "order": []}
STATE_FILE = DATA / "state.json"


def now() -> float:
    return time.time()


def save() -> None:
    with state_lock:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(STATE, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)


def load() -> None:
    if STATE_FILE.exists():
        try:
            STATE.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))
        except Exception as exc:                          # noqa: BLE001
            print(f"[arena] state.json 读失败，用空状态启动：{exc}")


def room_id(name: str) -> str:
    return "r" + hashlib.sha1(f"{name}{now()}{secrets.token_hex(4)}".encode()).hexdigest()[:6]


def bad(code: str, message: str, status: int = 400) -> "Exception":
    return ApiError(code, message, status)


class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def validate_driver(path: Path) -> dict:
    """只接受与本赛制完全一致的司机文件；不一致就给出人能看懂的原因。"""
    if not path.exists() or path.stat().st_size > MAX_DRIVER:
        raise bad("DRIVER_TOO_LARGE", "司机文件缺失或超过 16MB")
    try:
        model = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:                              # noqa: BLE001
        raise bad("DRIVER_BAD_JSON", f"司机文件不是合法 JSON：{exc}") from exc
    if str(model.get("track", "")).lower() != LOCKED_TRACK.lower():
        raise bad("WRONG_TRACK", f"本届只跑 {LOCKED_TRACK}（{LOCKED_TRACK_NAME}），"
                                 f"这份模型是 {model.get('track')}")
    if int(model.get("laps", -1)) != LOCKED_LAPS:
        raise bad("WRONG_LAPS", f"圈数必须是 {LOCKED_LAPS}，这份是 {model.get('laps')}")
    if int(model.get("kart", -1)) != LOCKED_KART:
        raise bad("WRONG_KART", f"本届锁死车型 {LOCKED_KART_NAME}（{LOCKED_KART}），"
                                f"这份模型用的是 {model.get('kart')}")
    if int(model.get("tickMs", -1)) != 16 or int(model.get("obsDim", -1)) != 82:
        raise bad("OBSOLETE_MODEL", "司机必须是 tickMs=16、obsDim=82 的当代模型")
    if not str(model.get("name", "")).strip():
        raise bad("DRIVER_NO_NAME", "司机文件缺少赛道名")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"track": LOCKED_TRACK, "laps": LOCKED_LAPS, "kart": int(model["kart"]),
            "sha256": digest, "seconds": model.get("seconds"), "trainingRun": model.get("source")}


def enqueue(room: str) -> None:
    with state_lock:
        queue.append(room)
        STATE["rooms"][room]["status"] = "racing"
        STATE["rooms"][room]["started_at"] = now()
    save()


def start_room(room: str, key: str) -> dict:
    with state_lock:
        entry = STATE["rooms"].get(room)
        if not entry:
            raise bad("NO_ROOM", "房间不存在", 404)
        if entry["status"] != "lobby":
            raise bad("NOT_LOBBY", f"房间当前是 {entry['status']}，不能开赛")
        host_ok = CONTROL_KEYS[0] == key or entry["host"] == key
        if not host_ok:
            raise bad("NOT_HOST", "只有房主能开赛", 403)
        seats = entry["seats"]
        if len(seats) < 1:
            raise bad("EMPTY", "房间没人")
        missing = [s["team"] for s in seats if not s.get("driver")]
        if missing:
            raise bad("NO_DRIVER", "这些队伍还没交司机文件: " + "、".join(missing))
        entry["fill"] = len(seats) < entry["capacity"]
    enqueue(room)
    with state_lock:
        return dict(STATE["rooms"][room])


def build_lineup(room: str) -> Path:
    """名单 + 空位补官方基准 AI；写到房间目录，路径全用绝对路径。"""
    with state_lock:
        entry = json.loads(json.dumps(STATE["rooms"][room]))
    participants = [{"id": s["team"], "name": s["display"], "driver": s["driver"]} for s in entry["seats"]]
    baseline = str(BASELINE.resolve())
    slot = len(participants)
    while slot < entry["capacity"]:
        participants.append({"id": f"baseline-{slot + 1}", "name": f"官方基准 {slot + 1}",
                             "driver": baseline})
        slot += 1
    path = ROOMS / room / "lineup.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": "kart-lineup", "version": 1,
                               "participants": participants}, ensure_ascii=False, indent=1),
                    encoding="utf-8")
    return path


def run_race(room: str) -> None:
    out = ROOMS / room / "race.json"
    try:
        lineup = build_lineup(room)
    except Exception as exc:
        with state_lock:
            STATE["rooms"][room].update(status="error", error="名单构建失败: " + str(exc),
                                        finished_at=now())
        save()
        return
    env = dict(os.environ)
    env["PATH"] = f"{Path.home() / '.local' / 'bin'}:{env.get('PATH', '')}"
    cmd = [sys.executable, str(RACE_PROBE), "--client", str(CLIENT),
           "--lineup", str(lineup), "--out", str(out), "--seconds", str(RACE_SECONDS)]
    started = now()
    try:
        proc = subprocess.run(cmd, cwd=str(WEBCLONE / "bench"), env=env,
                              capture_output=True, text=True, timeout=900)
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
            with state_lock:
                STATE["rooms"][room].update(status="error", error=" / ".join(tail),
                                            finished_at=now())
            save()
            return
        race = json.loads(out.read_text(encoding="utf-8"))
    except Exception as exc:                              # noqa: BLE001
        with state_lock:
            STATE["rooms"][room].update(status="error", error=str(exc), finished_at=now())
        save()
        return

    standings = [{"rank": s["rank"], "slot": s["slot"], "outcome": s["outcome"],
                  "raceMs": s["raceMs"], "name": None} for s in race.get("standings", [])]
    with state_lock:
        entry = STATE["rooms"][room]
        names = {i: s["display"] for i, s in enumerate(entry["seats"])}
        for row in standings:
            row["name"] = names.get(row["slot"], "官方基准 " + str(row["slot"] + 1))
        entry.update(status="finished", standings=standings,
                     statistics=race.get("statistics"), metadata=race.get("metadata"),
                     participants=race.get("participants"), provenance=race.get("provenance"),
                     simSeconds=round(now() - started, 1), finished_at=now(), error=None)
        for seat in entry["seats"]:
            seat["lastRank"] = next((s["rank"] for s in standings
                                     if s.get("driverSha") == seat["sha256"]), None)
    save()
    print(f"[arena] {room} 跑完 {len(standings)} 车 用时 {now() - started:.1f}s")


def worker() -> None:
    while True:
        room = None
        with state_lock:
            if queue:
                room = queue.pop(0)
        if room is None:
            time.sleep(0.4)
            continue
        try:
            run_race(room)
        except Exception as exc:                          # noqa: BLE001
            print(f"[arena] {room} 崩了：{exc}")


def autostart_ticker() -> None:
    """凑够人 -> 倒计时 -> 自动开赛。"""
    while True:
        time.sleep(1.0)
        due = []
        with state_lock:
            for room, entry in STATE["rooms"].items():
                if entry["status"] != "lobby" or not entry.get("autostart_at"):
                    continue
                if len(entry["seats"]) < entry["capacity"]:
                    entry["autostart_at"] = None
                    continue
                if now() >= entry["autostart_at"]:
                    due.append(room)
        for room in due:
            print(f"[arena] {room} 凑够人，自动开赛")
            try:
                enqueue(room)
            except Exception as exc:                      # noqa: BLE001
                print(f"[arena] {room} 自动开赛失败：{exc}")
        if due:
            save()


class Handler(BaseHTTPRequestHandler):
    server_version = "kart-arena/1"

    def log_message(self, fmt: str, *args) -> None:      # 安静点
        if "-v" in sys.argv:
            super().log_message(fmt, *args)

    # ---------- 基础 ----------
    def send_json(self, payload, status: int = 200, gz: bool = False) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if gz:
            raw = gzip.compress(raw, 4)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(raw)

    def send_bytes(self, raw: bytes, ctype: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_DRIVER + 65536:
            raise bad("BODY_TOO_LARGE", "请求体过大", 413)
        return self.rfile.read(length)

    def token(self) -> str:
        return self.headers.get("X-Team-Token") or self.headers.get("X-Admin-Token") or ""

    def pub_room(self, entry: dict, full: bool = False) -> dict:
        out = {"id": entry["id"], "name": entry["name"], "capacity": entry["capacity"],
               "kart": entry["kart"], "kartName": KARTS[entry["kart"]], "status": entry["status"],
               "joined": len(entry["seats"]), "track": LOCKED_TRACK, "laps": LOCKED_LAPS,
               "countdown": max(0, int((entry.get("autostart_at") or 0) - now())),
               "simSeconds": entry.get("simSeconds")}
        if full:
            out.update(seats=[{"display": s["display"], "team": s["team"],
                               "sha256": s["sha256"][:12], "kart": s["kart"]} for s in entry["seats"]],
                       standings=entry.get("standings"), statistics=entry.get("statistics"),
                       metadata=entry.get("metadata"), error=entry.get("error"),
                       provenance=entry.get("provenance"))
        return out

    # ---------- 路由 ----------
    def do_GET(self) -> None:                            # noqa: N802
        try:
            self.route_get()
        except ApiError as exc:
            self.send_json({"error": exc.code, "message": exc.message}, exc.status)
        except BrokenPipeError:
            pass
        except Exception as exc:                          # noqa: BLE001
            self.send_json({"error": "SERVER", "message": str(exc)}, 500)

    def route_get(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        if route.startswith("/api/"):
            return self.api_get(route)
        return self.static(route)

    def api_get(self, route: str) -> None:
        if route == "/api/health":
            return self.send_json({"ok": True, "track": LOCKED_TRACK, "rooms": len(STATE["rooms"]),
                                   "racing": len(queue), "time": now()})
        if route == "/api/config":
            return self.send_json({"track": LOCKED_TRACK, "trackName": LOCKED_TRACK_NAME,
                                   "laps": LOCKED_LAPS, "kart": LOCKED_KART, "kartName": LOCKED_KART_NAME,
                                   "kartChoices": KARTS, "kartLocked": True,
                                   "capacities": list(CAPACITIES), "baseline": True})
        if route == "/api/rooms":
            with state_lock:
                items = [self.pub_room(e) for e in STATE["rooms"].values()]
            order = {"lobby": 0, "racing": 1, "finished": 2, "error": 3}
            items.sort(key=lambda r: (order.get(r["status"], 9), -r.get("joined", 0)))
            return self.send_json({"rooms": items, "track": LOCKED_TRACK,
                                   "trackName": LOCKED_TRACK_NAME, "laps": LOCKED_LAPS})
        if route.startswith("/api/rooms/"):
            rest = route[len("/api/rooms/"):]
            if rest.endswith("/trace"):
                room = rest[:-6]
                path = ROOMS / room / "race.json"
                if not path.exists():
                    raise bad("NO_TRACE", "这还没有跑完", 404)
                return self.send_bytes(gzip.compress(path.read_bytes(), 4),
                                       "application/json") if self.accepts_gzip() else \
                    self.send_bytes(path.read_bytes(), "application/json")
            with state_lock:
                entry = STATE["rooms"].get(rest)
            if not entry:
                raise bad("NO_ROOM", "房间不存在", 404)
            return self.send_json(self.pub_room(entry, full=True))
        raise bad("NOT_FOUND", "没有这个接口", 404)

    def accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "")

    def static(self, route: str) -> None:
        if route in ("/", ""):
            route = "/index.html"
        target = (WEB / route.lstrip("/")).resolve()
        if not str(target).startswith(str(WEB.resolve())) or not target.is_file():
            target = WEB / "index.html"
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.name.endswith((".html", ".js", ".css")):
            ctype += "; charset=utf-8"
        self.send_bytes(target.read_bytes(), ctype)

    def do_POST(self) -> None:                           # noqa: N802
        try:
            self.route_post()
        except ApiError as exc:
            self.send_json({"error": exc.code, "message": exc.message}, exc.status)
        except BrokenPipeError:
            pass
        except Exception as exc:                          # noqa: BLE001
            self.send_json({"error": "SERVER", "message": str(exc)}, 500)

    def route_post(self) -> None:
        route = urllib.parse.urlparse(self.path).path
        raw = self.body()
        payload = json.loads(raw or b"{}")

        if route == "/api/teams":
            name = str(payload.get("name") or "").strip()
            if not 1 <= len(name) <= 32:
                raise bad("BAD_TEAM", "队伍名 1–32 个字符")
            with state_lock:
                team = STATE["teams"].get(name)
                if not team:
                    team = {"token": CONTROL_KEYS[1] if name == "organizer" else "t" + secrets.token_hex(8),
                            "name": name, "created": now()}
                    STATE["teams"][name] = team
                    save()
                return self.send_json({"team": name, "token": team["token"],
                                       "created": team["created"]})

        if route == "/api/rooms":
            name = str(payload.get("name") or "").strip()
            capacity = int(payload.get("capacity", 8))
            requested = payload.get("kart")
            if requested is not None and int(requested) != LOCKED_KART:
                raise bad("KART_LOCKED", f"本届统一用车 {LOCKED_KART_NAME}（{LOCKED_KART}），不能自选车型")
            kart = LOCKED_KART
            if capacity not in CAPACITIES:
                raise bad("BAD_CAPACITY", f"人数只能 {CAPACITIES}")
            if kart not in KARTS:
                raise bad("BAD_KART", f"车型只能 {list(KARTS)}")
            token = self.token()
            team = self.team_of(token)
            rid = room_id(name or team["name"])
            (ROOMS / rid).mkdir(parents=True, exist_ok=True)
            entry = {"id": rid, "name": (name or f"{team['name']}的房")[:40], "host": token,
                     "capacity": capacity, "kart": kart, "status": "lobby", "seats": [],
                     "autostart_at": None, "created_at": now(), "seats_idx": []}
            with state_lock:
                STATE["rooms"][rid] = entry
                save()
            self.join_room(rid, token, kart, payload.get("driver"))
            return self.send_json(self.pub_room(entry, full=True))

        if route.startswith("/api/rooms/") and route.endswith("/join"):
            rid = route[len("/api/rooms/"):-len("/join")]
            return self.send_json(self.join_room(rid, self.token(), payload.get("kart"),
                                                 payload.get("driver")))
        if route.startswith("/api/rooms/") and route.endswith("/leave"):
            rid = route[len("/api/rooms/"):-len("/leave")]
            return self.send_json(self.leave_room(rid, self.token()))
        if route.startswith("/api/rooms/") and route.endswith("/start"):
            rid = route[len("/api/rooms/"):-len("/start")]
            return self.send_json(self.pub_room(start_room(rid, self.token()), full=True))
        if route.startswith("/api/rooms/") and route.endswith("/countdown"):
            rid = route[len("/api/rooms/"):-len("/countdown")]
            return self.send_json(self.countdown(rid))
        if route == "/api/rooms/reset":
            if self.token() != CONTROL_KEYS[0]:
                raise bad("NOT_ADMIN", "需要开赛 token", 403)
            with state_lock:
                for entry in STATE["rooms"].values():
                    if entry["status"] in ("error", "finished"):
                        entry["status"] = "lobby"
                save()
            return self.send_json({"ok": True})
        raise bad("NOT_FOUND", "没有这个接口", 404)

    def team_of(self, token: str) -> dict:
        with state_lock:
            for team in STATE["teams"].values():
                if team["token"] == token:
                    return team
        raise bad("NO_TEAM", "缺少或未知的 X-Team-Token", 401)

    def countdown(self, rid: str) -> dict:
        with state_lock:
            entry = STATE["rooms"].get(rid)
            if not entry:
                raise bad("NO_ROOM", "房间不存在", 404)
            if len(entry["seats"]) >= entry["capacity"]:
                entry["autostart_at"] = now() + AUTOSTART_DELAY
            else:
                entry["autostart_at"] = None
            save()
            return self.pub_room(entry)

    def leave_room(self, rid: str, token: str) -> dict:
        with state_lock:
            entry = STATE["rooms"].get(rid)
            if not entry:
                raise bad("NO_ROOM", "房间不存在", 404)
            if entry["status"] != "lobby":
                raise bad("RACING", "已开始，不能退")
            before = len(entry["seats"])
            entry["seats"] = [s for s in entry["seats"] if s["token"] != token]
            entry["autostart_at"] = None
            if not entry["seats"]:
                entry["host"] = None
            save()
            return {"removed": before - len(entry["seats"]), **self.pub_room(entry)}

    def join_room(self, rid: str, token: str, kart, driver_b64) -> dict:
        team = self.team_of(token)
        with state_lock:
            entry = STATE["rooms"].get(rid)
            if not entry:
                raise bad("NO_ROOM", "房间不存在", 404)
            if entry["status"] != "lobby":
                raise bad("NOT_LOBBY", f"房间是 {entry['status']}，进不去了")
            if len(entry["seats"]) >= entry["capacity"]:
                raise bad("FULL", "这房满了，去别的房")
            again = next((s for s in entry["seats"] if s["token"] == token), None)
            wanted = kart if kart is not None else entry["kart"]
            if int(wanted) != int(entry["kart"]):
                raise bad("KART_MISMATCH", f"这房统一用 {KARTS[entry['kart']]}")

        saved = None
        if driver_b64:
            import base64
            blob = base64.b64decode(driver_b64)
            if len(blob) > MAX_DRIVER:
                raise bad("DRIVER_TOO_LARGE", "司机文件超过 16MB")
            saved = ROOMS / rid / f"{team['name']}.driver.json"
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_bytes(blob)
            try:
                meta = validate_driver(saved)
                if meta["kart"] != entry["kart"]:
                    raise bad("KART_MISMATCH", f"你的模型是 {KARTS.get(meta['kart'])}，"
                                               f"这房用 {KARTS[entry['kart']]}")
            except ApiError:
                saved.unlink(missing_ok=True)     # 不收不合格的司机文件，别占着座位
                raise
            sha = meta["sha256"]
            trained = meta.get("seconds")
        else:
            sha, trained = "pending", None
            saved = None

        with state_lock:
            if again is not None:
                # 已经在房里：这次是重交司机，不是重复占位（命令幂等）
                old = again.get("driver")
                if saved is not None:
                    if old and old != str(saved):
                        Path(old).unlink(missing_ok=True)
                    again["driver"] = str(saved)
                    again["sha256"] = sha
                    again["trainedSeconds"] = trained
            else:
                entry["seats"].append({"team": team["name"], "token": token,
                                       "display": team["name"][:24], "sha256": sha,
                                       "kart": entry["kart"], "driver": str(saved) if saved else None,
                                       "trainedSeconds": trained, "joined": now()})
            entry["seats_idx"] = [{"id": s["team"], "name": s["display"],
                                   "driverSha": s["sha256"]} for s in entry["seats"]]
            if len(entry["seats"]) >= entry["capacity"]:
                entry["autostart_at"] = now() + AUTOSTART_DELAY
            save()
            return self.pub_room(entry, full=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--host", default="0.0.0.0")
    args, rest = ap.parse_known_args()
    sys.argv = [sys.argv[0], *rest]

    for path in (DATA, ROOMS):
        path.mkdir(parents=True, exist_ok=True)
    keys_file = DATA / "control_keys.txt"
    if not keys_file.exists():
        CONTROL_KEYS[0] = secrets.token_hex(12)
        CONTROL_KEYS[1] = secrets.token_hex(16)
        keys_file.write_text("admin " + CONTROL_KEYS[0] + chr(10) + "organizer " + CONTROL_KEYS[1] + chr(10),
                             encoding="utf-8")
        os.chmod(keys_file, 0o600)
        print("[arena] wrote data/control_keys.txt")
    else:
        parts = keys_file.read_text(encoding="utf-8").split()
        CONTROL_KEYS[0], CONTROL_KEYS[1] = parts[1], parts[3]

    if not (WEB / "index.html").exists():
        print(f"[arena] 缺少 {WEB / 'index.html'}，网页会 404", file=sys.stderr)

    load()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=autostart_ticker, daemon=True).start()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    ips = [i for i in (shutil.which("hostname") and
           subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split())]
    print(f"[arena] 赛事服务 http://{args.host}:{args.port}/  锁图 {LOCKED_TRACK} {LOCKED_TRACK_NAME}")
    for ip in ips[:3]:
        print(f"[arena]   局域网直达  http://{ip}:{args.port}/")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
