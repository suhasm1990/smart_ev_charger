# Smart EV Charger ⚡☀️

A Python daemon on a home NAS that charges the EV from solar and the Tesla Powerwall, avoids on-peak
rates, and is run day to day from Telegram.

## How it works

Every 15 minutes it reads the Powerwall (Tesla Fleet API, or NetZero as the fallback) and the ChargePoint Home Flex, then:

- **Starts** charging inside today's **charge window** when the Powerwall is at or above the **start %**.
- **Stops** when the Powerwall drops below the **stop %** or the window ends. Solar readings don't start or stop it.
- **Never** charges when the Powerwall is off-grid or in storm mode. Automation also never charges below the 15%
  critical reserve (except for a goal, below), or in a weekday night blackout if you set one (not on utility holidays; the planner clears
  it each morning). A manual start (`/full`, *"charge at 32A"*) stops only at the guard % or stop time you give it.

At **07:00** (or on `/plan`) an AI planner sets the window and the start/stop %. It uses the last 7 days'
hourly solar, the Powerwall's current level, evening needs and today's rates. The window is kept between 06:00
and 17:00 (the start of on-peak).

**Miles goals** (*"add 100 miles by tomorrow"*): the window is used first; only the shortfall charges at the
cheapest night rate. The goal clears itself when met or expired.

**Battery goals** (*"Tesla to 80% by 7 AM"*): the same, but measured from the Model Y's own battery reading. The goal is
a minimum: solar charging may continue up to the car's own charge limit, which also caps the goal. One goal is active at a time.

**Goals come before the Powerwall.** In the cheapest hours a goal charges at any Powerwall level, even below the stop % and
the 15% reserve. The Powerwall then drains only to the backup reserve set in the Tesla app, and the grid supplies the
rest. Off-grid, storm mode and a night blackout still stop it.

**Evening Model Y check.** At 20:00 one reading is used to remind you to plug in if the battery is under 40% and unplugged,
and to report a low-tire warning or a waiting software update (once each). Change it with *"remind me below 50% at 9 PM"*.

**Real cost per mile.** The odometer is logged at each plug-in, and in the evening or on `/car` if the car is
awake (Tesla leaves it out for a sleeping car). The weekly report, or *"what does the
Tesla really cost per mile?"*, compares it with the energy charged at home, corrected for the battery level. Stretches with
charging away from home are detected and left out. Solar and Powerwall energy count as free, as elsewhere in the app.

**Two cars, one charger.** ChargePoint can't tell the Model Y from the Prologue, so each plug-in sends a Telegram
question with a button per car (swaps are noticed at the next 15-minute check; use `/car` if one was missed).
Until you answer, it counts as the last car. A late or corrected answer also fixes the energy already logged. Sessions,
the weekly report and the dashboard show energy, miles and cost per car, and a miles goal only counts, and only
charges at night, the car it was set for. Everything before the first recorded plug-in counts as the Prologue.

**Reading the Model Y.** Once allowed, the app asks the Tesla Fleet API at each plug-in whether the Model Y is the car
connected, so the buttons are only for corrections, and shows its battery, limit and range in `/status`, `/car` and the
dashboard (`/car` adds tires, odometer and pending update). To allow it: enable the *Vehicle Information* scope for the app at developer.tesla.com, send `/car`, open
its link and approve, then send `/car` again. The stored Tesla token picks up the new access, so no rebuild is needed.
The car is never woken, its location is not read, and it is read at most every 30 minutes, plus once per
plug-in, full charge, new battery goal and evening; car
reads stop at 80% of `TESLA_MONTHLY_CALL_BUDGET` so the Powerwall comes first.

## Quick start

Needs Python 3.13+ (the image uses 3.14), a NetZero API token, a ChargePoint account, a Telegram bot token and
a Google service account with edit access to your sheet.

```bash
cp .env.example .env            # fill in the credentials
# put the service account key next to it as service_account.json
docker compose up -d --build    # or, without Docker: pip install -r requirements.txt && python main.py
```

For the NAS, `./deploy_nas.sh` builds the image on your Mac, streams it to the NAS over ssh and replaces the
`smart_ev_charger` container (set `NAS=user@host` to override the default). It needs passwordless ssh
(`ssh-copy-id`) and the NAS user in the `docker` group. `./build_docker.sh` only builds the image.

## Using it (Telegram)

