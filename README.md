<div align="center">

# 🛰️ Orbital

*completes discord quests automatically — no game downloads, no pc required*

<img src="https://img.shields.io/badge/runs%20on-github%20actions-2088FF?style=for-the-badge&logo=githubactions&logoColor=white" alt="actions badge"/>
<img src="https://img.shields.io/badge/works%20on-android-3DDC84?style=for-the-badge&logo=android&logoColor=white" alt="android badge"/>
<img src="https://img.shields.io/badge/python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="python badge"/>

*run it from github (works from your phone) or locally on windows.*

</div>

---

> [!WARNING]
> This is a selfbot: it automates your Discord **user account**, which violates
> the [Discord Terms of Service](https://discord.com/terms). Discord enforces
> against quest automation and can warn or suspend accounts that use it. Use an
> account you can afford to lose. Running it on GitHub Actions also technically
> violates GitHub's
> [Acceptable Use Policy](https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies).

---

## 🚀 quick start (github — works from android)

**1. fork this repo** (button top-right of the repository page)

**2. add your token:** your fork → **settings** → **secrets and variables** →
**actions** → **new repository secret**:

| secret | required | what it does |
|---|:---:|---|
| `TOKEN` | ✅ | your discord account token |
| `MODE` | — | set to `1` to **only do video quests** (safest mode) |
| `WEBHOOK_URL` | — | get a discord dm/notification when quests finish |
| `AUTO_CLAIM` | — | set to `1` to auto-claim rewards (can hit a captcha) |
| `DAILY_CAP` | — | stop after N completions in one run (default `3`) |
| `COOLDOWN_WAIT` | — | if the daily cooldown ends within N minutes, wait it out and run (default `150`, `0` = never wait) |

> [!NOTE]
> GitHub **never copies secrets when a repo is forked** — you must add them
> yourself in your fork. If you forget the `TOKEN`, the workflow will stop and
> print these same instructions instead of failing with an error.

**3. enable actions:** your fork → **actions** tab → click **enable workflows**.

done. it runs twice a day automatically, or trigger it anytime:
**actions** → **quests** → **run workflow**.

- claim your rewards manually in the discord app (quests page) — safer that way
- if scheduled runs stop after ~60 days of no commits: push any tiny commit

### 🔑 getting your token

open `https://discord.com` in a desktop browser → log in → `f12` → **network**
tab → reload the page → click any request to `discord.com/api` → **request
headers** → copy the `authorization` value. never paste your token into random
"token grabber" websites.

### 🧺 which mode should i use?

| mode | completes | risk |
|---|---|---|
| default | all quest types (videos, games, consoles) | game quests use forged heartbeats from github's cloud ips — the most detectable thing |
| `MODE=1` | video quests only | much safer — indistinguishable pacing from the real player |

for the safest possible setup: keep `MODE=1` on github, and run game quests
locally in client mode (below).

## 🌙 the daily quest cooldown

Discord now puts an account on a **cooldown after it accepts its daily share of
quests** — for most accounts that is three quests, and the cooldown lasts about
24 hours from the completion that hit the limit.

While the cooldown is on:

- `GET /quests/@me` carries `quest_enrollment_blocked_until`
- every new enrollment is refused with **404 code 260008 ("Unknown quest")**
- progress on quests you already accepted still counts

Orbital handles this by design, so a cooldown is a calm stop instead of a wall
of errors:

- it reads the cooldown **before** the run and exits with a clear message (the
  workflow stays green — a cooldown is normal, not a failure)
- if the cooldown ends **within `COOLDOWN_WAIT` minutes** (default 150) it does
  not quit: it sleeps that long, adds a random 3-10 min so the restart is not
  on a round time, then runs. a short cooldown no longer costs you the day
- it stops after `DAILY_CAP` completions (default `3`), before Discord closes
  the door
- if an enrollment is still refused mid-run, it re-reads the account state,
  stops, and tells the webhook why
- it spaces completions 4-6 minutes apart instead of firing them back to back
- the workflow tries twice a day (each after its own random 0-45 min delay), so
  a cooldown that outlasts one attempt still gets caught later

rewards for quests that are already complete can always be claimed in the
discord app, cooldown or not.

## 🖥️ local usage (windows, python 3.10+, zero dependencies)

```powershell
$env:DISCORD_TOKEN = "your token"

python main.py                    # interactive: list, pick, complete
python main.py --only-video       # safest: video quests only
python main.py --all --auto-claim # run everything, claim everything
python main.py --human            # 1-3 random quests, 10-45 min apart
python main.py --list             # just look, do nothing
```

useful flags: `--max-completions N` (stop after N completions, `0` = no cap),
`--cooldown-wait MIN` (sleep out a cooldown that ends within MIN minutes, `0` = off),
`--dump quests.json` (save the raw quest payload).

### 🎮 game quests: two ways

- **client mode** (default when the discord desktop app is running): orbital
  copies a tiny windows system file under the game's real `.exe` name and runs
  it hidden. your own discord client sees the "game" and reports the play time
  itself — no download, and it looks real to discord. **safest option.**
- **rest mode** (automatic on github): orbital sends the "playing game x"
  heartbeats itself. works anywhere but is the most detectable technique.

so: **discord open → game quests are safe; discord closed or github → consider
`--only-video` / `MODE=1`.**

## 🧺 what it can and can't do

| quest type | status |
|---|---|
| watch a video (desktop + mobile) | ✅ done — real player pacing |
| play a game on desktop / xbox / playstation | ✅ done — client mode locally, heartbeats on ci |
| play an activity | ⚠️ experimental (`--experimental-activity`), often rejected |
| stream a game | ❌ impossible to fake — skipped |
| earn an achievement | ❌ impossible / riskiest — skipped |

## 🛠️ troubleshooting

| problem | fix |
|---|---|
| `401 unauthorized` | token wrong or expired — grab a fresh one |
| every enroll says `404 code=260008` | the account is on Discord's daily quest cooldown — wait for it to end |
| `blocked new quest enrollment until ...` | same cooldown; nothing to fix, run again after that time |
| workflow does nothing | check the actions log; missing `TOKEN` prints setup steps |
| schedule stopped | github disables it after 60 idle days — push a commit |
| game quest no progress (local) | discord desktop must be open + quest visible in your quests page |
| claim hits a captcha | claim manually in the discord app |
| everything broke overnight | discord changed its private api (happens) — run `python main.py --dump quests.json` and compare |

## 📄 notes

quest icons and names belong to discord. this project is not affiliated with
discord.

---

<div align="center">

*made with 🛰️ by apple-ish*

</div>
