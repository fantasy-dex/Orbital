"""End-to-end smoke test for Orbital against a mock Discord API.

Covers: model parsing, /quests/@me 404 fallback, the local interactive flow
(dummy-exe client mode for game quests, real process launch), the CI flow
(REST heartbeats, headless, webhook notifications), Android-identity
enrollment for mobile-only video quests, console-task skipping, the daily
quest cooldown and the per-run completion cap.
"""

import base64
import contextlib
import io
import json
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
TMP = Path(tempfile.mkdtemp(prefix="aq_smoke_"))
GAMES_DIR = TMP / "games"

from orbital import models, stub, video as video_mod, game as game_mod, runner as runner_mod  # noqa: E402
from orbital.api import DiscordAPI  # noqa: E402
from orbital.identity import Identity  # noqa: E402
from orbital.runner import CLAIM_AUTO, CLAIM_NEVER  # noqa: E402

STATE = {
    "video_progress": 0.0,
    "video_progress_q5": 0.0,
    "video_posts": [],
    "enrolls": [],
    "claims": [],
    "beats": {},
    "heartbeats": [],
    "game_polls": 0,
    "app_calls": [],
    "webhook_posts": [],
    "fallback_mode": False,
    "block_until": None,
    "block_requests": 0,
    "block_max_requests": 0,
    "enroll_error": False,
    "enrolled_ids": [],
}

VIDEO_KEYS = {"q1": ("WATCH_VIDEO", 15.0), "q5": ("WATCH_VIDEO_ON_MOBILE", 12.0)}