| Command / message | What it does |
| :--- | :--- |
| `/status` | Instant status card: car, Powerwall, solar, window, rate, goal (no AI needed) |
| `/stop`, `/auto` | Stop charging now / hand control back to automation (no AI needed) |
| `/car` | Which car is on the charger; tap to change it |
| `/plan` | Run the planner now: window, start/stop %, appliance tip |
| `/update` | Pull the latest code from `main` and restart (~10 s) |
| `/logs 30 ERROR` | Recent events / errors |
| `/model` | Show or switch the AI model |
| `/bill` | Monthly bill infographic |
| *"Add 100 miles to the Tesla by tomorrow"* | Set a miles goal for one car (the one on the charger if you don't say) |
| *"Tesla to 80% by 7 AM"* | Set a battery goal for the Model Y |
| *"When will it reach 80%?"* | Estimated clock time, from the car's battery and the charging power (tell it the Prologue's %) |
| *Any other question* | The AI picks the tools it needs, web search included; tap "Tool calls" under the answer to see them |
| *"Charge at 32A until 16:00"* | Manual boost with an auto-stop (an hour already past means tomorrow) |
| *"How many miles did I add today?"* | Miles, kWh and cost |
| *"Alert me when the battery hits 80%"* | One-off custom alert |
| *"Investigate why charging stopped and fix it"* | Dev agent: reads logs and code, opens a GitHub PR (needs `GITHUB_TOKEN`) |
| `/clear` | Forget the chat history |

The slash commands also appear in Telegram's `/` menu. A manual start or stop pauses automation until `/auto`
or the daily reset (the blackout end hour, midnight once the planner has run).

A stop message includes the session's time, kWh and miles. With a miles goal active and the car unplugged,
you get one "plug in" reminder a day.

Every start sends a 🟢 message: a **planned restart** or an **⚠️ unexpected stop** (crash, out-of-memory,
power loss), with downtime, code version and NAS memory.

Web dashboard: `http://<nas>:8080`. Set `DASHBOARD_TOKEN` to protect it, then open it with `?token=<value>`.

`/bill` sends an infographic like this:

<img src="docs/sample_monthly_report.png" alt="Sample monthly bill report" width="420">

## Deploying changes

The image holds only `.env` and `service_account.json`. On every start, `entrypoint.sh` pulls `origin/main`
and runs `pip install`.

- **Code change:** push to `main`, then send `/update`. No rebuild is needed.
- **New `.env` value:** needs an image rebuild (`./build_docker.sh`, then redeploy). Avoid this: give new
  settings a default in `core/config.py`, or make them runtime-tunable (below).

## Settings

Most are set in `.env` (see `.env.example`). These can be changed live and are stored in the Google Sheets
**Settings** tab, which overrides `.env`:
`BATTERY_START_PCT` / `BATTERY_STOP_PCT` / `BATTERY_LOW_RESERVE_PCT`, `ALLOWED_CHARGE_START_HOUR` / `END_HOUR`,
`NIGHT_BLACKOUT_*`,
`LLM_PROVIDER` / `LLM_MODEL`, `MANUAL_MODE_OVERRIDE`, `PROLOGUE_MILES_PER_KWH`, `MODEL_Y_MILES_PER_KWH`,
`PLUG_REMINDER_PCT`, `PLUG_REMINDER_HOUR`, `CHECK_INTERVAL_MINUTES`.

