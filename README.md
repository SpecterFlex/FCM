# CrossMarket (FCM)

A cross-server market for **Farming Simulator 25**. Several independent game
servers (each with its own save) share one market: a farm on server A lists
grain at an export point, a farm on server B sees the lot in its in-game
market window and buys it. Goods are not physically moved between servers —
the seller's quantity is taken at an export point on server A, and the buyer
receives the same quantity at an import point on server B. Money is applied
in-game by the mod: debited from the buyer, credited to the seller.

Example: server A grows only wheat, server B only potatoes. The Ivanov farm
(A) delivers 5000 l of wheat at 0.42/l. The Petrov farm (B) buys 2000 l.
Petrov is charged 840.00, Ivanov receives 798.00 (a 5% commission is burned),
and Petrov picks up 2000 l of wheat at his import point.

## How it works

```
Game A (Lua mod) <-XML-> Agent A --HTTPS--> VPS: API + Postgres + web <-HTTPS-- Agent B <-XML-> Game B (Lua mod)
```

| Component | Where it runs | Responsibilities |
|---|---|---|
| **Mod** (`mod/`) | In-game, Lua | Export/import points, goods handover, money debits/credits, market window, console commands, file exchange with the agent. No network access (the Lua sandbox forbids it). |
| **Agent** (`agent/`) | Next to the game server, standalone Go exe (no runtime) | Moves data between the mod's XML files and the VPS API, registration, key storage, retries, optional game launch. No business logic. |
| **VPS** (`vps/`) | Docker: FastAPI app + Postgres 16 + optional Caddy | All business logic, database, public web page, admin UI, background sweep. |

Core principles: the game servers decide nothing (the VPS validates every
price, balance and limit); money is integer cents and goods are integer
units; nothing is created or destroyed except explicit sinks (commission,
placement fee) and archived-server treasuries; every operation is idempotent
(`op_id` / `command_id`); any side can crash and recover from disk state;
tier isolation (easy/normal/hard) is enforced by the database itself.

The seller's goods sit in VPS escrow from the moment a lot is listed, so a
purchase never depends on the seller being online.

## Repository layout

```
docker-compose.yml, .env.example, README.md
caddy/Caddyfile
docs/PROTOCOL.md                  # file protocol + API wire format
vps/
  Dockerfile, requirements.txt, alembic.ini
  migrations/                     # Alembic + raw SQL (0001, 0002)
  app/                            # FastAPI app, logic, web UI, templates
  sim/                            # end-to-end acceptance simulator
agent/                            # Go agent + end-to-end tests
mod/FS25_CrossMarket/             # FS25 Lua mod
```

## Quick start (VPS)

Requirements: Docker with the Compose plugin.

1. Copy the environment file and fill in secrets:

   ```
   copy .env.example .env        (Windows)   /   cp .env.example .env   (Linux)
   ```

   Set `ADMIN_TOKEN` (long random string, admin HTTP API) and
   `ADMIN_PASSWORD` (web admin login). For running the acceptance simulator,
   also set `TEST_MODE=1` in `.env` (revert to `0` for production).

2. Start the stack:

   ```
   docker compose up -d --build
   ```

   The app runs migrations automatically on start and listens on port 8000
   (`APP_BIND` to change the published address).

3. Open the public market page: `http://localhost:8000/` (tier tabs via
   `?tier=easy|normal|hard`). The admin UI is at `http://localhost:8000/ui/login`.

4. Create an invite in the admin UI (or `POST /admin/invites` with the
   `X-Admin-Token` header). An invite code is shown once and lives 24 hours.

5. Approve the server after its agent registers (see below). Until then the
   server stays in `pending` and only heartbeats are allowed.

## Agent setup (per game server)

1. Copy the standalone `CrossMarketAgent.exe` (built from `agent/` with Go —
   see `agent/README.md`) to the machine hosting the game server. No Python
   or other runtime is required.