def quests_payload():
    future = time.time() + 2 * 24 * 3600
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(future))
    q2_value = min(900, STATE["game_polls"] * 60)
    return [
        {
            "id": "q1",
            "traffic_metadata_raw": "rawblob-q1",
            "traffic_metadata_sealed": "sealedblob-q1",
            "config": {
                "expires_at": iso,
                "messages": {"quest_name": "Watch a Trailer"},
                "rewards_config": {"rewards": [{"type": "ORBS", "messages": {"name": "15 Orbs"}}]},
                "task_config_v2": {"tasks": {"WATCH_VIDEO": {"target": 15, "applications": [{"id": "123"}]}}},
            },
            "user_status": {"progress": {"WATCH_VIDEO": {"value": STATE["video_progress"]}}},
        },
        {
            "id": "q2",
            "traffic_metadata_raw": "rawblob-q2",
            "config": {
                "messages": {"quest_name": "Play Fake Game"},
                "rewards_config": {"rewards": [{"messages": {"name": "Avatar Hat"}}]},
                "task_config_v2": {
                    "tasks": {
                        "PLAY_ON_DESKTOP": {"target": 10, "applications": [{"id": "999"}]},
                        "STREAM_ON_DESKTOP": {"target": 900, "applications": [{"id": "999"}]},
                    }
                },
            },
            "user_status": {
                "enrolled_at": "2026-12-24T00:00:00Z" if "q2" in STATE["enrolled_ids"] else None,
                "progress": {"PLAY_ON_DESKTOP": {"value": q2_value}},
            },
        },
        {
            "id": "q3",
            "config": {
                "messages": {"quest_name": "Stream Something"},
                "rewards_config": {"rewards": [{"messages": {"name": "Decoration"}}]},
                "task_config_v2": {"tasks": {"STREAM_ON_DESKTOP": {"target": 900, "applications": [{"id": "999"}]}}},
            },
            "user_status": {},
        },
        {
            "id": "q4",
            "config": {
                "messages": {"quest_name": "Get an Achievement"},
                "rewards_config": {"rewards": [{"messages": {"name": "Badge"}}]},
                "task_config_v2": {"tasks": {"ACHIEVEMENT_IN_ACTIVITY": {"target": 1, "applications": [{"id": "555"}]}}},
            },
            "user_status": {},
        },
        {
            "id": "q5",
            "traffic_metadata_raw": "rawblob-q5",
            "config": {
                "messages": {"quest_name": "Mobile Orbs Intro"},
                "rewards_config": {"rewards": [{"messages": {"name": "5 Orbs"}}]},
                "task_config_v2": {"tasks": {"WATCH_VIDEO_ON_MOBILE": {"target": 12, "applications": [{"id": "321"}]}}},
            },
            "user_status": {
                "enrolled_at": "2026-12-24T00:00:00Z" if "q5" in STATE["enrolled_ids"] else None,
                "progress": {"WATCH_VIDEO_ON_MOBILE": {"value": STATE["video_progress_q5"]}},
            },
        },
        {
            "id": "q6",
            "config": {
                "messages": {"quest_name": "Play On Xbox"},
                "rewards_config": {"rewards": [{"messages": {"name": "Xbox Reward"}}]},
                "task_config_v2": {"tasks": {"PLAY_ON_XBOX": {"target": 20, "applications": [{"id": "777"}]}}},
            },
            "user_status": {
                "enrolled_at": "2026-12-24T00:00:00Z" if "q6" in STATE["enrolled_ids"] else None,
            },
        },
    ]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _quests_reply(self):
        payload = quests_payload()
        if STATE["block_until"]:
            STATE["block_requests"] += 1
            # block_max_requests lets a test say "the cooldown ends after N reads".
            if STATE["block_max_requests"] and STATE["block_requests"] >= STATE["block_max_requests"]:
                STATE["block_until"] = None
            else:
                return {"quests": payload, "quest_enrollment_blocked_until": STATE["block_until"]}
        return payload

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/v10/users/@me":
            if self.headers.get("Authorization") == "dead-token":
                return self._send({"message": "401: Unauthorized", "code": 0}, status=401)
            return self._send({"id": "1", "username": "tester"})
        if parsed.path == "/api/v10/quests/@me" and not STATE["fallback_mode"]:
            STATE["game_polls"] += 1
            return self._send(self._quests_reply())
        if parsed.path == "/api/v10/users/@me/quests":
            STATE["game_polls"] += 1
            return self._send(quests_payload())
        if parsed.path == "/api/v10/applications/public":
            query = urllib.parse.parse_qs(parsed.query)
            STATE["app_calls"].extend(query.get("application_ids", []))
            return self._send([{"id": "999", "name": "Fake Game", "executables": [{"os": "win32", "name": "FakeGame.exe"}]}])
        return self._send({"message": "Not Found", "code": 0}, status=404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        parts = parsed.path.split("/")
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        ua = self.headers.get("User-Agent") or ""
        if parsed.path.startswith("/api/webhooks/"):
            STATE["webhook_posts"].append(body.get("content", ""))
            self.send_response(204)
            self.end_headers()
            return
        if parsed.path.endswith("/enroll"):
            STATE["enrolls"].append((parts[4], body, ua))
            if STATE["enroll_error"]:
                if not STATE["block_until"]:
                    STATE["block_until"] = time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 23 * 3600)
                    )
                return self._send({"message": "Unknown quest", "code": 260008}, status=404)
            return self._send({})
        if parsed.path.endswith("/video-progress"):
            quest_id = parts[4]
            key, target = VIDEO_KEYS[quest_id]
            ts = float(body["timestamp"])
            STATE["video_posts"].append((quest_id, ts))
            state_key = "video_progress_q5" if quest_id == "q5" else "video_progress"
            STATE[state_key] = max(STATE[state_key], ts)
            payload = {"progress": {key: {"value": STATE[state_key]}}}
            if STATE[state_key] >= target:
                payload["completed_at"] = "now"
            return self._send(payload)
        if parsed.path.endswith("/heartbeat"):
            quest_id = parts[4]
            STATE["beats"][quest_id] = STATE["beats"].get(quest_id, 0) + 1
            STATE["heartbeats"].append((quest_id, body))
            value = STATE["beats"][quest_id] * 60
            task_key = "PLAY_ON_XBOX" if quest_id == "q6" else "PLAY_ON_DESKTOP"
            payload = {"progress": {task_key: {"value": value}}}
            if value >= 10:
                payload["completed_at"] = "now"
            return self._send(payload)
        if parsed.path.endswith("/claim-reward"):
            STATE["claims"].append(parts[4])
            return self._send({"claimed_at": 12345})
        return self._send({"message": "Not Found", "code": 0}, status=404)


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()

failures = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {label}" + (f" ({detail})" if detail and not condition else ""))
    if not condition:
        failures.append(label)


