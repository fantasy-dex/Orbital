"""Quest runner: list, select, enroll, complete, claim, notify.

Two faces:
- local (interactive): list quests, pick which to run, confirm claims
- CI (GitHub Actions, --ci or GITHUB_ACTIONS=true): headless, runs every
  eligible quest sequentially, notifies a webhook, never prompts

Discord caps how many quests an account may accept per day. When the cap is
hit the account enters a cooldown (usually 24 hours, counted from the
completion that reached the cap). During the cooldown every new enrollment is
refused with 404 code 260008 ("Unknown quest"), and GET /quests/@me carries
`quest_enrollment_blocked_until`. The runner reads that field before and
during a run, and stops quietly when the cooldown is on: a cooldown is normal
behaviour, not a failure.
"""

from __future__ import annotations

import json
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .api import ApiError, DiscordAPI
from .game import game_block_reason, run_activity, run_game
from .models import Quest, find_account_blocks, parse_quest
from .notify import quest_link, webhook_post
from .video import run_video

CLAIM_ASK = "ask"
CLAIM_AUTO = "auto"
CLAIM_NEVER = "never"

# Discord lets most accounts accept three quests per day before the cooldown.
DAILY_COMPLETION_CAP = 3
# Space completions out; the real client never finishes two quests back to back.
COMPLETION_SPACING = (240.0, 360.0)
# When the cooldown ends within this window, CI sleeps until it does instead of
# losing the day. Jitter keeps the restart off a round timestamp.
COOLDOWN_JITTER = (180.0, 600.0)
COOLDOWN_WAIT_MINUTES = 150
# Discord error codes that mean "this enrollment cannot work":
# 260008 unknown quest (also the answer while an enrollment cooldown is on),
# 260000 the user is not enrolled in the quest.
ENROLL_DEAD_CODES = {260000, 260008}


