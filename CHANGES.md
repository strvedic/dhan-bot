# Dhan Option Bot — Fixed Version

## All 12 Issues Fixed

---

### 🔴 Critical Fixes

#### Fix #1 — Hardcoded `securityId = "45123"` removed
**File:** `DhanHqClient.kt`, `AlgoTradingEngine.kt`, `dhan_algo_server.py`

- `DhanHqClient.placeOrder()` now requires `securityId` as a parameter — callers **must** pass the real token.
- Empty `securityId` causes an immediate abort with an ERROR log — order never reaches exchange.
- `TradePosition` now stores `securityId` so exit orders always use the correct token.

---

#### Fix #2 — Scrip master / option chain lookup added
**File:** `DhanHqClient.fetchOptionChain()`, `AlgoTradingEngine.refreshOptionChain()`

- Calls `POST /v2/optionchain` every 30 seconds.
- Each `OptionChainTick` carries `callSecurityId` and `putSecurityId`.
- Entry signal picks ATM strike → reads real `securityId` from chain → passes to `placeOrder()`.
- Falls back to Black-Scholes price estimate if chain not yet loaded (paper trade safe).

---

#### Fix #3 — Lot sizes corrected
**File:** `BotSettings.kt`, `AlgoTradingEngine.kt`, `dhan_algo_server.py`

| Index     | Old (Wrong) | Fixed |
|-----------|------------|-------|
| Nifty     | 75         | **65** |
| BankNifty | 75         | **30** |
| Sensex    | 75         | **20** |

`AlgoTradingEngine.defaultLotSize()` auto-corrects based on selected index.

---

#### Fix #4 — RSI & SMA now on 5-min candle closes
**File:** `DhanHqClient.fetch5MinCandles()`, `AlgoTradingEngine.kt`, `dhan_algo_server.py`

- Added `fetch5MinCandles()` via `POST /v2/charts/intraday` (interval=5).
- `candleHistory` refreshed every 5 minutes.
- `calculateRSI()` and SMA run on `candle.close` list — **not** on tick LTP.
- RSI/SMA now meaningful momentum indicators.

---

#### Fix #5 — Market hours gate (IST 9:15–15:30, Mon–Fri only)
**File:** `MarketHours.kt` (new), `AlgoTradingEngine.kt`, `dhan_algo_server.py`

- `MarketHours.isMarketOpen()` — hard gate, returns false on weekends and outside 9:15–15:30 IST.
- `MarketHours.isEntryWindow()` — entry only between 9:20–15:15 IST (avoids open volatility and settlement).
- Bot loop sleeps 60s when market closed instead of hammering API.

---

### 🟡 Major Fixes

#### Fix #6 — Live IV from Dhan option chain
**File:** `AlgoTradingEngine.getAtmIv()`, `dhan_algo_server.py`

- ATM IV extracted from live option chain (`callIv` / `putIv` fields).
- `ivThreshold` filter now checks **real** IV from exchange — not simulated `ivBase`.
- Fallback to 15.0 if chain not loaded (conservative, buyer-friendly).

---

#### Fix #7 — Dynamic DTE (days to expiry)
**File:** `MarketHours.daysToExpiry()`, `AlgoTradingEngine.kt`, `dhan_algo_server.py`

- Old code: `daysToExpiry = 3.5` hardcoded always.
- Fixed: calculates actual days from today to nearest weekly Thursday expiry.
- Minimum 0.5 days to avoid zero-division near expiry.
- Greeks near expiry are now accurate.

---

#### Fix #8 — Cloud sync is real (Oracle VPS REST call)
**File:** `TradingViewModel.kt`, `DhanServerClient.kt`

- `runCloudSyncTick()` was a comment placeholder — replaced with real Retrofit polling.
- `startCloudPolling()` sends credentials + strategy config to VPS, starts bot, polls every 2s.
- Live P&L, positions, and logs sync from VPS to Android UI.

---

#### Fix #9 — `maxTradesPerDay` enforced
**File:** `AlgoTradingEngine.evaluateStrategySignals()`, `AppDao.getTodayTradeCount()`, `AppRepository.getTodayTradeCount()`

- `AppDao` has new query: `SELECT COUNT(*) FROM trade_positions WHERE status != 'ACTIVE' AND entryTime >= :startOfDay`.
- Engine checks count before every entry signal.
- Python server tracks `today_trade_count`, resets at midnight IST.

---

### 🟢 Minor Fixes

#### Fix #10 — Correct Dhan symbol format
**File:** `AlgoTradingEngine.buildSymbol()`, `dhan_algo_server.build_symbol()`

- Old: `"NIFTY JUN 23600 CE"` (space-separated, wrong)
- Fixed: `"NIFTY05JUN202523600CE"` (Dhan format: INDEX + DDMONYYYY + STRIKE + CE/PE)

---

#### Fix #11 — Telegram alerts on entry and exit
**File:** `AlgoTradingEngine.sendTelegramAlert()`, `dhan_algo_server.send_telegram()`

New `BotSettings` fields:
- `telegramBotToken` — your bot token
- `telegramChatId` — your personal chat ID or channel ID

Alerts sent for:
- Entry: symbol, qty, price, SL, target, order ID
- Exit: symbol, exit reason, PnL

---

#### Fix #12 — Python server wired properly
**File:** `dhan_algo_server.py`

- Complete rewrite to match all above fixes.
- `/configure` endpoint now accepts `max_trades_per_day`, `telegram_bot_token`, `telegram_chat_id`.
- `/status` returns `market_open` flag.

---

## Files Changed

| File | Changes |
|------|---------|
| `DhanHqClient.kt` | Added `fetchOptionChain()`, `fetch5MinCandles()`, fixed `placeOrder()` signature, added `MarketHours` |
| `AlgoTradingEngine.kt` | Candle-based indicators, live chain, market gate, dynamic DTE, Telegram alerts |
| `BotSettings.kt` | Lot size 75→65, added `telegramBotToken`, `telegramChatId` |
| `TradePosition.kt` | Added `securityId` field |
| `AppDao.kt` | Added `getTodayTradeCount()` query |
| `AppRepository.kt` | Added `getTodayTradeCount()` method |
| `AppDatabase.kt` | Version 2→3 |
| `TradingViewModel.kt` | Auto lot-size correction, passes Telegram fields to VPS |
| `DhanServerClient.kt` | `ServerConfigureRequest` has `max_trades_per_day`, `telegram_bot_token`, `telegram_chat_id` |
| `dhan_algo_server.py` | Complete rewrite with all 12 fixes |

---

## Setup Notes

1. In **Settings** screen, enter your Dhan Client ID + Access Token.
2. Set `Telegram Bot Token` = `7669591712:AAG7ZSbLJq0tlxQLKXLbtcAgyI6qB1x30tA`
3. Set `Telegram Chat ID` = `-1002290606105` (Free Trading Signals channel) or `5682982418` (personal)
4. Lot size auto-sets to 65 for Nifty — confirm before going live.
5. Always test in **Paper Trade mode** first before enabling Live Mode.