# ---- unit: identity ---------------------------------------------------------
print("== identity")
identity = Identity()
web_headers = identity.headers_for()
check("web UA looks like the browser the token came from", web_headers["User-Agent"].startswith("Mozilla/5.0 (Windows NT 10.0; Win64; x64)") and "Chrome/" in web_headers["User-Agent"])
check("web identity sends client hints", "Sec-CH-UA" in web_headers and "Sec-CH-UA-Platform" in web_headers)
props = json.loads(base64.b64decode(web_headers["X-Super-Properties"]))
check("x-super-properties decodes to web properties", props["browser"] == "Chrome" and props["os"] == "Windows")
check("web super-properties carry launch fields", bool(props["launch_signature"]) and bool(props["client_heartbeat_session_id"]))
firefox = Identity(browser="firefox", browser_major=148)
ff_headers = firefox.headers_for()
check("firefox identity has no client hints", "Sec-CH-UA" not in ff_headers and "Firefox/148.0" in ff_headers["User-Agent"])
check("same identity for every request kind", identity.headers_for("android")["User-Agent"] == web_headers["User-Agent"])

# ---- unit: models -----------------------------------------------------------
print("== models")
check("classify PLAY_ON_DESKTOP -> GAME", models.classify_task("PLAY_ON_DESKTOP") == "GAME")
check("classify PLAY_ON_DESKTOP_V2 -> GAME", models.classify_task("PLAY_ON_DESKTOP_V2") == "GAME")
check("classify WATCH_VIDEO_ON_MOBILE -> VIDEO", models.classify_task("WATCH_VIDEO_ON_MOBILE") == "VIDEO")
check("classify STREAM_ON_DESKTOP -> STREAM", models.classify_task("STREAM_ON_DESKTOP") == "STREAM")
check("classify PLAY_ACTIVITY -> ACTIVITY", models.classify_task("PLAY_ACTIVITY") == "ACTIVITY")

mixed = {
    "id": "m1",
    "config": {
        "messages": {"quest_name": "Mixed"},
        "rewards_config": {"rewards": [{"messages": {"name": "R"}}]},
        "task_config_v2": {
            "tasks": {
                "STREAM_ON_DESKTOP": {"target": 900, "applications": [{"id": "9"}]},
                "PLAY_ON_DESKTOP": {"target": 900, "applications": [{"id": "9"}]},
                "WATCH_VIDEO": {"target": 60, "applications": [{"id": "9"}]},
            }
        },
    },
    "user_status": {},
}
q = models.parse_quest(mixed)
check("mixed quest prefers VIDEO", q.best_task().group == "VIDEO")

legacy = {
    "id": "m2",
    "config": {
        "messages": {"questName": "LegacyCamel"},
        "rewards_config": {"rewards": [{"messages": {"name": "RR"}}]},
        "application": {"id": "42"},
        "task_config": {"tasks": {"PLAY_ON_DESKTOP": {"target": 600}}},
    },
    "userStatus": {"enrolledAt": 1, "completedAt": None, "progress": {"PLAY_ON_DESKTOP": {"value": 120}}},
}
q = models.parse_quest(legacy)
check("camelCase payload parses", q.name == "LegacyCamel" and q.enrolled and not q.completed)
check("legacy app id + progress read", q.best_task().app_id == "42" and q.progress_for("PLAY_ON_DESKTOP") == 120)

console = models.parse_quest({
    "id": "m3",
    "config": {"messages": {"quest_name": "X"}, "task_config_v2": {"tasks": {"PLAY_ON_XBOX": {"target": 60}}}},
    "user_status": {},
})
check("console task is unsupported (never heartbeated)",
      console.best_task().supported is False and "console quest" in console.best_task().reason,
      f"task={console.best_task()}")

blocked, suspended = models.find_account_blocks({"quests": [], "quest_enrollment_blocked_until": "2026-10-01"})
check("enrollment block detected", blocked == "2026-10-01" and suspended is None)

