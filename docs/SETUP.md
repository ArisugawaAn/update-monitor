# update-monitor

Personal, non-commercial social-media update notifier. Periodically checks a
set of public accounts and websites (configured in `monitor/config.py`) and
sends one email per new item. Runs entirely on GitHub Actions (free tier).

## Sources

- Instagram (stories of the configured public accounts; checked every 10 min)
- Instagram posts/reels (private API via `instagrapi`, separate source from
  stories — needs its own session, see the secrets table below; checked every
  30 minutes, to stay well clear of Instagram's rate limits)
- X / Twitter (public RSS mirrors; main account every round, other secondary
  accounts every 15 min)
- YouTube (official channel feeds; if a feed fails with 404/500/timeout the
  source falls back to YouTube Data API v3 uploads-playlist and notifies the
  same way — needs the `YOUTUBE_API_KEY` secret, skipped silently if unset)
- TikTok (public profile)
- Several official websites (HTML parsing; every 15 min)

## Setup — GitHub Secrets

| Secret | Purpose |
|---|---|
| `IG_COOKIE` | session cookie string for the Instagram source |
| `IG_COOKIE_LABELS` | optional comma-separated names for each `IG_COOKIE` line, so alert emails name the account (optional) |
| `IG_POST_SESSION_JSON` | instagrapi `session.json` content for the Instagram posts/reels source |
| `SMTP_USER` | sender email account |
| `SMTP_PASS` | sender SMTP app-password |
| `NOTIFY_TO` | recipient email address |
| `YOUTUBE_API_KEY` | YouTube Data API v3 key for the feed fallback (optional) |
| `EKDB_DISPATCH_URL` | ekdb site root URL for subscriber dispatch (optional — unset = feature off) |
| `EKDB_MONITOR_TOKEN` | Bearer token matching ekdb's `EKDB_MONITOR_TOKEN` env var (optional) |

Optional: `NOTIFY_TITLE_PREFIX` — subject prefix for sources not explicitly
mapped in `monitor/config.py`; see `NOTIFY_PREFIX` / `NOTIFY_PREFIX_BY_ACCOUNT`
there for the exact mapping.

## Operations

- **Run once manually**: Actions → monitor → Run workflow
- **Verify the pipeline (health check)**: Actions → Run workflow → mode:
  `test-email` — probes every source and sends a test email; use it any time
  you want to confirm the email path works
- **Pause**: Actions → monitor → `···` → Disable workflow
- **Refresh Instagram session**: update the `IG_COOKIE` secret value
- **Change sources/accounts**: edit `monitor/config.py` and push
- **Change frequency**: edit the `cron` in `.github/workflows/monitor.yml`
  (5 minutes minimum — GitHub Actions scheduling limit; intentionally not faster)
- **Tests**: `python -m pytest tests/ -q` (mocked, no network)

Runtime state is stored in `monitor_state.json` and committed back to this
repository by CI (per-source seen/notified/baseline bookkeeping).

## ekdb dispatch (optional subscriber notifications)

When `EKDB_DISPATCH_URL` + `EKDB_MONITOR_TOKEN` are set, every new update is —
in addition to your own email (unchanged path) — batch-POSTed to ekdb's internal
endpoint, where ekdb matches per-user subscriptions and sends notification
emails (ekdb owns users / verified emails / subscription choices). Semantics:

- **At-least-once on this side**: a failed push keeps the items in a per-source
  `unpushed` queue in `monitor_state.json` and re-pushes them next round
  (together with any new items). ekdb dedupes by
  `(source_key, external_id)` unique constraint, so re-pushes are safe.
- The **source catalog** (all monitored accounts, derived from `config.py`)
  travels with every push; when the catalog hash changes (account added or
  removed) it is synced on the next round even without new updates, so ekdb's
  subscription checkboxes stay in sync automatically.
- Unset either variable = feature off; monitoring and your own email behave
  exactly as before. ekdb-side setup (SMTP, tables, endpoints) is documented in
  the ekdb repository.

Reliability: sources depend on third-party public endpoints and may degrade
independently; failures are logged per source and trigger alert emails after
a consecutive-failure threshold. No guarantee of real-time delivery — the
target cadence is ~5 minutes, subject to GitHub Actions scheduling delays.

Cooldown (ban avoidance): the Instagram posts/reels source talks to Instagram's
private API, so repeated retries after a rate limit can deepen the account flag.
Mirroring the Story source's `checkpoint` handling, **only that source** cools
down on failure: no request at all for the next N rounds (rate-limit errors use
the longer N; a round is one scheduled run ≈5 minutes, so the default rate-limit
cooldown is ≈60 minutes, independent of the source's own interval), skips are
not counted as success/failure, one alert email is sent per incident (re-armed
after recovery), and an hourly sweep does not bypass it. Every other source
keeps its normal cadence. Tune it in `monitor/config.py` (`COOLDOWN_SOURCES`,
`COOLDOWN_TICKS`, `RATE_LIMIT_COOLDOWN_TICKS`, `RATE_LIMIT_MARKERS`); sources
not listed there behave exactly as before.

Silent-blindness guard (story source): Instagram answers an *unauthenticated*
request with a clean-but-empty JSON (`{"reels": {}, "status": "ok"}`) instead of
an error, while an authenticated response always carries a `reels_media` key.
The story source fails loudly (alert email within ~1 hour) when that marker is
missing, instead of silently reporting zero stories — the 2026-09-24/27 outage
(a dead cookie looking "healthy" for 3 days) is exactly what this prevents.

Quiet hours + cookie rotation (story source): `ig_story` sends no requests
between 03:00–07:00 JST (`QUIET_HOURS_JST` in `monitor/config.py`; skips don't
count as checks and polling resumes on the first tick after 07:00), and the
`IG_COOKIE` secret may hold **multiple** cookies (one per line, or separated by
`|||`) — every 10-minute window rotates the starting cookie so each account is
polled 1/N as often, and a rejected cookie fails over to the next one within
the same round. All cookies dead ⇒ loud alert + failure cooldown instead of
hammering Instagram.

Alert emails identify the account: every error raised by the story source is
tagged with the cookie it was using — the matching name from the optional
`IG_COOKIE_LABELS` secret (comma-separated, same order as the `IG_COOKIE`
lines) or `index/total`, plus the `ds_user_id` extracted from the cookie
itself. When all cookies are dead, the alert lists every cookie's failure
reason, so there is no guessing which account to re-login. A cookie that dies
while rotation covers it (the round still succeeds) triggers its own one-time
alert immediately; the alert re-arms automatically once that cookie serves
again, and the test-email health snapshot lists taken-over cookies too.

## X mirror pool & stale-burst guard (2026-12)

The X source tries `config.X_MIRRORS` in order (direct, then each via `r.jina.ai`)
and stops at the first feed that passes the "current timeline" check: the feed must
contain most of the recent tweets already seen for that account (`X_KNOWN_RECENT` /
`X_MIN_OVERLAP` / `X_REGRESSION_GRACE_S`). A feed that merely parses — e.g. a mirror
returning a dump of years-old tweets — is rejected and the next candidate is tried;
if none passes, the source fails loudly (alert after `ALERT_THRESHOLD` rounds)
instead of silently reporting "healthy". A full outage costs at most
`X_CHECK_BUDGET_S` seconds per check.

Candidates come from three independent families and are interleaved (one mirror, one
feed, next mirror, ...): the teapawt nitter family (`X_MIRRORS`), FxEmbed's RSS output
(`X_FEEDS`, `https://fxtwitter.com/<handle>/feed.xml` — an open-source Cloudflare
Worker with a 2-minute public cache). A failure in either family only costs a few
seconds before the next candidate is tried. The pool deliberately contains only the
teapawt operator's endorsed domains (d420.net) and FxEmbed: several outside nitter
instances were removed after they served ~123-item deep-history feeds (an account's
years-old tweets) whenever their backends could answer, which passed the timeline
check and flooded alerts at night.

Timeline: the teapawt family was the only reliable one from 2026-11 to 2026-12-10. On
2026-12-10 ~21:52 UTC X's `UserTweets` endpoint started failing intermittently for
every account (tracked as FxEmbed/FxEmbed#2850), which broke nitter instances, teapawt
and FxEmbed at the same time; teapawt then turned on a human Cloudflare check
(anti-DDoS) that scripts must not bypass. FxEmbed's per-request success varies between
0% and ~60% over time and is independent of the caller's IP, so the source relies on
several candidates and repeated rounds rather than on retries or proxies. Re-validate
the lists from time to time with
`curl -A "Feedfetcher-Google" https://fxtwitter.com/<handle>/feed.xml`.

Stale guard (X sources only): any new item published more than `BURST_STALE_HOURS`
ago is recorded as seen but **not** mailed individually and not pushed to ekdb — a
single alert email lists the round's stale items instead. The check ignores batch size
(a Dec 26/29 2026 incident had 1–3 stale items per round slip past the old >=5
threshold) and costs no requests: a healthy timeline never yields >24h-old new items,
and genuinely missed tweets (e.g. found again after an outage) still reach you inside
that alert. Recent items and items without a publish time are notified as before.

State is committed even when the monitor step exits non-zero (rounds in which only
X sources were due and all failed), so fail streaks and the round counter keep
advancing and the other sources keep their cadence during an X outage.
