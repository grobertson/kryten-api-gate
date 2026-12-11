# Changelog


## [Unreleased]

## [0.12.0] - 2026-12-11

- Add separately scoped signed-context library checkout bridge to Webqueue NATS; forward exact-price spending and payment status.

- Add opt-in CyTube private-message OTP authentication and signed 720-hour
  Console sessions. Console callers receive typed live-rank authorization on
  ordinary protected routes, with lifecycle denial, configured personality
  bot/scope restrictions, and offline/unavailable/revoked SSE termination.
- Add bounded OTP challenge/session stores, keyed OTP digests, atomic replay
  and attempt protection, user/IP/global throttles, logout/restart revocation,
  and no-store auth responses.
- Add exact trusted-proxy validation shared by Console client-IP checks and
  uvicorn `forwarded_allow_ips`; the zcoinbank bridge uses
  `10.89.20.0/24`, never wildcard proxy trust.
- Add API-key-protected `/api/v1/state/live-user/{username}` for fresh,
  fail-closed Webqueue authorization reads.
- Preserve legacy direct playlist-add responses while accepting the current
  nested Robot command envelope.
- Add opt-in version-1 Console capability metadata and a locked, host-network
  DNS-SD advertiser companion that publishes only after a verified HTTPS probe
  and withdraws on sustained failure or shutdown.
- Add typed version-1 Console HTTP DTO/status fixtures, the
  `console-api-minus-lifecycle` route policy, and strict Webqueue live-user
  response shapes. Existing static API-key authentication is unchanged.
- Add evidence-scoped recent and complete response prompt routes, with explicit bot-to-LLM subject bindings.
- Add evidence-scoped redacted settings inspection and edit-scoped preview,
  update, and source-reload routes for mapped Kryten-LLM services.
- Add edit-scoped source-config preview/save routes with file fingerprinting
  and explicit restart requirements.
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.11.0] - 2026-11-24

### Added

- Added scoped relationship history, memory lifecycle operations, and erasure receipts through signed service commands.

## [0.10.0] - 2026-11-24

### Added

- Added room- and bot-scoped reply evidence protected by a separate operator permission.

## [0.9.0] - 2026-11-24

### Added

- Added bot-scoped personality discovery, state, history, preview, activation, and live streams.
- Kept operator credentials separate from legacy API keys and signed commands to the personality service.

## [0.8.4] - 2026-08-14

### Fixed

- **NATS timeout and error handling in economy routes.** All economy proxy
  endpoints now properly convert NATS timeout errors to HTTP 504 Gateway
  Timeout instead of 500 Internal Server Error. Other NATS exceptions (e.g.
  connection errors) now return HTTP 502 Bad Gateway with descriptive error
  messages and are logged for debugging.

## [0.8.3] - 2026-08-11

### Changed

- Removed `source` field from `UpdateEmoteRequest` and `EmoteImportItem`; requires `kryten-py` >= 0.17.4.

[0.8.3]: https://github.com/grobertson/kryten-api-gate/compare/v0.8.2...v0.8.3

## [0.8.2] - 2026-08-04

### Changed

- Bumped minimum `kryten-py` dependency to `>=0.17.3`.

[0.8.2]: https://github.com/grobertson/kryten-api-gate/compare/v0.8.1...v0.8.2

## [0.8.1] - 2026-07-04

### Removed

- **`/api/v1/moderation/*` endpoints** (kick, ban, mute, shadow-mute, unmute, assign-leader, banlist, unban) — superseded by the kryten-moderator integration added in 0.8.0. Removed the `moderation` route module and all associated API reference documentation.

[0.8.1]: https://github.com/grobertson/kryten-api-gate/compare/v0.8.0...v0.8.1

## [0.8.0] - 2026-07-04

### Added