snake = {
    "id": "m4",
    "config": {
        "expires_at": "2026-09-15T00:00:00Z",
        "messages": {"quest_name": "Real Shape"},
        "rewards_config": {"rewards": [{"messages": {"name": "700 Orbs"}}]},
        "task_config_v2": {
            "tasks": {
                "PLAY_ON_DESKTOP": {"target": 900, "applications": [{"id": "999"}]},
            }
        },
    },
    "user_status": {"enrolled_at": None, "progress": {}},
}
q = models.parse_quest(snake)
check("snake_case task_config_v2 parses (real REST shape)",
      q.best_task() is not None and q.best_task().group == "GAME" and q.best_task().app_id == "999",
      f"tasks={q.tasks}")

# ---- unit: stub survives non-Windows platforms (CI runs Ubuntu) ---------------
print("== stub platform guards")
if sys.platform == "win32":
    check("discord_running() callable on Windows", isinstance(stub.discord_running(), bool))
    check("running_process_names() callable on Windows", isinstance(stub.running_process_names(), set))
else:
    check("discord_running() is False off-Windows (no ValueError)", stub.discord_running() is False)
    check("running_process_names() empty off-Windows", stub.running_process_names() == set())

# ---- api: 404 fallback --------------------------------------------------------
print("== api fallback")
api = DiscordAPI("fake-token", base_url=f"http://127.0.0.1:{port}/api/v10", identity=identity)
data = api.get_quests()
check("list payload accepted", isinstance(data, list) and len(data) == 6)
STATE["fallback_mode"] = True
data = api.get_quests()
check("404 falls back to /users/@me/quests", isinstance(data, list) and len(data) == 6)
STATE["fallback_mode"] = False

# ---- dead token: preflight aborts and tells the webhook ------------------------
print("== dead token preflight")
STATE["webhook_posts"] = []
dead_api = DiscordAPI("dead-token", base_url=f"http://127.0.0.1:{port}/api/v10", identity=identity)
dead_out = io.StringIO()
dead_exit = False
try:
    with contextlib.redirect_stdout(dead_out):
        runner_mod.run(
            dead_api,
            list_only=True,
            run_all=False,
            claim_mode=CLAIM_NEVER,
            games_dir=GAMES_DIR,
            dump_path=None,
            ci=True,
            notify_url=f"http://127.0.0.1:{port}/api/webhooks/WHID/WHTOKEN",
        )
except SystemExit:
    dead_exit = True
check("dead token aborts the run", dead_exit)
check("dead token message names the credential", "rejected the token" in dead_out.getvalue(),
      f"out={dead_out.getvalue()!r}")
check("dead token failure posted to the webhook",
      any("rejected the token" in c for c in STATE["webhook_posts"]),
      f"posts={STATE['webhook_posts']}")


class FakeTime:
    """Replaces a module's `time` reference: sleep is instant, clocks real.

    Assigning mod.time = FakeTime() only affects that module, never the
    global stdlib time module (which api.py's pacing must keep).
    """

    sleep = staticmethod(lambda s: None)
    monotonic = staticmethod(time.monotonic)
    time = staticmethod(time.time)


video_mod.time = FakeTime()
game_mod.time = FakeTime()
runner_mod.time = FakeTime()

# ---- local flow: client-mode game + android enroll + console skip -----------
print("== local flow (client-mode game, android enroll, console skip)")
game_mod.stub.discord_running = lambda: True
STATE["webhook_posts"] = []

stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    runner_mod.run(
        api,
        list_only=False,
        run_all=True,
        claim_mode=CLAIM_AUTO,
        games_dir=GAMES_DIR,
        dump_path=None,
        game_mode="client",
    )
out = stdout.getvalue()

check("video quest enrolled from the web identity",
      any(qid == "q1" and b["location"] == 11 and "Discord-Android" not in ua for qid, b, ua in STATE["enrolls"]),
      f"enrolls={STATE['enrolls']}")
check("mobile video quest enrolled with location 12, same web identity",
      any(qid == "q5" and b["location"] == 12 and ua == identity.headers_for()["User-Agent"] for qid, b, ua in STATE["enrolls"]),
      f"enrolls={[(q, b.get('location'), ua[:20]) for q, b, ua in STATE['enrolls']]}")
check("sealed/raw blobs passed through on enroll",
      any(qid == "q1" and b["traffic_metadata_raw"] == "rawblob-q1" and b["traffic_metadata_sealed"] == "sealedblob-q1"
          for qid, b, _ in STATE["enrolls"]))
