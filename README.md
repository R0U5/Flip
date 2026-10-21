# Flip — Twitch farm/harvest bot

A tiny, dependency-free Python bot for the Citrus_Alerts farming game in
Twitch.tv chat.

It runs this loop, forever:

1. Sends `!farm` in chat.
2. Reads the reply, e.g.
   `Citrus_Alerts: @r0u5, 🌱 Your oranges are still growing! ~4m 59s.`
   and parses the remaining time (`4m 59s`).
3. Waits exactly that long **+1 second**, then sends `!harvest flip`.
4. Starts the next cycle.

Because the wait is always taken from the game's own reply (with a 5-minute
fallback only when chat doesn't answer), the bot never guesses, never
tight-loops, and never spams.

## Requirements

- Python 3.8+ (no packages to install — standard library only)
- A (free) Twitch application — for logging into chat as your account and
  refreshing tokens automatically

## Setup — do this once, never touch tokens again

Twitch access tokens expire every few hours by design. The bot handles
that itself: it validates its token at startup and before every reconnect,
silently mints a fresh one via OAuth refresh when needed, and stores the
current pair in `token_cache.json` (gitignored). You authorize **once**:

1. Create/reuse a Twitch app at
   [dev.twitch.tv/console/apps](https://dev.twitch.tv/console/apps)
   (the same one you made for the Twitch CLI works). It must list
   `http://localhost:3000` under **OAuth Redirect URLs** and be a
   **Confidential** client. Copy its **Client ID** and **Client Secret**.
2. Configure:

   ```bash
   cp config.example.json config.json
   # edit config.json: set "username", "client_id", "client_secret"
   ```

3. Authorize in the browser (one time):

   ```bash
   python3 farm_bot.py --login
   ```

   Log in as the account that should type in chat. Tokens are saved to
   `token_cache.json`, and the bot refreshes them automatically forever.

4. Run it:

   ```bash
   python3 farm_bot.py
   ```

Stop any time with `Ctrl-C`. If the refresh token is ever revoked (you
changed your password or disconnected the app), the bot tells you to run
`--login` again.

**Alternative without a browser flow**: put a token from
`twitch token -u -s 'chat:read chat:edit'` into `"token"`, and the CLI's
printed *Refresh Token* into `"refresh_token"` — with client_id/secret set,
auto-refresh works from there too. A bare `"token"` with no client
credentials also still works; you'll just be back to manual regeneration
when it expires.

Environment variables override `config.json` for every credential:
`TWITCH_USERNAME`, `TWITCH_OAUTH_TOKEN`, `TWITCH_REFRESH_TOKEN`,
`TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`.

### Try it safely first

Set `"dry_run": true` in `config.json` and the bot will connect and log
everything it *would* send without actually posting to chat. Flip it back to
`false` when you're happy.

## How it stays polite

| Guard | Default | What it does |
|---|---|---|
| Adaptive timing | — | Every wait comes from the game's own reply, so timing tracks the real grow time even if it changes. |
| `min_send_interval_seconds` | 2 | Minimum gap between any two outgoing messages. |
| `max_messages_per_hour` | 40 | Hard cap; a normal ~5-minute cycle uses ~24/hour. |
| `reply_timeout_seconds` | 20 | How long to wait for Citrus_Alerts to answer. |
| `fallback_wait_seconds` | 300 | If there's no answer (bot offline, message missed), wait 5 minutes before trying again — never a rapid retry. |
| Reconnect backoff | 5s → 5min | Network drops reconnect with exponential backoff. |

Extra smarts:

- If the **harvest reply already includes the next grow time**, the bot
  schedules the next harvest directly and skips the extra `!farm` — fewer
  messages in chat.
- If it harvested slightly early and gets a "still growing! ~Xs" reply, it
  simply reschedules from that.
- If a reply says the oranges are **ready now**, it harvests after 1 second.

## Playing other commands while the bot runs

You can type `!steal`, `!stomp`, `!duel`, `$flip`, etc. yourself while the
bot is running. Their replies mention your name too (often with cooldown
times like "45–90 min"), so the bot explicitly ignores any Citrus_Alerts
message containing a phrase from `ignore_phrases` and never lets a message
it didn't ask for overwrite its schedule — unless it's an unambiguous crop
status ("still growing! ~Xs" or "ready"), which it uses to resync. As a
last guard, `max_wait_seconds` (default 1 hour) rejects any parsed time
that couldn't be a real grow time. If you find another command whose
replies confuse it, add a distinctive word from that reply to
`ignore_phrases` in `config.json`.

## Stream live check

By default (`"require_live": true`) the bot checks that the channel is
actually live before it starts, and re-checks every 5 minutes
(`live_check_interval_seconds`) while running:

- **At startup**: if the stream is offline, it prints a message and exits
  cleanly without sending anything.
- **While running**: if two consecutive checks say offline, it shuts down
  gracefully — closes chat, prints the session summary — and exits. One
  flaky check never kills a healthy session, and a check that *errors*
  (network hiccup) is ignored entirely.

The check uses the public channel page, so it needs no extra credentials.

## Auto-applying power-ups (Golden Seeds, Fertilizer)

Right before every harvest — after the crop is ready, before `!harvest
flip` goes out — the bot can check whether your power-ups are active via
the citrus.fyi API (`/api/oranges/inventory` and `/api/oranges/me`) and
buy any that aren't. Setup:

1. Run the helper — it does everything:

   ```bash
   python3 get_citrus_auth.py
   ```

   It opens the shop page; you paste one line into the browser console
   (F12 → Console) and the helper grabs the API token, verifies it, and
   writes it into `config.json` with `citrus.enabled` set to true. The
   token lasts about **7 days** — the bot warns you the day before it
   expires; just rerun the helper then. (If the console route fails,
   `python3 get_citrus_auth.py --paste` accepts the `Authorization`
   header copied from DevTools → Network instead.)
2. The default watch list is `["golden_seeds", "fertilizer"]`
   (`citrus.powerups`); the API is scoped by `citrus.platform` /
   `citrus.realm` (defaults `twitch` / `subathon`).
3. **Verify before trusting it**:

   ```bash
   python3 farm_bot.py --citrus-test
   ```

   This dumps the API responses with your auth and prints what the
   checker concludes for each power-up (ACTIVE / INACTIVE / NOT FOUND).
   If a verdict contradicts what the shop page shows, the API's JSON
   shape differs from what the parser expects — send the output and it
   can be adjusted.

How it behaves in the loop:

- Checks once per cycle, a few seconds **after** `!harvest flip` goes
  out, so freshly-bought power-ups (consumed by the harvest) are active
  again in time for the next one.
- Buys only what isn't active; failures never delay the next cycle.
- **Upgrades too**: items in `citrus.upgrades` (default `land_upgrade`,
  the "Expand Grove" yield upgrade) are bought whenever the shop says
  they're affordable — the shop item's `canPurchase` flag is computed
  server-side against your balance, so the escalating per-level cost is
  handled automatically. One level per cycle, skipped when disabled or
  at `maxLevel`.
- `citrus.buy_cooldown_seconds` (default 0) can rate-limit re-buys: set
  it to e.g. `600` to treat anything bought in the last 10 minutes as
  active, if you ever see the bot re-buying items it just bought.
- The purchase endpoint defaults to `POST /api/oranges/shop/purchase`
  with `{"itemId", "platform", "realm"}`. If buying fails with 404/400,
  capture the real request once (DevTools Network tab while clicking buy
  in the shop) and set `citrus.purchase_url` / `citrus.purchase_body`
  (use `"{item}"` as the placeholder for the item id).
- The token is your logged-in shop session — `config.json` stays
  gitignored for a reason. Env overrides: `CITRUS_COOKIE`, `CITRUS_AUTH`.

## Harvest log

Every cycle is appended to `harvest_log.csv`:

| column | meaning |
|---|---|
| `farm_sent_at` | when `!farm` was sent |
| `reported_wait_s` | grow time the game reported, in seconds |
| `harvest_sent_at` | when `!harvest flip` was sent |
| `observed_cycle_s` | actual seconds between the two |
| `result` | the game's reply to the harvest (or "(no reply)") |

This is your audit trail: it shows exactly what the bot sent and when, and
lets you spot the real average cycle time over a session.

## Configuration reference

All keys live in `config.json` (see `config.example.json`):

- `username` / `token` — your Twitch login (or use the env vars above)
- `channel` — channel to join (default `quicksandgm`)
- `alert_bot` — the game bot whose replies we parse (default `citrus_alerts`)
- `farm_command` / `harvest_command` — the messages to send
- `harvest_delay_seconds` — extra wait after the reported time (default 1s)
- `post_harvest_delay_seconds` — pause between a harvest and the next `!farm`
- `ignore_phrases` — Citrus_Alerts messages containing any of these are
  ignored (replies to `!steal`, `!stomp`, `!duel`, wagers, ...)
- `max_wait_seconds` — reject parsed times longer than this (default 3600)
- `require_live` / `live_check_interval_seconds` — see "Stream live check"
- `verbose` — show debug detail (same as running with `--verbose`)
- `client_id` / `client_secret` / `refresh_token` — for automatic token
  refresh (see Setup); `refresh_token` is optional once `--login` has run
- plus the rate-limit knobs in the table above

## The console

While running, the bot shows a live status bar at the bottom with a
countdown to the next action, the cycle number, and your session orange
total. Above it, timestamped events scroll by: sent commands (→), game
replies (←), and a green card after every completed harvest with the
cycle time and running totals. On exit (Ctrl-C or stream offline) you get
a session summary box.

- `python3 farm_bot.py --verbose` shows the bot's internal decisions
  (which messages it ignored and why).
- Colors turn off automatically when output isn't a terminal, or set the
  `NO_COLOR` environment variable.

## A note on fair use

This automates *your* account in *one* channel at a very low message rate.
Keep it that way: automating chat can be against a channel's rules even when
it's technically possible, so make sure the broadcaster is okay with players
botting the farm game, and shut it off if asked.
