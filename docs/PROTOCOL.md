# CrossMarket protocol reference

This document describes the wire formats of CrossMarket: the file protocol
between the in-game Lua mod and the Python agent, and the HTTPS API between
the agent and the VPS. All numbers are integers (money in cents, goods in
litres or pieces); all strings are UTF-8.

## 1. File protocol (mod <-> agent)

### 1.1 Exchange directory

```
<game profile>/modSettings/FS25_CrossMarket/
```

Windows example:
`%USERPROFILE%\Documents\My Games\FarmingSimulator2025\modSettings\FS25_CrossMarket`

| File | Written by | Contents |
|---|---|---|
| `outbox.xml` | mod | Game state, farms, events, command acks |
| `inbox.xml` | agent | Server status, commands, event results, confirmed acks |
| `market.xml` | agent | Catalog, lots, pickup cells |
| `crossMarket.xml` (inside the save folder) | mod | The mod's own state (see mod README) |

### 1.2 Protocol rules

1. Everything is idempotent: every event carries an `opId`, every command an
   `id`. Replaying any element is safe.
2. Each file is rewritten as a whole. A reader that cannot parse a file
   (because it is being written at that moment) skips the tick and reads
   again. The agent writes atomically (temp file, then replace). The mod
   cannot replace files, so it writes directly.
3. An element stays in the file until the other side confirms receipt.
   A crash of any side loses nothing.
4. All numbers are decimal integers; money is always in cents.
5. If `outbox.xml` is older than `game_timeout_seconds` (default 30 s), the
   game is not running: the agent sends no heartbeat, which is how an
   offline farm appears offline.

### 1.3 `outbox.xml` (written by the mod)

The mod rewrites the file every 5 seconds and immediately after data changes.

```xml
<outbox version="1" saveUid="9f3c..." tier="easy" opCounter="42"
        gameVersion="1.5.0" modVersion="0.1.0" writtenAt="2026-12-09T18:30:00">
  <farms><farm id="1" name="Green Valley" exports="wheat,barley"/></farms>
  <events>
    <event opId="9f3c1a2b-17-04ff" type="export" farmId="1" sku="wheat" qty="5000" priceC="42" lotId="0"/>
    <event opId="..." type="order" farmId="1" sku="" qty="500" priceC="0" lotId="12"/>
    <event opId="..." type="pickup" farmId="1" sku="wheat" qty="2000" priceC="0" lotId="0"/>
    <event opId="..." type="cancel_lot" farmId="1" sku="" qty="0" priceC="0" lotId="0"/>
    <event opId="..." type="prices" farmId="0" sku="" qty="0" priceC="0" lotId="0">
      <price sku="wheat" priceC="47"/>
    </event>
  </events>
  <acks><ack commandId="7" ok="true" reason=""/></acks>
</outbox>
```

`opId` is built as the first 8 characters of `saveUid`, a counter and 4
random hex characters. Significant fields per event type:

| type | Significant fields | Where the agent sends it |
|---|---|---|
| `export` | `farmId`, `sku`, `qty`, `priceC` | `POST /v1/events` |
| `pickup` | `farmId`, `sku`, `qty` | `POST /v1/events` |
| `cancel_lot` | `farmId`, `lotId` | `POST /v1/events` |
| `prices` | nested `<price sku priceC>` items | `POST /v1/events` |
| `order` | `farmId`, `lotId`, `qty` | `POST /v1/orders` |

Unused numeric fields are written as zeros; the agent must not forward them
(otherwise VPS body validation would reject the whole batch).

### 1.4 `inbox.xml` (written by the agent)

```xml
<inbox version="1" status="active" reason="">
  <commands>
    <command id="7" type="debit" farmId="1" amountC="84000" orderId="5" lotId="" memo="order 5"/>
  </commands>
  <results>
    <result opId="..." ok="true" lotId="12"/>
    <result opId="..." ok="false" error="price_out_of_corridor" returnedToPickup="1000"/>
    <result opId="..." ok="true" orderId="5"/>
  </results>
  <ackConfirmed><ack commandId="7"/></ackConfirmed>
</inbox>
```

