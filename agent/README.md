# CrossMarket Agent

The agent is the bridge between a Farming Simulator 25 server running the
CrossMarket mod and the CrossMarket VPS. It is a single Python file with no
third-party dependencies (Python 3.9+, standard library only).

```
+---------------------+        +-------------------+        +------------------+
|  FS25 server + mod  |        |   agent.py        |        |   CrossMarket    |
|                     |        |                   |        |   VPS (HTTPS)    |
|  mod_dir/           |  XML   |  reads outbox,    |  JSON  |                  |
|   outbox.xml  +----+------->|  posts events,    +------->|  /v1/register    |
|   inbox.xml    +<---------+|  orders, acks;    |        |  /v1/heartbeat   |
|   market.xml        |        |  heartbeats;      |<-------|  /v1/events      |
|                     |        |  writes inbox,    |        |  /v1/orders      |
+---------------------+        |  market, state    |        |  /v1/acks        |                               |  /v1/market      |
                               +-------------------+        +------------------+
```

The mod writes `outbox.xml` (player actions: exports, pickups, orders,
price reports, command acks). The agent forwards everything to the VPS and
writes back:

* `inbox.xml`  — server status, commands to execute (money debits/credits),
  results of each operation, and command acknowledgements;
* `market.xml` — a read-only snapshot of the shared market (crops, lots,
  pickups), rewritten only when the content actually changes;
* `agent_state.json` — credentials, known commands and results, so a restart
  never registers twice or loses pending work;
* `agent.log` — rotating log (1 MB x 3 backups), echoed to stdout.

## Configuration

Copy `config.ini.example` to `config.ini` next to the agent and edit it.

| Key                    | Required | Default          | Meaning |
|------------------------|----------|------------------|---------|
| `vps_url`              | yes      |                  | Base URL of the VPS (`http://` or `https://`). |
| `mod_dir`              | yes      |                  | Folder with `outbox.xml`/`inbox.xml`/`market.xml`. `%VAR%` is expanded. |
| `invite`               | first run only |            | Invite code from the admin. |
| `server_name`          | no       | `FS25 server`    | Name shown in the market. |
| `poll_seconds`         | no       | `2`              | Outbox poll interval. |
| `heartbeat_seconds`    | no       | `5`              | Heartbeat interval. |
| `market_seconds`       | no       | `5`              | market.xml refresh interval. |
| `game_timeout_seconds` | no       | `30`             | Outbox inactivity before the game is considered closed. |
| `ca_file`              | no       |                  | Custom CA bundle for https. |
| `insecure`             | no       | `false`          | Skip TLS verification (testing only). |
| `launch_command`       | no       |                  | Command that starts the game server; the agent exits with it. |

Command line: `--config <path>` (default `config.ini` next to the agent),
`--launch "<cmd>"` (overrides `launch_command`), `-v` (debug log level).

Exit codes: `0` normal shutdown (Ctrl+C included), `2` configuration error.

## Running

```
python agent.py                       # uses config.ini next to the script
python agent.py --config C:\cfg.ini
CrossMarketAgent.exe --launch "C:\FS25\FarmingSim25.exe"
```

When the game is closed (outbox.xml missing or older than
`game_timeout_seconds`) the agent idles: it does not send anything and does
not touch `inbox.xml`.

## Testing

The test suite drives the agent in-process against a fake VPS
(`tests/fake_vps.py`, stdlib `http.server`) on 127.0.0.1 — no real network,
no real game. It covers the twelve end-to-end scenarios from the spec
(registration, invite rejection, game not started, broken outbox,
events/orders/results, farm_unknown retry, rate limits, command/ack cycle,
market.xml, restart, unreachable VPS, revoked key).

From the `agent/` directory:

```
python -m unittest discover -v
```

Without Python on the host (Docker):

```
docker run --rm -v <path-to-FCM>:/w -w /w/agent python:3.12-slim ^
  sh -c "python -m unittest discover -v"
```

## Building the executable

`build.bat` runs PyInstaller (one file, console) and produces
`dist\CrossMarketAgent.exe`:

```
pip install pyinstaller
build.bat
```

Alternatively, build without installing Python locally: the
`.github/workflows/build-agent.yml` workflow builds the same exe on a
Windows GitHub runner — open the Actions tab, run *build-agent*, and
download the `CrossMarketAgent` artifact from the finished run.

## Security notes

* The API key is issued as `server_id.secret` and is stored **in plaintext**
  in `agent_state.json` next to the agent. Treat that file (and `config.ini`
  with the invite code) as sensitive: restrict access to the folder.
* Use `https` in production; `insecure = true` disables certificate
  verification and is meant for local testing only.
* The agent only talks to the configured `vps_url`; it never forwards
  credentials anywhere else.