2. Edit `config.ini` (start from `config.ini.example`):

   | Key | Meaning |
   |---|---|
   | `vps_url` | VPS address, `http://` or `https://` |
   | `mod_dir` | Exchange directory: `<profile>\modSettings\FS25_CrossMarket` |
   | `invite` | Invite code (needed only on first run) |
   | `server_name` | Server name shown to the admin |
   | `poll_seconds`, `heartbeat_seconds`, `market_seconds` | Loop intervals (2/5/5) |
   | `game_timeout_seconds` | Outbox staleness after which the game counts as stopped (30) |
   | `ca_file`, `insecure` | TLS options (internal Caddy CA / local testing) |
   | `launch_command` | Optional command that starts the game server |

3. Run `CrossMarketAgent.exe`. On first run it registers with the invite, stores
   the returned `server_id` + key in `agent_state.json` (plaintext — keep the
   file private) and waits for admin approval. The agent connects outbound
   only; no ports need to be opened on the game host.

## Mod setup

Copy `mod/FS25_CrossMarket` into
`Documents\My Games\FarmingSimulator2025\mods\` and enable it on the server.
The mod exchanges data only through files in
`<profile>\modSettings\FS25_CrossMarket\` (`outbox.xml`, `inbox.xml`,
`market.xml`) plus its own state `crossMarket.xml` inside the save folder.
See `mod/README.md` for the console command reference (`cmSell`, `cmBuy`,
`cmTransfer`, …) and the Ctrl+M hotkey. Player messages are bilingual
(Russian + English, following the game language).

## Testing

**Simulator** (black-box end-to-end checks of the whole stack: registration,
partial purchases, races, expiry/refund flows, tier isolation, corridors,
inactivity sweeps, placement fees, price index, web UI, rate limits, audit):

```
docker compose --profile test run --rm sim
```

Exits 0 when all check groups pass, 1 otherwise. Requires `TEST_MODE=1` on
the app (set it in `.env` and recreate the app container).

**Agent tests** (end-to-end scenarios and hardening checks against a fake
VPS, Go stdlib only, Go 1.22+ required):

```
cd agent
go test -v ./...
```

## HTTPS with Caddy

```
docker compose --profile https up -d
```

- LAN by IP: set `SITE_ADDRESS=<machine IP>`, `CADDY_TLS=internal`,
  `APP_BIND=127.0.0.1`, `FORWARDED_ALLOW_IPS=*`. Agents need the Caddy root
  certificate: `docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt .`
  and point `ca_file` at it.
- Public domain: `SITE_ADDRESS=<domain>`, `CADDY_TLS=<email>` (Let's Encrypt).
- With Caddy in front, keep port 8000 closed to the outside network.

## Operations notes

- Production: `TEST_MODE=0`, long random `ADMIN_TOKEN`, separate
  `ADMIN_PASSWORD`, port 8000 firewalled when Caddy is used.
- Back up the database with scheduled `pg_dump`. Migrations run on app start;
  update by stopping the app, taking a backup, rebuilding the image.
- Runtime settings (commission, placement fee, price index window) live in
  the database and are edited from the admin UI or `POST /admin/settings`.
- The background sweep (every 60 s) expires orders, cancels unpaid lots,
  deactivates servers after 7 days of silence, archives them after 30 days
  (unpaid credits are sunk to the treasury) and purges records older than
  90 days. The ledger is kept forever.

## Known limitations (version 1)

- Bulk crops in litres only; hay/straw bales are reserved in the catalog but
  not tradeable in the mod yet.
- Export/import points are virtual (coordinates + radius); no buildings.
- A farm's `exports` specialization is frozen at first report.
- Rate limiters live in one process's memory; one agent per server.
- The server key is stored in plaintext in `agent_state.json`.
- Base prices ship as placeholders until the admin replaces them.
- Mod engine calls are marked `VERIFY` in code and need a pass on a real
  FS25 install (see `mod/README.md`).

## Documentation

- `docs/PROTOCOL.md` — the mod/agent file protocol and the VPS API wire
  format (XML examples, endpoint tables, error envelope, rate limits).
- `vps/sim/run.py` — executable specification of the acceptance scenarios.