check("desktop video posted to target", any(qid == "q1" and ts >= 15 for qid, ts in STATE["video_posts"]))
check("mobile video posted to target", any(qid == "q5" and ts >= 12 for qid, ts in STATE["video_posts"]))
def _per_quest_monotonic(posts):
    by_quest: dict[str, list[float]] = {}
    for quest_id, ts in posts:
        by_quest.setdefault(quest_id, []).append(ts)
    return all(ts_list == sorted(ts_list) for ts_list in by_quest.values())


check("video timestamps monotonic per quest", _per_quest_monotonic(STATE["video_posts"]),
      f"posts={STATE['video_posts']}")
check("client-mode game fetched app metadata", "999" in STATE["app_calls"], f"app_calls={STATE['app_calls']}")
check("console quest skipped with no heartbeat", STATE["beats"].get("q6", 0) == 0 and "console quest" in out,
      f"beats={STATE['beats']}")
check("client-mode game used no heartbeats", STATE["beats"].get("q2", 0) == 0, f"beats={STATE['beats']}")
check("claim endpoint is never called", STATE["claims"] == [], f"claims={STATE['claims']}")
check("unclaimed reward reminder shown", "claim it from the Quests page" in out)
check("summary says 3/6 completed", "3/6 completed" in out)
check("stream skip explained", "Go Live" in out)
check("achievement skip explained", "achievement quest" in out)
check("no leftovers in games dir", not any(GAMES_DIR.glob("*/FakeGame.exe")))
check("no webhook posts locally", STATE["webhook_posts"] == [])

# ---- auto game mode without Discord: skip, never silently fake heartbeats ----
print("== auto game mode without Discord open")
STATE["beats"] = {}
STATE["heartbeats"] = []
game_mod.stub.discord_running = lambda: False
desktop_quest = models.parse_quest(snake)
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    auto_ok = game_mod.run_game(api, desktop_quest, desktop_quest.best_task(), GAMES_DIR, mode="auto")
auto_out = stdout.getvalue()
check("auto mode skips game quest when Discord is closed", auto_ok is False)
check("auto mode sent no forged heartbeat", STATE["beats"] == {}, f"beats={STATE['beats']}")
check("auto mode explains Discord must be open", "Discord desktop is not open" in auto_out, auto_out)

# ---- CI flow: rest-mode heartbeats, headless, webhook -------------------------
print("== CI flow (rest-mode heartbeats, headless, webhook)")
STATE["video_progress"] = 0.0
STATE["video_progress_q5"] = 0.0
STATE["video_posts"] = []
STATE["enrolls"] = []
STATE["claims"] = []
STATE["beats"] = {}
STATE["heartbeats"] = []
STATE["app_calls"] = []
game_mod.stub.discord_running = lambda: False

webhook_url = f"http://127.0.0.1:{port}/api/webhooks/WHID/WHTOKEN"
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    runner_mod.run(
        api,
        list_only=False,
        run_all=True,
        claim_mode=CLAIM_NEVER,
        games_dir=GAMES_DIR,
        dump_path=None,
        ci=True,
        game_mode="rest",
        notify_url=webhook_url,
    )
ci_out = stdout.getvalue()

check("CI game quest used heartbeats", STATE["beats"].get("q2", 0) >= 1, f"beats={STATE['beats']}")
check("CI never heartbeated the console quest", STATE["beats"].get("q6", 0) == 0, f"beats={STATE['beats']}")
check("CI heartbeat body shape (application_id + terminal)",
      any(qid == "q2" and b.get("application_id") == "999" and b.get("terminal") is False
          for qid, b in STATE["heartbeats"]),
      f"heartbeats={STATE['heartbeats']}")
check("terminal heartbeat sent on completion",
      any(qid == "q2" and b.get("terminal") is True for qid, b in STATE["heartbeats"]),
      f"heartbeats={STATE['heartbeats']}")
check("rest mode skipped app metadata", STATE["app_calls"] == [], f"app_calls={STATE['app_calls']}")
check("CI never claimed", STATE["claims"] == [], f"claims={STATE['claims']}")
check("CI unclaimed message shown", "reward left unclaimed" in ci_out)
check("webhook notified per completed quest", sum(1 for c in STATE["webhook_posts"] if "Quest completed" in c) >= 3,
      f"posts={STATE['webhook_posts']}")