- **Moderator Service integration** — 11 new endpoints that proxy to the [kryten-moderator](https://github.com/grobertson/kryten-moderator) service over NATS (`kryten.moderator.command`, 10 s timeout).
  - `GET /api/v1/channels/{channel}/moderation` — list all moderation entries (optional `filter` query param: `ban`/`smute`/`mute`)
  - `POST /api/v1/channels/{channel}/moderation` — add or replace a moderation entry (`entry.add`)
  - `GET /api/v1/channels/{channel}/moderation/{username}` — get a single entry (`entry.get`)
  - `DELETE /api/v1/channels/{channel}/moderation/{username}` — remove an entry (`entry.remove`)
  - `GET /api/v1/channels/{channel}/patterns` — list banned username patterns (`pattern.list`)
  - `POST /api/v1/channels/{channel}/patterns` — register a banned pattern (`pattern.add`)
  - `DELETE /api/v1/channels/{channel}/patterns/{pattern}` — remove a pattern (`pattern.remove`)
  - `GET /api/v1/channels/{channel}/users/recent` — list users seen within a rolling time window (`users.recent`)
  - `GET /api/v1/moderator/ping` — liveness check for kryten-moderator (`system.ping`)
  - `GET /api/v1/moderator/health` — health status of kryten-moderator (`system.health`)
  - `GET /api/v1/moderator/stats` — runtime statistics from kryten-moderator (`system.stats`)
- Error mapping: moderator timeout → `503`; moderator `success: false` errors → `400`/`404`/`500` based on the error string.

[0.8.0]: https://github.com/grobertson/kryten-api-gate/compare/v0.7.0...v0.8.0

## [0.7.0] - 2026-06-22

### Added

- **`GET /economy/race`** — Proxies the new economy `race.state` command. Returns a live race snapshot for the gate's channel (`{"active": bool, "frame": {...}|None}`) so a web spectator view can animate the race — phase, every racer's position/progress/odds, the betting countdown, a per-colour bet summary, and the winner/payouts once it finishes. Read-only and safe to poll; economy failures surface as HTTP 502.

[0.7.0]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.7.0

## [0.6.0] - 2026-06-19

### Added

- **`POST /economy/vanity/shoutout`** — Purchase a shoutout; the bot posts the user's message to public chat (proxies the new economy `vanity.shoutout` command). Enforces the economy's per-user cooldown and max length, surfacing cooldown/funding errors as HTTP 502.

[0.6.0]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.6.0

## [0.5.0] - 2026-06-14

### Added

- **`GET /economy/account/{username}`** — Proxies the new economy `account.summary` command. Returns a full user-facing snapshot (balance, lifetime earned, current rank with level/tier count, next-rank progress, active perks, spend discount, currency name/symbol, and editable vanity items with costs) so clients can render a complete progression panel in one request.
- **`POST /economy/vanity/greeting`** — Purchase/update a user's custom greeting (proxies `vanity.set_greeting`).
- **`POST /economy/vanity/color`** — Purchase/update a user's custom chat color from any 6-digit hex (proxies `vanity.set_color`).
- **API_REFERENCE economy section** — Documented the balance, transactions, account, and vanity endpoints (previously undocumented).

[0.5.0]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.5.0

## [0.4.1] - 2026-06-04

### Changed

- **`/playlist/add` surfaces CyTube `queueFail` as HTTP 422** — When the Robot reports that CyTube rejected the media (e.g. a bad/302 manifest URL), the response now carries a structured `queue_fail` payload. The route returns HTTP 422 Unprocessable Entity with the rejection reason so callers can distinguish a media rejection (refund + notify) from an internal failure (HTTP 500)

[0.4.1]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.4.1

## [0.4.0] - 2026-06-04

### Fixed

- **`/playlist/add` response unwrapping** — Robot wraps handler results in an outer `{service, command, success, data}` envelope; the route was checking the outer `success` (correct) but returning `result.get("uid")` (always `None`) instead of `result["data"]["uid"]`. Also added inner `data.success` check so a CyTube-level failure (e.g. not connected) is surfaced as HTTP 500 rather than silently returning `uid: null`
- **`TimeoutError` handling on `/playlist/add`** — If the Robot NATS subject times out, the unhandled `TimeoutError` now becomes HTTP 504 instead of an unhandled exception
- **502 vs 500 status codes** — When the Robot sends back `{success: false}` (exception in handler — e.g. sender not initialised), the route now returns HTTP 502 Bad Gateway instead of 500, distinguishing a downstream failure from an internal server error

[0.4.0]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.4.0

## [0.3.9] - 2026-06-02

### Fixed

- **anyio threadpool crash** — Dependency injection functions were synchronous (`def`) while the app ran under `anyio`. Converted `get_config` and `get_client` to `async def` to avoid the broken `anyio._backends` threadpool path

[0.3.9]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.3.9

## [0.3.8] - 2026-06-02

### Fixed

- **`get_client` AttributeError → HTTP 503** — `AttributeError` raised when building the NATS client (e.g. missing config field) is now caught and converted to a `503 Service Unavailable` response for easier diagnostics

[0.3.8]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.3.8

## [0.3.7] - 2026-06-02

### Fixed

- **NATS KV errors in state routes** — `/state/playlist` and `/state/now-playing` routes now catch NATS KV `NotFoundError` and other exceptions and return empty/default responses instead of raising HTTP 500

[0.3.7]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.3.7

## [0.3.6] - 2026-05-30

### Added

- **Economy proxy routes** — `/economy/*` endpoints proxied through to kryten-economy via NATS; includes `queue-preview`, `queue-spend`, `queue-refund`, and balance/history queries
- **`add_media` UID passthrough** — `uid` field now forwarded in add-media requests
- **`move_media` type flexibility** — Accepts both `int` and `str` for media position arguments

### Fixed

- **`get_user` offline guard** — Returns a safe default response when the NATS user-lookup subject is unreachable, rather than raising an unhandled exception

[0.3.6]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.3.6

## [0.3.5] - 2026-05-10

### Changed

- **Version from package metadata** — `importlib.metadata.version("kryten-api-gate")` replaces hardcoded `"0.1.0"` string in the `/version` route

[0.3.5]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.3.5

## [0.3.4] - 2026-05-08

### Changed

- **kryten-py ≥0.16.0 required** — Uses KV-based reads for MOTD, CSS, and JS (replaces older subject-based reads)

[0.3.4]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.3.4

## [0.3.3] - 2026-05-07

### Added

- **Live `currentTime`/`paused` via NATS subscription cache** — Background NATS subscription keeps a real-time cache of player state; `/state/now-playing` reads from the cache instead of issuing a blocking NATS request on every poll

[0.3.3]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.3.3

## [0.3.2] - 2026-05-05

### Added

- **CORS middleware** — Cross-origin requests permitted for browser clients
- **cytube.js queue button script** — Client-side script injected via the `/cytube.js` route to add a "Queue" button to CyTube media entries

### Fixed

- **`add_media` response** — Returns structured `{success, error}` instead of raw NATS reply; requires kryten-py ≥0.15.1

[0.3.2]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.3.2

## [0.3.1] - 2026-05-05

### Changed

- **API reference docs** — `API_REFERENCE.md` updated to document all synchronous endpoints and response shapes

[0.3.1]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.3.1

## [0.3.0] - 2026-05-05

### Changed

- **Real data from read endpoints** — `/banlist`, `/ranks`, `/log`, and `/catalog/search` now return actual data from NATS rather than stub responses

[0.3.0]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.3.0

## [0.2.0] - 2026-05-01

### Added

- Initial public release: FastAPI app with NATS-backed proxy routes for Kryten-Robot, hatchling build, README

[0.2.0]: https://github.com/grobertson/kryten-api-gate/releases/tag/v0.2.0
