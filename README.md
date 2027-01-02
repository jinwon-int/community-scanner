# Community Scanner

Multi-source community signal aggregator for OpenClaw agents.

## Sources

| Source | Fetch Script | API |
|---|---|---|
| Reddit | `reddit_fetch.py` → `reddit_adb_fetch.py` | reddit.com in Chrome on an Android device via ADB + DevTools (only backend) |
| DC Inside | `dc_fetch.py` | DC Inside web (needs `curl` with HTTP/2) |
| GitHub | `github_fetch.py` | GitHub API |
| Hacker News | `hn_fetch.py` | HN Firebase API |
| YouTube | `youtube_fetch.py` | YouTube Data API v3 |
| X/Twitter | `x_fetch.py` → `x_adb_fetch.py` | Logged-in Chrome on an Android device via ADB + DevTools (default); X API v2 with `X_BACKEND=api` |
| SearXNG | inline in aggregator | SearXNG JSON API |
| News Feeds | `news_feeds.py` | RSS + SearXNG |
| Discord | `discord_fetch.py` | Discord API with a bot token (the server must have invited the bot) |
| Discord channel in the phone app | `discord_adb_fetch.py` | Discord app logged in on an Android device, read via ADB UI dumps; standalone (not in the aggregator) |
| GeekNews | `geeknews_fetch.py` | news.hada.io front page (public HTML, ranked by points; no key) |
| Hugging Face Daily Papers | `hf_papers_fetch.py` | huggingface.co/api/daily_papers (public JSON; no token) |
| Clien | `clien_fetch.py` | clien.net board list (public HTML; default board `news` = 새로운소식) |

## Quick Start

### Full scan (all sources)
```bash
python3 community_aggregate.py hot --sources reddit dc github hn youtube searxng x
```

### Presets
```bash
# General news across communities
python3 community_aggregate.py --preset general-news

# Breaking world news (SearXNG)
python3 community_aggregate.py --preset breaking-news

# Korea news
python3 community_aggregate.py --preset korea-news

# X/Twitter signals only
python3 community_aggregate.py --preset x-news
```

### X/Twitter standalone
```bash
# Default backend: Chrome on an Android device (see "X/Twitter via ADB" below)
python3 x_fetch.py search "#AI lang:en" --limit 20
python3 x_fetch.py search "min_faves:1000" --top --limit 20
python3 x_fetch.py user elonmusk --limit 10

# Paid X API v2 instead
X_BACKEND=api TWITTER_BEARER_TOKEN="your-token" python3 x_fetch.py search "#AI lang:en"
```

### GeekNews / Hugging Face Daily Papers / Clien (standalone)

These run on their own and print JSON (`--format text` for a quick look); they
are not wired into `community_aggregate.py`. On failure they print
`{"items": [], "error": "..."}` to stdout and exit 2.

```bash
# GeekNews front page in rank order (points, comments, Korean summary)
python3 geeknews_fetch.py top --limit 20

# HF Daily Papers from the latest 2 daily batches, sorted by upvotes
python3 hf_papers_fetch.py daily --limit 20 --batches 2

# Clien 새로운소식: newest 2 list pages, posts from the last 2 KST days, sorted by views
python3 clien_fetch.py board news --pages 2 --days 2 --limit 20

# Clien 모두의공원: the site's own 공감순 (most liked) list
python3 clien_fetch.py board park --sort likes --pages 1 --days 2 --limit 20
```

### X/Twitter via ADB (default backend)

The X API needs a paid token, so the default backend reads x.com in **Chrome on an
Android phone that is already logged in to X**, over ADB and Chrome DevTools:

1. Enable USB or wireless debugging on the phone and make sure `adb devices` lists it.
2. Log in to x.com once in the phone's Chrome with the account used for collection.
3. Run `python3 x_fetch.py search "query"` on the host that has ADB access.

Each run forwards a free local port to Chrome's `chrome_devtools_remote` socket,
opens **one dedicated tab**, reads the rendered posts (id, url, author, ISO time,
full text, exact reply/repost/like/bookmark/view counts), then closes the tab and
removes the port forward. Auto-translated posts are switched back to the original
text first. Output matches the API backend (`items[]` with `id, text, url, author,
username, created_at, likes, retweets, replies, quotes, impressions`, plus
`bookmarks`, `lang`, `translated`, `backend`).