summary_post = next((c for c in STATE["webhook_posts"] if "Orbital run finished: 3/6 completed" in c), "")
check("webhook summary sent", bool(summary_post), f"posts={STATE['webhook_posts']}")
check("webhook summary lists unclaimed rewards with a claim reminder",
      "Rewards waiting to be claimed" in summary_post
      and "Quests page in the Discord app" in summary_post
      and "Watch a Trailer -> 15 Orbs" in summary_post
      and "Play Fake Game -> Avatar Hat" in summary_post
      and "Mobile Orbs Intro -> 5 Orbs" in summary_post,
      f"summary={summary_post!r}")
reminder_part = summary_post.split("Rewards waiting to be claimed", 1)[-1]
check("claim reminder leaves console quest out", "Play On Xbox" not in reminder_part,
      f"reminder={reminder_part!r}")
check("claim reminder sent no claim API request", STATE["claims"] == [], f"claims={STATE['claims']}")
check("CI ran headless without prompts", "run which quests" not in ci_out)

# ---- human mode: day-off, quest subset, long gaps -----------------------------
print("== human mode (day-off, subset selection, long gaps)")


class FakeRandom:
    """Deterministic stand-in for runner's `random` module binding."""

    def __init__(self, rand_value, sample_k):
        self.rand_value = rand_value
        self.sample_k = sample_k

    def random(self):
        return self.rand_value

    def randint(self, a, b):
        return self.sample_k

    def sample(self, population, k):
        return list(population)[:k]

    def uniform(self, a, b):
        return float(a)

    def shuffle(self, seq):
        return None


class RecordingTime:
    """Records every sleep duration the runner asks for."""

    def __init__(self):
        self.sleeps = []
        self.monotonic = staticmethod(time.monotonic)
        self.time = staticmethod(time.time)

    def sleep(self, seconds):
        self.sleeps.append(seconds)


real_runner_random = runner_mod.random
real_runner_time = runner_mod.time


def reset_run_state():
    STATE["video_progress"] = 0.0
    STATE["video_progress_q5"] = 0.0
    STATE["video_posts"] = []
    STATE["enrolls"] = []
    STATE["claims"] = []
    STATE["beats"] = {}
    STATE["heartbeats"] = []
    STATE["app_calls"] = []
    STATE["webhook_posts"] = []
    STATE["block_until"] = None
    STATE["block_requests"] = 0
    STATE["block_max_requests"] = 0
    STATE["enroll_error"] = False
    STATE["enrolled_ids"] = []


# day-off: random() < skip_chance means do nothing
reset_run_state()
runner_mod.random = FakeRandom(rand_value=0.05, sample_k=2)
rec = RecordingTime()
runner_mod.time = rec
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    runner_mod.run(
        api,
        list_only=False,
        run_all=True,
        claim_mode=CLAIM_NEVER,
        games_dir=GAMES_DIR,
        dump_path=None,
        ci=True,
        game_mode="rest",
        notify_url=webhook_url,
        human=True,
        skip_chance=0.2,
        max_quests=3,
    )
day_off_out = stdout.getvalue()
check("human day-off: nothing enrolled", STATE["enrolls"] == [], f"enrolls={STATE['enrolls']}")
check("human day-off: message shown", "day off" in day_off_out)
check("human day-off: webhook notified", any("day off" in c for c in STATE["webhook_posts"]),
      f"posts={STATE['webhook_posts']}")

# normal human day: no skip, pick 2 of the 3 runnable quests, 10-45 min gaps
reset_run_state()
runner_mod.random = FakeRandom(rand_value=0.9, sample_k=2)
rec = RecordingTime()
runner_mod.time = rec
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    runner_mod.run(
        api,
        list_only=False,
        run_all=True,
        claim_mode=CLAIM_NEVER,
        games_dir=GAMES_DIR,
        dump_path=None,
        ci=True,
        game_mode="rest",
        notify_url=webhook_url,
        human=True,
        skip_chance=0.2,
        max_quests=3,
    )