def _fmt_left(quest: Quest) -> str:
    if quest.expires_at is None:
        return "no expiry"
    delta = (quest.expires_at - time.time() * 1000) / 1000
    if delta <= 0:
        return "expired"
    hours = int(delta // 3600)
    minutes = int((delta % 3600) // 60)
    return f"{hours}h{minutes:02d}m left" if hours else f"{minutes}m left"


def _seconds_left(value: Any) -> float | None:
    """Seconds until an ISO timestamp from Discord, or None if unreadable."""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp() - time.time()


def cooldown_notice(until: Any) -> str:
    left = _seconds_left(until)
    if left is None:
        window = f"until {until}"
    elif left <= 0:
        window = "the window has just ended"
    else:
        window = f"about {left / 3600:.1f}h left, until {until}"
    return (
        f"[i] Discord's daily quest cooldown is on ({window}).\n"
        "    The account reached its quest limit for today, so new enrollments\n"
        "    answer 404 'Unknown quest'. Nothing to fix: wait for the cooldown,\n"
        "    then run again. Rewards for quests that are already complete can\n"
        "    still be claimed in the Discord app."
    )


def quests_from_payload(payload: Any) -> list[Quest]:
    if isinstance(payload, dict):
        items = payload.get("quests") or payload.get("items") or []
    elif isinstance(payload, list):
        items = payload
    else:
        items = []
    return [parse_quest(raw) for raw in items if isinstance(raw, dict)]


def fetch_quests(api: DiscordAPI) -> list[Quest]:
    return quests_from_payload(api.get_quests())


def guard_account_state(payload: Any = None, api: DiscordAPI | None = None) -> None:
    """Stop hard when Discord suspended quest access for the account.

    An enrollment cooldown is not an enforcement signal - it is the normal
    daily limit - so it is handled separately by `cooldown_until`.
    """
    if payload is None and api is not None:
        payload = api.get_quests()
    _, access_suspended = find_account_blocks(payload)
    if access_suspended:
        raise SystemExit(
            f"[!] Discord has suspended quest access on this account until {access_suspended}.\n"
            "    That is an enforcement signal - do not keep automating quests on it."
        )


def cooldown_until(api: DiscordAPI) -> str | None:
    """Re-read /quests/@me and return the enrollment cooldown end, if any."""
    try:
        payload = api.get_quests()
    except ApiError:
        return None
    blocked, _ = find_account_blocks(payload)
    return blocked


def check_token(api: DiscordAPI, notify_url: str | None = None) -> None:
    """Fail fast, and loudly, when Discord rejects the token itself.

    A 401 on /users/@me means the credential is dead (signed out elsewhere,
    rotated, or the account is disabled/flagged), not that quest automation
    broke. Without this check the run dies at the first quest request and CI
    goes red with a message that points at the quest code instead.
    """
    try:
        api.get("/users/@me")
    except ApiError as err:
        if err.status != 401:
            return
        print("[!] Discord rejected the token on /users/@me - the credential is dead,")
        print("    not the quest code. User tokens rotate when the account signs out")
        print("    elsewhere, and a disabled or flagged account answers 401 to everything.")
        print("    Set a fresh TOKEN secret from a logged-in discord.com session.")
        if notify_url:
            webhook_post(
                notify_url,
                "Orbital could not run: Discord rejected the token (401 on /users/@me).\n"
                "Set a fresh TOKEN secret - nothing was completed.",
            )
        raise SystemExit("[!] invalid Discord token")


def print_quests(quests: list[Quest]) -> None:
    if not quests:
        print("[i] no quests returned for this account")
        return
    for index, quest in enumerate(quests, start=1):
        print(f"  {index:>2}. {quest.summary_line()} ({_fmt_left(quest)})")


def ensure_enrolled(api: DiscordAPI, quest: Quest) -> bool:
    if quest.enrolled:
        return True
    mobile = quest.mobile_video_only
    print("    [i] enrolling (accepting the quest)" + (" from the Android identity" if mobile else "") + "...")
    try:
        api.enroll(quest.id, quest.sealed_blob, quest.raw_blob, mobile=mobile)
    except ApiError as err:
        if err.status == 401:
            raise
        code = err.body.get("code") if isinstance(err.body, dict) else None
        if code in ENROLL_DEAD_CODES:
            print(f"    [!] enrollment refused ({err.message}) - skipping quest")
            return False
        if err.skippable:
            print(f"    [!] enrollment rejected ({err.message}) - skipping quest")
            return False
        print(f"    [!] enrollment failed: {err.message}")
        return False
    time.sleep(random.uniform(0.8, 1.5))
    return True


def try_claim(api: DiscordAPI, quest: Quest, claim_mode: str) -> None:
    # Discord answers API claim requests with 403 code 10008 (anti-abuse
    # block) even on completed quests, and blocked claim attempts are an
    # abuse signal. Never call the claim endpoint; remind the user instead.
    print(f"    [i] reward left unclaimed ({quest.reward}) - claim it from the Quests page in Discord")
    print("        (Orbital does not call the claim endpoint: Discord refuses it and flags the account)")


def run_quest(
    api: DiscordAPI,
    quest: Quest,
    claim_mode: str,
    games_dir: Path,
    game_mode: str = "auto",
    experimental_activity: bool = False,
    notify_url: str | None = None,
) -> bool:
    print(f"\n== {quest.name} -> {quest.reward}")

    if quest.expired:
        print("    [!] expired, skipping")
        return False
    if quest.claimed:
        print("    [i] already claimed, nothing to do")
        return True
    if quest.completed:
        print("    [+] already complete - reward is waiting")
        try_claim(api, quest, claim_mode)
        return True

    task = quest.best_task()
    if task is None:
        print("    [!] no drivable task on this quest, skipping")
        return False
    if task.group == "ACTIVITY" and experimental_activity:
        pass
    elif not task.supported or not task.supported_group:
        print(f"    [!] cannot automate task {task.key}: {task.reason}")
        return False

    if task.group == "GAME":
        reason = game_block_reason(task, game_mode)
        if reason:
            print(f"    [!] {reason}")
            return False

    if not ensure_enrolled(api, quest):
        return False

    if task.group == "VIDEO":
        ok = run_video(api, quest, task)
    elif task.group == "GAME":
        ok = run_game(api, quest, task, games_dir, mode=game_mode)
    elif task.group == "ACTIVITY" and experimental_activity:
        ok = run_activity(api, quest, task)
    else:
        print(f"    [!] no strategy for task group {task.group}")
        return False

    if ok:
        print("    [+] quest complete")
        if notify_url:
            webhook_post(notify_url, f"Quest completed! {quest_link(quest.id, quest.name)}")
        try_claim(api, quest, claim_mode)
    return ok


def select_quests(quests: list[Quest]) -> list[Quest]:
    runnable = [
        (index, quest)
        for index, quest in enumerate(quests, start=1)
        if not quest.claimed and not quest.expired
    ]
    while True:
        answer = input("\nrun which quests? (numbers like '1 3', 'all', or Enter to quit): ").strip().lower()
        if not answer or answer in ("q", "quit", "exit"):
            return []
        if answer == "all":
            return [quest for _, quest in runnable]
        picks = []
        valid = True
        for token in answer.replace(",", " ").split():
            if not token.isdigit() or not (1 <= int(token) <= len(quests)):
                print(f"  [!] '{token}' is not a valid quest number")
                valid = False
                break
            picks.append(quests[int(token) - 1])
        if valid and picks:
            return picks


def run(
    api: DiscordAPI,
    *,
    list_only: bool,
    run_all: bool,
    claim_mode: str,
    games_dir: Path,
    dump_path: Path | None,
    ci: bool = False,
    game_mode: str = "auto",
    experimental_activity: bool = False,
    notify_url: str | None = None,
    human: bool = False,
    skip_chance: float = 0.2,
    max_quests: int = 3,
    only_video: bool = False,
    max_completions: int = 0,
    cooldown_wait: float = 0.0,
) -> None:
    check_token(api, notify_url)

    print("[*] fetching quests...")
    try:
        payload = api.get_quests()
    except ApiError as err:
        if err.status == 401:
            raise SystemExit("[!] 401 Unauthorized - the token is wrong or expired")
        raise SystemExit(f"[!] could not fetch quests: {err.message}")

    quests = quests_from_payload(payload)

    if dump_path:
        dump_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"[i] raw quest JSON saved to {dump_path}")

    try:
        guard_account_state(payload)
    except SystemExit:
        raise
    except ApiError:
        pass

    print(f"[i] {len(quests)} quest(s) on this account:\n")
    print_quests(quests)

    blocked, _ = find_account_blocks(payload)
    if blocked:
        print("\n" + cooldown_notice(blocked))
        left = _seconds_left(blocked)
        if ci and cooldown_wait and left is not None and 0 < left <= cooldown_wait:
            # The cooldown ends soon: sleep it out and run, instead of wasting
            # the whole day on one early attempt.
            pause = left + random.uniform(*COOLDOWN_JITTER)
            print(f"    [i] it ends in {left / 60:.0f} min, so this run waits {pause / 60:.0f} min and then runs")
            if notify_url:
                webhook_post(
                    notify_url,
                    f"Orbital: Discord still has a cooldown on this account for {left / 60:.0f} min."
                    " Waiting it out, then running.",
                )
            time.sleep(pause)
            payload = api.get_quests()
            quests = quests_from_payload(payload)
            guard_account_state(payload)
            print("\n[i] cooldown window passed - re-reading quests")
            print(f"[i] {len(quests)} quest(s) on this account:\n")
            print_quests(quests)
            blocked, _ = find_account_blocks(payload)
            if blocked:
                print("\n" + cooldown_notice(blocked))
    if blocked:
        if notify_url:
            webhook_post(notify_url, cooldown_notice(blocked).replace("[i] ", ""))
        if ci or list_only:
            return
        # Cooldown only refuses new enrollments. A local run can still finish
        # and claim quests the account already accepted.
        print("    [i] local run: only quests that are already enrolled can be done during the cooldown")

    if list_only:
        return
    if not quests:
        if ci and notify_url:
            webhook_post(notify_url, "Orbital run: no quests on this account.")
        return

    if human and ci and skip_chance > 0 and random.random() < skip_chance:
        print("[i] human mode: taking a day off - nothing will be done today")
        if notify_url:
            webhook_post(notify_url, "Orbital: taking a day off today.")
        return

    if ci or run_all:
        selected = [q for q in quests if not q.claimed and not q.expired]
    else:
        selected = select_quests(quests)

    if blocked:
        enrolled = [q for q in selected if q.enrolled]
        for quest in selected:
            if not quest.enrolled:
                print(f"    [i] cooldown is on: '{quest.name}' is not enrolled yet, skipping it")
        if not enrolled:
            print("[i] nothing already enrolled to do during the cooldown, bye")
            return
        selected = enrolled

    if only_video:
        before = len(selected)
        selected = [q for q in selected if (t := q.best_task()) and t.group == "VIDEO" and t.supported]
        print(f"[i] video-only mode: keeping {len(selected)} of {before} quest(s)")

    if human and max_quests and len(selected) > 1:
        runnable = [q for q in selected if (t := q.best_task()) and t.supported_group]
        if runnable:
            count = min(len(runnable), random.randint(1, max_quests))
            selected = random.sample(runnable, count)
            print(f"[i] human mode: doing {count} of {len(runnable)} runnable quest(s) today")

    if not selected:
        print("[i] nothing selected, bye")
        return

    results: dict[str, bool] = {}
    completed = 0
    stopped: str | None = None
    # Completed quests whose reward still waits for a manual claim in Discord.
    unclaimed: dict[str, Quest] = {
        quest.id: quest for quest in quests if quest.completed and not quest.claimed
    }
    for quest in selected:
        try:
            ok = run_quest(
                api,
                quest,
                claim_mode,
                games_dir,
                game_mode=game_mode,
                experimental_activity=experimental_activity,
                notify_url=notify_url,
            )
        except ApiError as err:
            if err.status != 401:
                raise
            print("\n[!] Discord rejected the token in the middle of the run (401).")
            print("    It was valid at the start, so it was revoked or the account was")
            print("    acted on while Orbital was running. Stopping.")
            if notify_url:
                webhook_post(
                    notify_url,
                    "Orbital stopped: Discord started rejecting the token (401) mid-run.",
                )
            raise SystemExit("[!] token revoked during the run")
        results[quest.name] = ok
        if ok:
            completed += 1
            if not quest.claimed:
                unclaimed[quest.id] = quest

        if max_completions and completed >= max_completions:
            stopped = (
                f"[i] completion cap reached ({completed} quest(s) today). Stopping here on\n"
                "    purpose: Discord starts its quest cooldown once the daily limit is hit,\n"
                "    and further enrollments would only answer 404 'Unknown quest'."
            )
            print("\n" + stopped)
            break

        if not ok:
            blocked = cooldown_until(api)
            if blocked:
                stopped = cooldown_notice(blocked)
                print("\n" + stopped)
                break

        if ci and quest is not selected[-1]:
            gap = random.uniform(600.0, 2700.0) if human else random.uniform(*COMPLETION_SPACING)
            print(f"    [i] waiting {gap / 60:.0f} min before the next quest")
            time.sleep(gap)

    done = sum(1 for ok in results.values() if ok)
    print(f"\n[*] finished: {done}/{len(results)} completed")
    for name, ok in results.items():
        print(f"    {'[+]' if ok else '[-]'} {name}")
    if ci and notify_url:
        lines = [f"Orbital run finished: {done}/{len(results)} completed."]
        lines += [f"{'+ ' if ok else '- '}{name}" for name, ok in results.items()]
        if stopped:
            lines.append(stopped.replace("[i] ", "").replace("\n    ", " ").replace("\n", " "))
        if unclaimed:
            lines.append("")
            lines.append(
                "Rewards waiting to be claimed - open the Quests page in the Discord app and claim them:"
            )
            lines += [f"- {q.name} -> {q.reward}" for q in unclaimed.values()]
        webhook_post(notify_url, "\n".join(lines))
