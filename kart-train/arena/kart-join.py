#!/usr/bin/env python3
"""一条命令参赛：登记队伍 → 建房或进房 → 交本地训练好的司机 → 等开赛 → 看名次。

  # 建房当房主（默认 8 人满开）
  python kart-join.py --team 我的车队 --create --capacity 8

  # 进别人的房
  python kart-join.py --team 我的车队 --join r1a2b3c

  --driver 指向你本机训练导出的司机 JSON；不给就当占位，之后用面板里"查看/上传"再交。
  --server 默认 http://127.0.0.1:8899（内网自测），别人填 http://192.168.3.3:8899

只依赖 Python 标准库，不需要 pip 装东西。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

CRED = Path(os.environ.get("KART_ARENA_HOME", str(Path.home() / ".kart-arena")))
STATUS_MARK = {"lobby": "等人中", "racing": "比赛进行中", "finished": "已出成绩", "error": "出错"}


def api(server: str, route: str, token: str | None = None, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(server.rstrip("/") + route, data=data,
                                 headers={"Content-Type": "application/json",
                                          **({"X-Team-Token": token} if token else {})},
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"{}"), resp.status
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read() or b"{}"), exc.code
        except Exception:                                  # noqa: BLE001
            return {"error": "HTTP", "message": str(exc)}, exc.code
    except Exception as exc:                               # noqa: BLE001
        return {"error": "UNREACHABLE", "message": f"连不上 {server}：{exc}"}, 0


def say(text: str) -> None:
    print(text, flush=True)


def die(payload: dict) -> None:
    say(f"✗ {payload.get('error')}: {payload.get('message')}")
    raise SystemExit(1)


def load_token(team: str) -> str | None:
    if not CRED.exists():
        return None
    try:
        return json.loads(CRED.read_text(encoding="utf-8")).get(team, {}).get("token")
    except Exception:                                      # noqa: BLE001
        return None


def save_token(team: str, token: str) -> None:
    CRED.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if CRED.exists():
        try:
            data = json.loads(CRED.read_text(encoding="utf-8"))
        except Exception:                                  # noqa: BLE001
            data = {}
    data.setdefault(team, {})["token"] = token
    CRED.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(CRED, 0o600)
    except OSError:
        pass


def driver_payload(path: str | None) -> str | None:
    if not path:
        return None
    file = Path(path).expanduser()
    if not file.is_file():
        die({"error": "NO_DRIVER", "message": f"找不到司机文件 {file}"})
    return base64.b64encode(file.read_bytes()).decode()


def watch(server: str, room: str, wait: float) -> None:
    say("⏳ 等开赛（Ctrl-C 退出，不影响你在房里的位置）")
    last = None
    start = time.time()
    while wait <= 0 or time.time() - start < wait:
        entry, status = api(server, f"/api/rooms/{room}")
        if status != 200:
            die(entry)
        state = entry.get("status")
        line = f"[{STATUS_MARK.get(state, state)}] {entry.get('name')} " \
               f"{entry.get('joined')}/{entry.get('capacity')}  seat={entry.get('kartName')}"
        if entry.get("countdown"):
            line += f"  {entry['countdown']}s 后自动开赛"
        if line != last:
            say("  " + line)
            last = line
        if state == "finished":
            say("")
            say("—— 名次 ——")
            for row in entry.get("standings") or []:
                flag = "🏆" if row["rank"] == 1 else "  "
                secs = row["raceMs"] / 1000
                say(f"{flag} P{row['rank']:<2} slot{row['slot']} {row['outcome']:<8} {secs:.3f}s")
            stats = entry.get("statistics") or {}
            bursts = stats.get("slipstreamEvents")
            if bursts is None:
                bursts = sum(stats.get("slipstreamCounts") or [])
            say(f"\n碰撞响应 {stats.get('contacts')} 次 · 尾流爆发 {bursts} 次 "
                f"· 服务端模拟 {entry.get('simSeconds')}s")
            say(f"观战页：{server.rstrip('/')}/?room={room}")
            return
        if state == "error":
            die({"error": "RACE_ERROR", "message": entry.get("error")})
        time.sleep(2.0)


def main() -> None:
    ap = argparse.ArgumentParser(description="kart-arena 一条命令参赛")
    ap.add_argument("--server", default=os.environ.get("KART_ARENA", "http://127.0.0.1:8899"))
    ap.add_argument("--team", required=True, help="队伍名（也是房间里的显示名）")
    ap.add_argument("--driver", help="本地训练导出的司机 JSON")
    ap.add_argument("--kart", type=int, choices=[0, 1587], default=0)
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--create", action="store_true", help="新建房间当房主")
    group.add_argument("--join", metavar="房间号", help="加入指定房间")
    group.add_argument("--list", action="store_true", help="只列出当前房间")
    ap.add_argument("--capacity", type=int, choices=[2, 4, 6, 8], default=8)
    ap.add_argument("--start", action="store_true", help="凑够人后立刻开赛（房主用）")
    ap.add_argument("--wait", type=float, default=0, help="最多等多少秒，0=一直等")
    ap.add_argument("--no-watch", action="store_true", help="交完就退出，不守结果")
    args = ap.parse_args()

    health, status = api(args.server, "/api/health")
    if status != 200:
        die(health)
    say(f"✓ 连上赛事服 {args.server}  锁图 {health.get('track')}  现有 {health.get('rooms')} 个房间")

    if args.list:
        rooms, _ = api(args.server, "/api/rooms")
        for room in rooms.get("rooms", []):
            say(f"  {room['id']}  {room['name']:<18} {room['joined']}/{room['capacity']} "
                f"{STATUS_MARK.get(room['status'], room['status'])}  {room['kartName']}")
        return

    token = load_token(args.team) or ""
    team, status = api(args.server, "/api/teams", token or None, {"name": args.team})
    if status not in (200, 401):
        die(team)
    if status == 401 or not team.get("token"):
        team, status = api(args.server, "/api/teams", None, {"name": args.team})
        if status != 200:
            die(team)
    token = team["token"]
    save_token(args.team, token)
    say(f"✓ 队伍「{args.team}」已登记")

    driver = driver_payload(args.driver)
    if driver:
        size = len(base64.b64decode(driver)) / 1024
        say(f"✓ 司机文件 {size:.0f} KB 已备好")

    if args.create:
        room, status = api(args.server, "/api/rooms", token,
                           {"capacity": args.capacity, "kart": args.kart, "driver": driver})
        if status != 200:
            die(room)
        rid = room["id"]
        say(f"✓ 房间已建：{rid}  ({room['joined']}/{room['capacity']}，{room['kartName']})")
        say(f"  让别人用 --join {rid} 进来；观战页 {args.server.rstrip('/')}/?room={rid}")
    else:
        room, status = api(args.server, f"/api/rooms/{args.join}/join", token,
                           {"kart": args.kart, "driver": driver})
        if status != 200:
            die(room)
        rid = args.join
        say(f"✓ 已进房 {rid}（{room['joined']}/{room['capacity']}）")

    if args.start:
        started, status = api(args.server, f"/api/rooms/{rid}/start", token, {})
        if status != 200:
            die(started)
        say("✓ 已下令开赛")

    if args.no_watch:
        return
    watch(args.server, rid, args.wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        say("\n已退出观察，你还在房里。")