| Key `.env` values | Purpose |
| :--- | :--- |
| `TESLA_CLIENT_ID`, `TESLA_REFRESH_TOKEN`, `TESLA_ENERGY_SITE_ID` | Tesla Fleet API (preferred Powerwall source); `tools/tesla_fleet_check.py check` prints them (`TESLA_CLIENT_SECRET` is only used by that script). The refresh token is only the seed; Tesla rotates it, and the newest is kept in `logs/tesla_fleet.json` and backed up to the Sheet's Settings tab (`TESLA_TOKEN_STATE`) so a fresh container picks it up |
| `NETZERO_*`, `CHARGEPOINT_*`, `TELEGRAM_*` | API credentials (NetZero optional when Tesla is set) |
| `LLM_MODEL`, `GEMINI_API_KEY`, `NVIDIA_API_KEY` | AI model (optional override; see below) |
| `UTILITY_PROVIDER` | Rate plan: `MID` (default) or `PGE`. Any other name uses MID's energy rates with your own `UTILITY_*` fees |
| `PUSHOVER_*`, `GITHUB_TOKEN` | Optional: Pushover notifications; dev-agent pull requests |
| `POWERWALL_USABLE_KWH`, `PROLOGUE_MILES_PER_KWH`, `MODEL_Y_MILES_PER_KWH` | 13.5 kWh, 2.8 mi/kWh (Prologue), 3.65 mi/kWh (Model Y Premium AWD) |
| `TESLA_MONTHLY_CALL_BUDGET` | 4500 calls (about $9 of Tesla's $10 monthly credit); past it, live data uses NetZero until the 1st |

**Metered energy history.** The charger pulls yesterday's 5-minute energy history once a night (one API call) into
`logs/energy_history_v2.csv`, and on start backfills the current and previous month with one call per month. Today so far
is fetched only when the dashboard or bot asks, at most once an hour. Home usage, solar, grid import/export, bills and
`/report` come only from this history, each interval priced at its own TOU rate. EV figures still come from the
ChargePoint meter in the charger log.

**Changing the AI model.** The default is `DEFAULT_LLM_MODEL` in `core/config.py` (currently `gemini-4-hydrogen`).
The provider is worked out from the model name, so a model name is all you ever set. To switch at runtime, send
`/model` in Telegram: it shows the six best free models your keys can use as buttons, ranked by the Artificial
Analysis Intelligence Index (0-100, read live from OpenRouter's public model list). Tap one to test it and switch.
You can also send `/model <model name>` (e.g. `/model nvidia/nemotron-3.5-super-vl-120b-a12b`); `/model default` goes
back to the code default. A new model gets one small test call first and is saved only if it answers; working
models are listed under `/model` for one-tap reuse. For a model hosted by another company, put the provider first:
`/model nvidia:moonshotai/kimi-k3.1-pro` (NVIDIA NIM, free with `NVIDIA_API_KEY`), `/model groq:openai/gpt-oss-120b`
(`GROQ_API_KEY`) or `/model openrouter:qwen/qwen3-coder:free` (`OPENROUTER_API_KEY`). `/model openai` uses
`gpt-6.1-sol` (`OPENAI_API_KEY`, a paid API unless the account has OpenAI's free daily tokens). `/model free` lists the
free chat models of every provider with a key, live from their APIs, as buttons: tap one to test it and switch
(`/model free groq` or `/model free kimi` narrows the list). Order of precedence: code default < `LLM_MODEL` in `.env` < Sheets Settings tab.
If the primary keeps failing or its model is retired (404), `LLM_FALLBACK_PROVIDER` (default `gemini`) takes over
with the code default model, or `gemini-3.8-flash` when the default is already the primary.

Google Sheets also holds **Telemetry** (~62 days of 15-minute readings) and **System Logs** (last 500 events).
Telemetry is also written to `logs/charger_log.csv`, which is used when Sheets is unreachable.

## Troubleshooting

| Telegram warning | Fix |
| :--- | :--- |
| ⚠️ Tesla sign-in needed | Tesla rejected the stored refresh token. Run `python tools/tesla_fleet_check.py login`, put the new `TESLA_REFRESH_TOKEN` in `.env` and redeploy with `./deploy_nas.sh`. NetZero covers live data meanwhile, if set. |
| ChargePoint login fails | Usually an expired Coulomb token (a `FORBIDDEN` on every login has also been ChargePoint blocking the library; see `services/chargepoint.py`): sign in at driver.chargepoint.com in a browser, copy the `coulomb_sess` cookie into `CHARGEPOINT_COULOMB_TOKEN` and redeploy. Starts are skipped while the charger can't be read. |
| Settings or telemetry not saved to Sheets | Sheets was unreachable or over quota. The charger keeps running on `.env` values and `logs/charger_log.csv`, and syncs again on its own. Check that the service account still has edit access to the sheet. |

## Code map

| Path | What's there |
| :--- | :--- |
| `main.py` | Scheduler and the 15-minute control cycle |
| `core/decision.py` | Start/stop rules (pure function, easiest place to change behaviour) |
| `core/config.py`, `core/state.py` | Settings (env → Sheets) and runtime state |
| `core/cars.py` | Which car is on the charger, and miles per kWh for each |
| `core/tou.py`, `core/goal.py`, `core/lifecycle.py` | Rates, miles goals, startup notice |
| `reporting/odometer.py` | The Model Y's real mi/kWh and cost per mile |
| `core/sensors.py` | Night-time clean-up of Powerwall readings (live and logged) |
| `agent/daily_agent.py` | Morning planner prompt and validation |
| `agent/telegram_bot.py`, `agent/llm_client.py` | Telegram bot, AI tools, model fallback |
| `agent/alerts.py`, `agent/dev_agent.py` | Custom alerts; the code-fixing dev agent |
| `services/` | Tesla Fleet API, NetZero, ChargePoint and Google Sheets clients |
| `reporting/` | Telemetry, energy/bill analytics, notifications |
| `dashboard/` | Web dashboard |

## Development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
ruff check .
python -m unittest discover -s tests -t .
```

Tests run offline and never touch the live sheet. Each test file starts with `import tests` (kept first by
`# isort: split`), which points Sheets at a fake credentials file. CI runs the same lint and tests on every
push and PR.

## Security

- `.env` and `service_account.json` are git-ignored but baked into the image. Never push or share the image
  (or build with `--build-arg EMBED_SECRETS=0` and mount them instead).
- The bot only answers `TELEGRAM_ALLOWED_USER_ID`, and stays off if that is unset. Treat that account as root:
  through the dev agent it can run shell commands in the container.
- Without `DASHBOARD_TOKEN` the dashboard is readable by anyone on your network. It is read-only.