human_out = stdout.getvalue()
enrolled_ids = sorted(qid for qid, _, _ in STATE["enrolls"])
check("human mode enrolled only the sampled subset", len(STATE["enrolls"]) == 2,
      f"enrolls={enrolled_ids}")
check("human mode only picked runnable quests",
      all(qid in ("q1", "q2", "q5") for qid in enrolled_ids),
      f"enrolls={enrolled_ids}")
check("human mode subset announced", "doing 2 of 3 runnable quest(s)" in human_out)
check("human mode long gap between quests", max(rec.sleeps) >= 600.0,
      f"sleeps={rec.sleeps}")
check("human mode summary counts subset", "2/2 completed" in human_out)

runner_mod.random = real_runner_random
runner_mod.time = real_runner_time

# ---- video-only mode (the MODE=1 secret) --------------------------------------
print("== video-only mode (MODE=1)")
reset_run_state()
runner_mod.time = FakeTime()
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    runner_mod.run(
        api,
        list_only=False,
        run_all=True,
        claim_mode=CLAIM_NEVER,
        games_dir=GAMES_DIR,
        dump_path=None,
        ci=True,
        only_video=True,
    )
video_only_out = stdout.getvalue()
enrolled_ids = sorted(qid for qid, _, _ in STATE["enrolls"])
check("video-only enrolled exactly the video quests", enrolled_ids == ["q1", "q5"],
      f"enrolls={enrolled_ids}")
check("video-only sent no heartbeats", STATE["heartbeats"] == [], f"heartbeats={STATE['heartbeats']}")
check("video-only mode announced", "video-only mode: keeping 2 of 6 quest(s)" in video_only_out,
      "message missing")
check("video-only summary 2/2", "2/2 completed" in video_only_out)

# ---- daily cooldown: Discord's enrollment block stops the run cleanly -------
print("== daily quest cooldown")
runner_mod.time = FakeTime()
reset_run_state()
runner_mod.time = FakeTime()
STATE["block_until"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 23 * 3600))
stopped = False
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    try:
        runner_mod.run(
            api,
            list_only=False,
            run_all=True,
            claim_mode=CLAIM_NEVER,
            games_dir=GAMES_DIR,
            dump_path=None,
            ci=True,
            notify_url=webhook_url,
            only_video=True,
        )
    except SystemExit:
        stopped = True
cooldown_out = stdout.getvalue()
check("cooldown is not treated as an error", not stopped)
check("cooldown: no enrollments attempted", STATE["enrolls"] == [], f"enrolls={STATE['enrolls']}")
check("cooldown: reason printed", "cooldown is on" in cooldown_out, cooldown_out)
check("cooldown: webhook told", any("cooldown is on" in c for c in STATE["webhook_posts"]),
      f"posts={STATE['webhook_posts']}")

# ---- local run during cooldown: already-enrolled quests still run ------------
print("== local run during cooldown (already-enrolled quests only)")
reset_run_state()
runner_mod.time = FakeTime()
game_mod.time = FakeTime()
STATE["enrolled_ids"] = ["q2", "q5"]
STATE["block_until"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 23 * 3600))
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    runner_mod.run(
        api,
        list_only=False,
        run_all=True,
        claim_mode=CLAIM_AUTO,
        games_dir=GAMES_DIR,
        dump_path=None,
        ci=False,
        game_mode="rest",
    )
local_cd_out = stdout.getvalue()
check("local cooldown: no enrollments attempted", STATE["enrolls"] == [], f"enrolls={STATE['enrolls']}")
check("local cooldown: enrolled quests completed without claim calls",
      STATE["claims"] == [] and "2/2 completed" in local_cd_out,
      f"claims={STATE['claims']} out={local_cd_out}")
check("local cooldown: non-enrolled quests skipped with a reason",
      "is not enrolled yet, skipping it" in local_cd_out, local_cd_out)
check("local cooldown: unclaimed reminder shown",
      "claim it from the Quests page" in local_cd_out, local_cd_out)

# ---- cooldown hit mid-run: stop after the first refused enrollment -----------
print("== cooldown hit mid-run (404 code 260008)")
reset_run_state()
runner_mod.time = FakeTime()
STATE["enroll_error"] = True
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    runner_mod.run(
        api,
        list_only=False,
        run_all=True,
        claim_mode=CLAIM_NEVER,
        games_dir=GAMES_DIR,
        dump_path=None,
        ci=True,
        notify_url=webhook_url,
        only_video=True,
    )
