"""Orbital - complete Discord quests on your own account.

Local:
    python main.py                 interactive: list quests, pick, complete, claim
    python main.py --list          just list quests and exit
    python main.py --all           run every eligible quest without prompting
    python main.py --game-mode rest   force REST heartbeats for game quests

CI (GitHub Actions):
    python main.py --ci            headless: run all eligible quests, notify
                                    WEBHOOK_URL, never prompt, never claim
                                    (rewards are claimed in the Discord app),
                                    stop after DAILY_CAP completions (default 3)

Token lookup order: --token argument, DISCORD_TOKEN env, TOKEN env (the
name GitHub Actions secrets use), then an interactive prompt (hidden).
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from orbital import __version__
from orbital.api import ApiError, DiscordAPI
from orbital.identity import Identity
from orbital.runner import (
    CLAIM_ASK,
    CLAIM_AUTO,
    CLAIM_NEVER,
    COOLDOWN_WAIT_MINUTES,
    DAILY_COMPLETION_CAP,
    run,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orbital",
        description="Complete Discord quests on your own account (ToS-violating selfbot; use at your own risk).",
    )
    parser.add_argument("--version", action="version", version=f"orbital {__version__}")
    parser.add_argument("--token", help="Discord account token (prefer DISCORD_TOKEN / TOKEN env vars)")
    parser.add_argument("--list", action="store_true", help="list quests and exit")
    parser.add_argument("--all", action="store_true", help="run every eligible quest without prompting")
    parser.add_argument("--ci", action="store_true", help="headless mode for GitHub Actions (auto-detected)")
    parser.add_argument("--game-mode", choices=("auto", "client", "rest"), default="auto",
                        help="how PLAY_ON_DESKTOP quests are driven: dummy exe via the running "
                             "Discord desktop client, forged REST heartbeats, or auto-pick (default)")
    parser.add_argument("--experimental-activity", action="store_true",
                        help="try PLAY_ACTIVITY quests via a stream-key heartbeat (often rejected)")
    parser.add_argument("--only-video", action="store_true",
                        help="only complete video quests (WATCH_VIDEO / mobile) - the safest type")
    parser.add_argument("--human", action="store_true",
                        help="pace like a human: a random 1-3 quest subset, 10-45 min gaps between "
                             "quests, and in CI a chance to skip the day entirely")
    parser.add_argument("--skip-chance", type=float, default=0.2, metavar="P",
                        help="day-skip probability in human mode, CI only (default 0.2)")
    parser.add_argument("--max-quests", type=int, default=3, metavar="N",
                        help="max quests per run in human mode (default 3)")
    parser.add_argument("--max-completions", type=int, default=None, metavar="N",
                        help=f"stop the run after N completed quests (CI default: {DAILY_COMPLETION_CAP}, "
                             "0 disables the cap). Discord starts its daily quest cooldown once the "
                             "account hits its limit.")
    parser.add_argument("--cooldown-wait", type=int, default=None, metavar="MIN",
                        help="if Discord's daily quest cooldown ends within MIN minutes, sleep until then "
                             f"and run instead of skipping the day (CI default: {COOLDOWN_WAIT_MINUTES}, "
                             "0 disables the wait)")
    parser.add_argument("--auto-claim", action="store_true",
                        help="deprecated: Discord refuses API reward claims; rewards are claimed "
                             "manually in the Discord app")
    parser.add_argument("--no-claim", action="store_true", help="never claim rewards (always the case now)")
    parser.add_argument("--dump", metavar="PATH", help="save the raw quest JSON to PATH")
    parser.add_argument("--games-dir", default="games", help="folder for dummy game executables (default: ./games)")
    return parser


def resolve_token(cli_token: str | None) -> str:
    token = cli_token or os.environ.get("DISCORD_TOKEN") or os.environ.get("TOKEN") or ""
    token = token.strip().strip('"')
    if token:
        return token
    print("Orbital needs your Discord account token.")
    print("How to get it: open discord.com in your browser, F12 > Network, reload,")
    print("click any request to discord.com/api and copy the 'authorization' header.")
    print("The token stays in memory only - Orbital never writes it to disk.")
    token = getpass.getpass("token: ").strip().strip('"')
    if not token:
        raise SystemExit("[!] no token given")
    return token


def resolve_completion_cap(args, ci: bool) -> int:
    """Completion cap: --max-completions, then DAILY_CAP, then the CI default."""
    if args.max_completions is not None:
        return max(0, args.max_completions)
    raw = (os.environ.get("DAILY_CAP") or "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            print(f"[!] DAILY_CAP={raw!r} is not a number, using the default")
    return DAILY_COMPLETION_CAP if ci else 0


def resolve_cooldown_wait(args, ci: bool) -> float:
    """Cooldown wait in seconds: --cooldown-wait, then COOLDOWN_WAIT, then the CI default."""
    if args.cooldown_wait is not None:
        return max(0, args.cooldown_wait) * 60.0
    raw = (os.environ.get("COOLDOWN_WAIT") or "").strip()
    if raw:
        try:
            return max(0, int(raw)) * 60.0
        except ValueError:
            print(f"[!] COOLDOWN_WAIT={raw!r} is not a number, using the default")
    return COOLDOWN_WAIT_MINUTES * 60.0 if ci else 0.0


def main() -> int:
    args = build_parser().parse_args()
    if args.no_claim and args.auto_claim:
        print("[!] --no-claim and --auto-claim contradict each other")
        return 2
    if not 0.0 <= args.skip_chance <= 1.0:
        print("[!] --skip-chance must be between 0 and 1")
        return 2
    if args.max_quests < 1:
        print("[!] --max-quests must be at least 1")
        return 2
    if args.max_completions is not None and args.max_completions < 0:
        print("[!] --max-completions cannot be negative")
        return 2
    if args.cooldown_wait is not None and args.cooldown_wait < 0:
        print("[!] --cooldown-wait cannot be negative")
        return 2

    ci = args.ci or os.environ.get("GITHUB_ACTIONS") == "true"
    notify_url = os.environ.get("WEBHOOK_URL") or None

    if args.auto_claim:
        claim_mode = CLAIM_AUTO
    elif args.no_claim or ci:
        claim_mode = CLAIM_AUTO if (ci and os.environ.get("AUTO_CLAIM") == "1") else CLAIM_NEVER
    else:
        claim_mode = CLAIM_ASK

    print("Orbital - Discord quest selfbot")
    print("[!] This automates your account, which violates Discord's Terms of")
    print("    Service. Discord has enforced against quest automation since")
    print("    April 2026 and can act on the whole account. You run this anyway.\n")

    token = resolve_token(args.token)
    identity = Identity()
    identity.refresh()
    print(f"[*] client identity: {identity.browser} {identity.browser_major} (build {identity.build_number})")
    api = DiscordAPI(token, identity=identity)

    dump_path = Path(args.dump) if args.dump else None
    if dump_path and dump_path.parent != Path("."):
        dump_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        run(
            api,
            list_only=args.list,
            run_all=args.all,
            claim_mode=claim_mode,
            games_dir=Path(args.games_dir),
            dump_path=dump_path,
            ci=ci,
            game_mode=args.game_mode,
            experimental_activity=args.experimental_activity,
            notify_url=notify_url,
            human=args.human,
            skip_chance=args.skip_chance,
            max_quests=args.max_quests,
            only_video=args.only_video,
            max_completions=resolve_completion_cap(args, ci),
            cooldown_wait=resolve_cooldown_wait(args, ci),
        )
    except (KeyboardInterrupt, EOFError):
        print("\n[*] stopped")
    except ApiError as err:
        print(f"[!] API error: {err.message}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