| Env Var | Purpose | Default |
|---|---|---|
| `X_BACKEND` | `adb` or `api` | `adb` |
| `X_ADB_SERIAL` | device for `adb -s` | only connected device |
| `X_ADB_BIN` | adb binary | `adb` |
| `X_ADB_BUSY_POLICY` | `skip` refuses to run while the phone is in use (screen on, non-launcher app in front); `force` runs anyway | `skip` |
| `X_ADB_LEASE_FILE` | shared-phone screen lease (ccc-node `device_lease.py`); a live lease held by anyone skips the run, even with `force`; an unreadable file counts as held; empty disables | `~/.ccc-node/device-lease.json` |
| `X_ADB_IDLE_MINUTES` | with no lease, a non-launcher app in front but no touch/key input for this long is treated as left behind by a tool: the run collects and returns the phone to the launcher (`0` = old rule, app in front means in use) | `30` |
| `X_ADB_PAGE_TIMEOUT` | seconds to wait for posts to render | `30` |
| `X_ADB_CHROME_PACKAGE` | Chrome package name | `com.android.chrome` |
| `X_HOT_QUERY` | X search used for the aggregator's generic `hot` query on the ADB backend | `min_faves:1000 -filter:replies` |

Notes and limits:

- **Read-only.** The collector never posts, likes, follows or types; it only
  creates, reads and closes its own tab and never reads other tabs.
- **Screen.** Android Chrome does not render background tabs, so the collector
  brings Chrome to the front for a few seconds and afterwards puts the phone back:
  home screen if it started there, home screen and screen off again if the screen
  was off. Nothing is undone if someone opened another app during the run. Runs
  are skipped while someone is using the phone unless `X_ADB_BUSY_POLICY=force`.
- **Screen off.** Chrome barely renders while the screen is off, so a run that
  starts with the screen off wakes it for the run and turns it off again
  afterwards. On a device with a secure lock screen the page cannot render
  behind it; use a device without one or run while it is unlocked.
- **DevTools exposure.** While a run is active, the forwarded port gives local
  processes on the ADB host DevTools access to the phone's whole Chrome profile.
  The port is removed in a `finally` block; run it only on a trusted host.
- **Account risk.** Automated reading may conflict with X's terms; keep the
  frequency low and prefer a dedicated collection account.
- Counts come from X's accessibility labels (Korean and English supported).

### Reddit via ADB (only backend)

Reddit now answers direct `.json`/`.rss` requests with HTTP 403 ("blocked by
network security"), even from a phone browser, while the normal web pages still
render without login (a plain HTTP client gets a JavaScript bot check instead).
So `reddit_fetch.py` always delegates to `reddit_adb_fetch.py`, which reads the
rendered reddit.com pages in the **same phone Chrome** the X backend uses. No
Reddit login is needed. The direct HTTP backend (`REDDIT_BACKEND=http`) has been
removed; the variable is ignored if still set.

```bash
python3 reddit_fetch.py subreddit LocalLLaMA --sort hot --limit 40
python3 reddit_fetch.py search "qwen" --subreddit LocalLLaMA --sort top --time week --limit 20
python3 reddit_fetch.py post 1abcdef
python3 reddit_fetch.py comments https://www.reddit.com/r/x/comments/1abcdef/title/ --sort top --limit 20
```

- **Contract.** The CLI and payload shape of the former HTTP backend; items go through
  `normalize_submission` (comments use the `flatten_comments` keys), plus a
  top-level `"backend": "adb"`. Fields the page does not show are `null`:
  `selftext` is only filled for text posts, `over_18`/`spoiler`/`stickied` are
  `null` on subreddit feeds (search results do carry `over_18`/`spoiler`), search
  results have no `url`/`selftext`, and `search_summary`/`search_updated` are empty.
- **Same device handling.** It reuses `x_adb_fetch.collect`, so the busy skip,
  wake/sleep, own-tab-only, port-forward cleanup and giving the screen back are
  exactly those of the X backend (see above), and the `X_ADB_SERIAL`, `X_ADB_BIN`,
  `X_ADB_BUSY_POLICY`, `X_ADB_PAGE_TIMEOUT` and `X_ADB_CHROME_PACKAGE` settings
  apply to Reddit runs too. There is no Reddit-specific variable.
- **Errors.** A busy device, Reddit's block page or a bad argument prints a JSON
  object with `error` (and `items: []`) and exits 1; `--format text` prints
  `ERROR: ...` to stderr instead.
- **Limits.** Feeds are scrolled until `--limit` (de-duplicated, at most six
  scrolls, about 25 posts per scroll). The post page only renders the first few
  comments without clicking "more comments", which the collector does not do, so
  `comments` usually returns fewer than `--limit`. The aggregator's generic `hot`
  query reads four subreddits, i.e. four short device runs. Text and layout are
  Reddit's mobile web DOM (`shreddit-post`, `shreddit-comment`, search result
  units) and may change without notice.