mid_out = stdout.getvalue()
STATE["enroll_error"] = False
STATE["block_until"] = None
check("mid-run cooldown: stopped after one refused enrollment", len(STATE["enrolls"]) == 1,
      f"enrolls={STATE['enrolls']}")
check("mid-run cooldown: message names the cooldown", "cooldown is on" in mid_out, mid_out)
check("mid-run cooldown: no progress was faked after it", STATE["video_posts"] == [],
      f"posts={STATE['video_posts']}")

# ---- per-run completion cap -------------------------------------------------
print("== completion cap")
reset_run_state()
runner_mod.time = FakeTime()
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    runner_mod.run(
        api,
        list_only=False,
        run_all=True,
        claim_mode=CLAIM_NEVER,
        games_dir=GAMES_DIR,
        dump_path=None,
        ci=True,
        notify_url=webhook_url,
        max_completions=2,
    )
cap_out = stdout.getvalue()
check("completion cap: stopped after 2 completions", "finished: 2/5 completed" in cap_out, cap_out)
check("completion cap: only 2 quests touched", len(STATE["enrolls"]) <= 2,
      f"enrolls={STATE['enrolls']}")
check("completion cap: reason printed", "completion cap reached" in cap_out, cap_out)
check("completion cap: webhook summary carries the reason",
      any("completion cap reached" in c for c in STATE["webhook_posts"]),
      f"posts={STATE['webhook_posts']}")

runner_mod.time = real_runner_time

# ---- cooldown that ends soon: CI waits it out instead of losing the day ------
print("== cooldown wait (short cooldown)")
reset_run_state()
STATE["block_until"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 300))
STATE["block_requests"] = 0
STATE["block_max_requests"] = 2  # the first read shows the block, the next one is clear
rec = RecordingTime()
runner_mod.time = rec
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    runner_mod.run(
        api,
        list_only=False,
        run_all=True,
        claim_mode=CLAIM_NEVER,
        games_dir=GAMES_DIR,
        dump_path=None,
        ci=True,
        notify_url=webhook_url,
        only_video=True,
        cooldown_wait=3600.0,
    )
wait_out = stdout.getvalue()
check("cooldown wait: slept the remaining time plus jitter",
      any(300.0 <= s <= 900.0 for s in rec.sleeps), f"sleeps={rec.sleeps}")
check("cooldown wait: ran quests after the wait",
      sorted(qid for qid, _, _ in STATE["enrolls"]) == ["q1", "q5"],
      f"enrolls={STATE['enrolls']}")
check("cooldown wait: said it would wait", "waits" in wait_out, wait_out)
check("cooldown wait: webhook told it is waiting",
      any("Waiting it out" in c for c in STATE["webhook_posts"]),
      f"posts={STATE['webhook_posts']}")

# a cooldown longer than the wait limit is still a clean stop, no sleeping
reset_run_state()
STATE["block_until"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 20 * 3600))
rec = RecordingTime()
runner_mod.time = rec
stdout = io.StringIO()
with contextlib.redirect_stdout(stdout):
    runner_mod.run(
        api,
        list_only=False,
        run_all=True,
        claim_mode=CLAIM_NEVER,
        games_dir=GAMES_DIR,
        dump_path=None,
        ci=True,
        notify_url=webhook_url,
        only_video=True,
        cooldown_wait=3600.0,
    )
long_out = stdout.getvalue()
check("long cooldown: no pointless sleeping", rec.sleeps == [], f"sleeps={rec.sleeps}")
check("long cooldown: nothing enrolled", STATE["enrolls"] == [], f"enrolls={STATE['enrolls']}")
check("long cooldown: still reported", "cooldown is on" in long_out, long_out)

runner_mod.time = real_runner_time

print()
if failures:
    print(f"SMOKE TEST FAILED: {len(failures)} check(s): {failures}")
    print("\n----- captured local output -----")
    print(out)
    print("\n----- captured CI output -----")
    print(ci_out)
    sys.exit(1)
print("SMOKE TEST PASSED")