`status` values: `unregistered`, `pending`, `active`, `suspended`,
`unauthorized` (VPS statuses plus the agent's local states). Empty result
attributes are omitted. Result field mapping: `ok`, `error`, `lot_id` ->
`lotId`, `order_id` -> `orderId`, `pending_fee_c` -> `pendingFeeC`,
`returned_to_pickup` -> `returnedToPickup`.

### 1.5 `market.xml` (written by the agent)

```xml
<market tier="easy" feeBps="500" placementFeeBps="0" writtenAt="2026-12-09T18:30:05-3">
  <catalog>
    <crop sku="wheat" unit="L" minLot="500" minBuy="100" minPriceC="34" maxPriceC="46" indexPriceC="40"/>
  </catalog>
  <lots><lot id="12" sku="wheat" priceC="42" qty="1500" farm="Green Valley" online="true"/></lots>
  <pickups><pickup farmId="1" sku="wheat" qty="2000"/></pickups>
</market>
```

Data comes 1:1 from `GET /v1/market` (`lot_id` -> `id`, `qty_available` ->
`qty`, `seller_farm` -> `farm`, `seller_online` -> `online`, `game_farm_id`
-> `farmId`). `writtenAt` must change on every content change; format
`YYYY-MM-DDTHH:MM:SS-N` where N is a per-write counter. The agent rewrites
the file only when the data hash changed. A missing index price is written
empty.

### 1.6 Cleanup (what may be forgotten)

- A `result` entry is deleted from the agent state once the mod stops
  listing that `opId` in `outbox.xml`.
- A `command` entry is deleted once the VPS accepted its ack (it moves to
  `ackConfirmed`).
- An `ackConfirmed` entry is deleted once the mod stops listing that ack in
  `outbox.xml`.

The agent persists these lists on disk (`agent_state.json`); a restart
loses nothing.

### 1.7 Agent rules for VPS responses

- Transient errors (`server_not_active`, `too_many_requests`, `invalid_key`,
  `missing_key`, `farm_unknown`, any 5xx and network failures): no result
  entry is created, the operation is retried later. For `farm_unknown` (the
  farm appeared in the game moments ago) the agent performs an immediate
  out-of-band heartbeat and retries the event, so the player never loses
  already-delivered goods.
- Local validation: an event the VPS would certainly reject (zero quantity
  and similar) gets result `ok=false, error=invalid_event` so the mod does
  not wait forever. Same for a 422 on a single event. If a batch of events
  returns 422, the agent retries the events one by one.
- Orders: HTTP 200 produces a result with `orderId`. Transient errors
  (`farm_unknown`, `server_not_active`, 5xx, ...) follow the first rule: no
  result is created and the order is retried later. Any final rejection
  (404 `lot_not_found`, 409, 403 `tier_mismatch`, 422) produces `ok=false`
  with the error code (422 maps to `invalid_order`, unknown codes to
  `http_<status>`).
- 401: the key was rejected (server archived or wrong key). The agent sets
  status `unauthorized` and pauses 60 seconds. 429: pause 30 seconds.
  Network unavailability never loses data; the agent keeps retrying.

## 2. VPS API (agent <-> server)

### 2.1 General rules

- JSON, UTF-8. Every agent request except registration and `/health`
  carries `Authorization: Bearer <server_id>.<secret>`.
- An error always looks like:

  ```json
  {"ok": false, "error": "<code>", "detail": "<text or empty>"}
  ```

  with the matching HTTP status. Body validation errors (FastAPI) arrive as
  422 with a list in `detail`. `op_id` strings: 1..64 characters.

### 2.2 Agent endpoints

| Method and path | Request body | Success response (200) |
|---|---|---|
| `POST /v1/register` (no key) | `invite`, `name` (1..60), `tier` (`easy`/`normal`/`hard`), `save_uid` (1..64), `game_version`, `mod_version` | `server_id`, `key`, `status: pending` |
| `POST /v1/heartbeat` | `tier`, `save_uid`, `op_counter` (>=0), `game_version`, `mod_version`, `farms` (max 500, each with `name` (1..60) and up to 20 `exports` skus, each sku <=100 chars) | `status`, `reason`, `commands`, `server_time` |
| `POST /v1/events` | `events` (max 100): `op_id`, `type` (`export`, `cancel_lot`, `pickup`, `prices`), `game_farm_id`, `sku`, `qty` (>0), `price_c` (>0), `lot_id`, `prices: [{sku, price_c}]` (max 50) | `results`: one entry per event |
| `POST /v1/orders` | `op_id`, `game_farm_id`, `lot_id`, `qty` (>0) | `ok`, `order_id`, `total_c`, `fee_c`, `expires_at` |
| `GET /v1/orders/{id}` | — | `id`, `status`, `reason`, `lot_id`, `sku`, `qty`, `total_c`, `fee_c`, `expires_at` (own server's orders only) |
| `POST /v1/acks` | `acks` (max 200): `command_id`, `ok`, `reason` | `results`: `command_id`, `result` (`ok`, `duplicate`, `unknown_command`, `error` when one ack could not be processed) |
| `GET /v1/market` | — | `tier`, `lots`, `pickups`, `catalog`, `fee_bps`, `placement_fee_bps` |
| `GET /health` | — | `ok: true` |

**Heartbeat.** While `pending`, the response contains an empty command list,
the farm list is ignored, and only the contact time and versions update.
While `active`, farms are created or renamed and commands are delivered.
While `suspended` there are no commands and `reason` carries the cause. A
command in the response: `command_id`, `type` (`debit`/`credit`),
`game_farm_id`, `amount_c`, `order_id` or null, `lot_id` or null, `memo`,
`attempt`.

**Event result** (one `results` entry per event, and exactly one: a failing
event is rolled back on its own and recorded as an error entry, so one bad
event never aborts the rest of the batch): `op_id`, `ok`, on failure
`error` (and sometimes `detail`); for `export` additionally `lot_id` and
`pending_fee_c`; `returned_to_pickup` for rejected exports; `left` for
`pickup`; `accepted` for `prices`; `duplicate: true` on a replay (other
fields as in the first answer).

**Market** (`GET /v1/market`) requires status `active`, otherwise 403.
`lots`: active lots with `qty_available > 0` of the caller's tier whose
seller server is active; fields `lot_id`, `sku`, `price_c`, `qty_available`,
`seller_farm`, `seller_server`, `seller_online`. `pickups`: this server's
farm cells with `qty > 0` (`game_farm_id`, `sku`, `qty`). `catalog`: `sku`,
`name`, `unit`, `min_lot`, `min_buy`, `ref_price_c`, `corridor_pct`,
`min_price_c`, `max_price_c` (the effective corridor), `index_price_c` or
null, `index_deals`.

**Permissions.** Events and orders are allowed only for `active` servers
(otherwise 403 `server_not_active` with the status in `detail`). Acks are
accepted from any authenticated server, including `suspended`, so started
money operations can always be finished.

### 2.3 Admin API

Header `X-Admin-Token: <ADMIN_TOKEN>`, otherwise 401 `admin_unauthorized`.

| Method and path | Purpose |
|---|---|
| `POST /admin/invites` `{note}` | Create an invite. Response: `code` (shown once), `expires_in_s` |
| `GET /admin/servers` | Server list: `id`, `name`, `tier`, `status`, `suspend_reason`, `last_heartbeat`, `created_at`, `online`, `farms`, `active_lots` |
| `POST /admin/servers/{id}/approve` `{tier?}` | `pending` becomes `active`; tier may be changed. Otherwise 409 `not_pending` |
| `POST /admin/servers/{id}/resume` | `suspended` becomes `active` (accepts reported `save_uid`/`op_counter`). 404 `server_not_found`, 409 `not_suspended`, 409 `tier_change_requires_new_server` |
| `GET`/`POST /admin/settings` | Read and partially change runtime settings. 422 `unknown_setting`, `setting_out_of_range` |
| `POST /admin/prices` `{sku, tier, ref_price_c, corridor_pct}` | Change base price and corridor. 404 `price_not_found`, 422 `bad_price` |
| `GET /admin/price_reports` | In-game prices reported by mods: `sku`, `tier`, `price_c` (median across servers), `n` |
| `POST /admin/sweep` `{shift_seconds}` | Run the background processing. Response: `orders_expired`, `lots_expired`, `servers_inactive`, `servers_archived`, `credits_compensated`. Non-zero `shift_seconds` only with `TEST_MODE` |
| `GET /admin/audit` | Audit result: ledger sums, escrow balance, lot counters vs orders, plus the reconciliation counters `failed_credit_commands`, `unacked_debit_commands` (debits expired without an ack — see section 3) and `unacked_credit_commands` (credits delivered but never acked, on live or archived servers — see section 3) |
| `POST /admin/_test/age_server` `{server_id, seconds}` | TEST_MODE only: age a heartbeat |
| `POST /admin/_test/reset_limits` | TEST_MODE only: reset rate limiters |

With `TEST_MODE=0`, test calls return 403 `test_mode_off`, and `/docs` and
`/openapi.json` are disabled.

### 2.4 Rate limits

Sliding windows in the process memory (the app runs as a single process):

- registration: 30 requests per hour per IP (`RATE_REGISTER_PER_HOUR`);
- wrong keys: 30 per minute per IP (`RATE_AUTHFAIL_PER_MIN`), after which
  every request from that IP gets 429;
- per-server requests: 600 per minute per key (`RATE_SERVER_PER_MIN`);
- failed admin logins: 8 per 15 minutes per IP (`RATE_LOGIN_FAILS_PER_15MIN`);
- public market page (`/`): 120 requests per minute per IP
  (`RATE_MARKET_PER_MIN`), overlimit renders the error page with 429.

Overlimit response: 429 `too_many_requests` (for the admin login, a page
with a message). The client IP is taken from proxy headers only when the
proxy is trusted (`FORWARDED_ALLOW_IPS`).

### 2.5 Security headers

On every page except `/docs`:
`Content-Security-Policy: default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'`,
`X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`.

## 3. Money flow in brief

1. Every money movement is a **command** (`debit`/`credit`) delivered in a
   heartbeat response. A command is the only way to change money on a game
   server. The mod applies each `command_id` exactly once and acks it.
2. Command TTL: an order debit lives as long as the order (default 120 s);
   a placement-fee debit the same; credits (payouts, refunds) never expire.
   Acks are accepted only for commands the VPS actually delivered: status
   `sent`, or `expired` once the sweep's ack timeout has passed (such
   commands still accept a late ack). Acks for commands in any other status
   (`pending`, `cancelled`, or already `acked`/`failed`) are rejected as
   `unknown_command` or `duplicate`.
3. Buyer's debit posts `farm:buyer -> escrow`; on settlement, `escrow ->
   farm:seller` (net) and `escrow -> burn` (fee). A lost ack before expiry
   releases the reservation; a late ack refunds the buyer. Unpaid credits of
   archived servers are sunk `farm -> treasury`. A credit the game refuses
   (an ok:false ack) is retried a bounded number of times: the command stays
   `sent` and is re-offered on later heartbeats; once the attempt limit is
   exhausted its ledger effect is reversed and the amount is sunk
   `farm -> treasury` as well. A credit refused that many times and never
   acked is no longer re-offered and is compensated by the sweep instead
   (counter `credits_compensated`), even if the server keeps heartbeating;
   the audit endpoint reports the failed credit commands.
4. A credit delivered the full retry budget but never acked (`ok IS NULL`)
   is no longer re-offered either, and is deliberately NOT compensated:
   the game may have applied the payout and only the ack was lost, so
   reversing it would double-spend. Such commands stay `sent` forever
   (cleanup never removes them) and the audit endpoint counts them as
   `unacked_credit_commands` for ops reconciliation. The same rule applies
   when the server is archived: a delivered-but-never-acked credit is
   neither sunk nor cancelled (the archive sweep leaves it `sent`, since
   the game may have applied it); the audit counter covers it there too.
5. A `sent` debit that expires with its order, or is cancelled when its
   server is archived, may have been applied by the game already —
   the ledger only learns of it through the ack. No money is moved for
   such losses (a blind compensation would double-spend in the common
   ack-lost case); instead each loss is written to the admin log as
   `unacked_debit` (command, order, farm, server, amount) in the same
   transaction that expires the command. The audit endpoint reports the
   unsettled remainder as `unacked_debit_commands`. Cleanup removes
   expired command rows after `cleanup_after_days`, so the counter only
   reflects the recent window; the admin log entries are the durable record.
6. Every ledger transaction sums to zero; the audit endpoint verifies the
   invariants.