| Env Var | Purpose | Default |
|---|---|---|
| `X_ADB_*` | device, adb binary, busy policy, page timeout, Chrome package (shared with X) | see X table |

### Discord channel via the phone app

`discord_fetch.py` only works where the server's admins have invited your bot.
`discord_adb_fetch.py` reads one channel that the phone's logged-in account can
already open: it opens the channel link in the Discord app, reads the messages from
UI dumps and scrolls back until `--since`.

```bash
# link: long-press the channel in the app, then copy link; name: as shown, without '#'
python3 discord_adb_fetch.py https://discord.com/channels/<server>/<channel> <name> --since 2026-12-17T05:31
```

Output: `items[]` oldest first with `id, author, bot, created_at, text, reply_to,
images`, plus `gaps` (neighbouring screens without a common message, so something may
be missing) and `complete` (`false` when `--limit` or the screen budget cut off older
messages). `--since` is inclusive because the app shows minutes only; drop the ids you
already have.

- **Read-only, one channel.** The only input is a vertical scroll: no taps, no
  typing. Every screen is read only if the channel's title is above the list, so
  direct messages and other channels are never parsed.
- **Side effects.** Opening a channel marks it as read for the account. The app is
  closed before a run (it then opens at the newest messages) and after it.
- **Same device handling** as the X backend: screen lease, busy skip, wake/sleep and
  giving the screen back, with the `X_ADB_*` device settings above.
- **Limits.** The app must be in Korean (times are parsed from its labels; anything
  else fails with an error rather than reporting nothing new). `id` is a hash, not
  Discord's message id. Join and boost notices are skipped, images are only counted.
  About 30 seconds when nothing is new, plus about 4 per screen of older messages.
- **Account risk.** Discord's terms restrict automated use of user accounts; read
  rarely, and only with an account you can afford to lose.

## Configuration

| Env Var | Purpose | Default |
|---|---|---|
| `TWITTER_BEARER_TOKEN` | X API v2 auth (`X_BACKEND=api` only) | unset; provide explicitly for API runs |
| `SEARXNG_BASE_URL` | SearXNG instance | unset; provide an operator-approved endpoint for live runs (unset → the `searxng` source is skipped with a warning) |
| `SEARXNG_CA_FILE` | Extra CA bundle (PEM) for a privately signed SearXNG/feed host; added to the system store, TLS verification stays on | unset |
| `COMMUNITY_SCANNER_UA` | User-Agent prefix | `community-scanner-*` |

## Dependencies

Python 3.9+ standard library only. No pip installs required.

## CI scope

- `.github/workflows/baseline-ci.yml` runs Python compile checks, import smoke checks, CLI `--help` smoke checks, Markdown/relative-link validation, and a conservative secret-pattern scan.
- CI intentionally does not call Reddit, DC Inside, GitHub, HN, YouTube, SearXNG, X/Twitter, Discord, or RSS endpoints, and never invokes `adb` (the X and Reddit ADB backends are covered by offline parser, protocol, normalization and dispatch tests; the Discord app backend by offline screen-parsing and scrolling tests).
- Live scanner runs remain manual/scheduled operations and should use explicit credentials/environment outside CI.

## License

MIT. See [LICENSE](LICENSE).

## Public source visibility boundary

This repository is being prepared for possible public source visibility. A
public repository setting would be source-only: it would not approve release or
tag creation, package/image publication, production deploy/restart/reload,
database mutation, provider or Telegram sends, credential movement, history
rewrite, or any other live operation.

Runtime credentials and private operational data must stay outside the
repository. Example configuration must use placeholders only.

### Aggregate CLI result status

Collectors are resolved beside `community_aggregate.py`, both in a fresh clone and in the existing `workspace/scripts` layout. JSON includes `successful_sources` and per-source `errors`. The CLI exits 1 when every requested source raises a collection error, while still printing the result and diagnostics. A successful empty result, filtered-out results, or partial source failure exits 0. Collector warnings remain in `errors` and do not by themselves fail a successful call.

Offline regression checks: `python3 -m unittest discover -s tests -v`. Fixtures run sibling collectors in temporary directories.
