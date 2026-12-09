# FS25 CrossMarket

Crop exchange between players through a VPS server (Farming Simulator 25 mod).
Server-side game logic, file-based exchange contract with the VPS agent, client
snapshot sync, console commands for every action, and one market window (Ctrl+M).

## Files (load order, spec 11.1)

| File | Role |
|---|---|
| `modDesc.xml` | Descriptor: multiplayer, action `CM_OPEN_MARKET` (Ctrl+M), script list |
| `scripts/CMConfig.lua` | Constants, SKU list, bilingual message table keys |
| `scripts/CMUtil.lua` | XML parse/serialize, file I/O, money/number formatting, RU+EN messages |
| `scripts/CMGame.lua` | Engine adapter (all engine access lives here, pcall'd) |
| `scripts/CMState.lua` | Mod state + `crossMarket.xml` in the savegame folder (spec 11.3) |
| `CMBridge.lua` | `outbox.xml` / `inbox.xml` / `market.xml` exchange (spec 9) |
| `scripts/CMController.lua` | Server logic: slots, transfers, orders, money, results |
| `scripts/CMNet.lua` | Client cache + snapshot broadcast + request dispatch (spec 11.7) |
| `scripts/CMMarketDialog.lua` | Market window handlers (spec 11.9) |
| `scripts/CMMain.lua` | Lifecycle, hooks, console commands, hotkey (spec 11.6) |
| `gui/CMMarketDialog.xml` | Window layout |

No `icon.png` is shipped: the repo layout in spec 13.1 does not include one.

## Exchange contract (spec 9)

Directory: `<profile>/modSettings/FS25_CrossMarket/`.

- `outbox.xml` — written by the MOD (immediately on events/acks and at least every 5 s):
  farms (id, name, exports), pending events (export/order/pickup/cancel_lot/prices), acks.
- `inbox.xml` — written by the VPS agent: status, money commands, event results, ack confirmations.
- `market.xml` — written by the VPS agent: tier, fees, catalog, lots, pickup cells.

`crossMarket.xml` (saveUid, opCounter, applied history, pending events, acks, slots, ready,
points, exports) is stored in the savegame folder and saved via the `FSBaseMission.saveSavegame`
hook. Prices events are memory-only and never persisted.

## Console commands (spec 11.6)

`cmAddPoint export|import [x z] [radius]`, `cmListPoints`, `cmRemovePoint <n>`,
`cmSetExports <farmId> <sku,sku>`, `cmMarket`, `cmSell <sku> <litres> <priceC> [farmId]`,
`cmTransfer [farmId]`, `cmFinish [farmId]`, `cmBuy <lotId> <litres> [farmId]`,
`cmWithdraw <sku> <litres> [farmId]`, `cmLoad [farmId]`, `cmCancelLot <lotId> [farmId]`,
`cmStatus`, `cmOpen`. Every command runs through `CM.Main.runCommand("<line>")` even when no
engine console API is found.

## VERIFY list (spec 11.10) — check against FS25 docs/logs

Engine calls that could not be verified offline are marked `-- VERIFY:` in the code and wrapped
in pcall with fallback chains. Confirm at least:

1. `modDesc.xml`: `descVersion`, `actions`/`inputBinding` schema, built-in `l10n`.
2. Adapter: profile/modSettings path, `economicDifficulty` values, `g_farmManager`
   (`getFarms`, `getFarmById`, `getFarmByUserId`), `Farm:getBalance`, `addMoney` signature and
   `MoneyType.OTHER`, user lookup by connection, vehicle list, `getFillUnit*` methods,
   `addFillUnitFillLevel` sign, `pricePerLiter`, `g_localPlayer`, blinking warnings.
3. Fill type names (e.g. maize → `MAIZE`).
4. Hooks: `FSBaseMission.saveSavegame`, `FSBaseMission.sendInitialClientState`,
   `FSBaseMission.update`, `PlayerInputComponent.registerGlobalPlayerActionEvents`,
   `g_inputBinding:registerActionEvent` argument order.
5. Console command registration API (`g_console.addCommand` / `registerConsoleCommand`).
6. Network event transport: global `CMSyncEvent`/`CMRequestEvent` dispatch and mission-level
   event receivers; server event names for client→server requests.
7. GUI: `g_gui:loadGui`/`showDialog`, widget lookup (`g_gui.elements` etc.), `gui/CMMarketDialog.xml`
   dialect (attribute names, `onClick` binding).

## Known limitations / deviations

- Spec 9.1 direction wins: the MOD writes `outbox.xml` and reads `inbox.xml`/`market.xml`
  (an earlier task note had this inverted).
- Dedicated servers have no market window (`cm*` console commands cover every action).
- No icon.png (not in the spec 13.1 layout).
- Money is handled in integer cents; engine money values are converted with rounding.