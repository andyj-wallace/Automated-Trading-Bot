# Automated Trading Bot

Personal trading bot for US stocks and ETFs on Interactive Brokers (IBKR). You choose the symbols and strategies. The bot watches prices, places the trades that pass its risk checks, manages the exits and alerts you.

It runs on an IBKR **paper account** (simulated money). The current MVP uses rule-based strategies. Leadership's hybrid ML/LLM architecture is a proposed extension; the [architecture review](docs/architecture-review.md) records the gaps and implementation order. Live deployment requires the checks in [ROADMAP.md](ROADMAP.md), a separate deployment review, and explicit approval.

![Home: bot status, today's result and open positions](docs/home.png)

![My Trades: profit and loss with trade history](docs/my-trades.png)

*Screenshots use sample data.*

**Docs:** this README (what it does, how to run it locally) · [DEPLOYMENT.md](DEPLOYMENT.md) (running and operating the full stack) · [PRODUCT.md](PRODUCT.md) (audience and design principles) · [ROADMAP.md](ROADMAP.md) (open work) · [Architecture review](docs/architecture-review.md) (leadership alignment, evidence, and priorities).

## Stack

Python 3.11 + FastAPI · PostgreSQL 15 + TimescaleDB · Redis 7 · IBKR (`ib_async`) · React 18 + TypeScript + Tailwind · Docker Compose

## Quick Start

Requires Docker Desktop, Node.js 18+, Python 3.11+, an IBKR paper login and the IBKR Mobile app.

First time:
```bash
cp .env.example .env                 # IBKR paper login for the Gateway container
cp .env.example backend/.env         # backend settings; set SECRET_KEY
(cd backend && pip install -r requirements.txt)
(cd frontend && npm install)
```

Every time, one command starts IB Gateway, Postgres and Redis (Docker), runs migrations, then the API (:8000, docs at /docs) and the UI (:5173):
```bash
scripts/dev.sh          # up; BROKER=mock scripts/dev.sh runs without IBKR
scripts/dev.sh status   # what is running, broker connection and what to do
scripts/dev.sh down     # stop everything
```
Logs: `logs/dev-backend.log`, `logs/dev-frontend.log`.

To start trading on paper: add symbols on the Watchlist page, then enable a strategy and assign symbols on the Strategies page. Every strategy starts disabled with no symbols.

## Configuration

`.env.example` explains every setting. Real values live in gitignored files:

| File | Used by |
|------|---------|
| `.env` | Docker Compose in development (Gateway login) |
| `backend/.env` | A backend run on your machine |
| `.env.prod` | The full stack, see [DEPLOYMENT.md](DEPLOYMENT.md) |

`SECRET_KEY` and `DATABASE_URL` are required: generate the key with `python -c "import secrets; print(secrets.token_hex(32))"`. `BROKER` defaults to `mock`; `scripts/dev.sh` sets `BROKER=ibkr` and the Gateway host and port itself, and variables set on the command line override the file.

## IB Gateway

IBKR has no API keys. The bot talks to IB Gateway, IBKR's desktop app, over a local socket, and the Gateway holds the logged-in session.

The Gateway runs in Docker and logs in by itself with the paper username and password from `.env`, restarting daily at `IB_AUTO_RESTART_TIME`. IBC inside the image enters the credentials. You only approve a login in IBKR Mobile about once a week; see the [approval and recovery procedure](DEPLOYMENT.md#2-the-weekly-ibkr-mobile-approval). Quit the native Gateway app first: IBKR allows one session per login, and both apps use the same port.

```bash
docker compose --profile ibkr up -d ib-gateway   # development: API on 127.0.0.1:4002
scripts/bot.sh up                                # full stack, see DEPLOYMENT.md
```

| Backend runs | `IBKR_HOST` | `IBKR_PORT` |
|--------------|-------------|-------------|
| On the host (`uvicorn`) | `127.0.0.1` | `4002` |
| In `docker-compose.yml` | `ib-gateway` | `4004` |

Never set `IBKR_TRADING_MODE=live`. Live ports (4001 native, 4003 Docker) are never used, and the bot refuses to trade if the Gateway is logged into a non-paper account. When the Gateway needs you, the dashboard banner and `scripts/dev.sh status` say what to do. Each connection needs its own `IBKR_CLIENT_ID`: the app uses `1`, so give test scripts another number.

## How a trade happens

```
Strategy signal or manual buy → entry data checks → RiskManager → OrderManager → IBKR
                                                                      │ filled
PositionMonitor watches the price and closes the trade ◄──────────────┘
Reconciler compares the bot's trades with IBKR's positions every 2 minutes
```

1. On NYSE trading days, 09:45-15:45 ET, the scheduler runs each enabled strategy every 60 seconds on its assigned symbols. Creating or changing a strategy while the bot runs downloads 2 years of daily price history for its symbols and any extra symbols it needs (for example SPY, which tracks the whole US market, for the market filter), and the scheduler uses the new bars the same day. The same applies to a history download started from the Watchlist page.
2. Each strategy, symbol, day and action can act only once.
3. The risk checks below decide whether to trade and how many shares to buy. Quantities are always whole shares: IBKR's API rejects fractional stock orders.
4. After the fill, the bot attempts to place a stop order at IBKR in case it goes offline (`BROKER_PROTECTIVE_STOPS`). Confirm that the broker accepted it. If placement fails, the bot sends `PROTECTIVE_STOP_FAILED` and refuses new entries until that trade has a stop or has closed; the reconciler retries the missing stop on each run. The profit target stays inside the bot. When the Gateway is logged out, the bot cannot trade and its internal stop monitor receives no prices. With `BROKER_PROTECTIVE_STOPS=true` (the default), only an accepted, working stop provides broker-side protection during an outage; verify its quantity and state directly at IBKR rather than relying on a setting or saved order ID.
5. The trade closes on its stop, trailing stop, target, time limit (`STALE_TRADE_MAX_DAYS`), day-trade deadline, or your manual close or flatten. These act only while the market is open, so an overnight gap fills at the next open. A strategy can also close its own trade with a sell signal, called a signal exit (`SIGNAL_EXIT`): when the strategy that opened the trade produces a SELL, for example `moving_average`'s "death cross" when the 50-day average falls below the 200-day. Signal exits do not run while trading is paused. A SELL never opens a short position (a bet that the price will fall), and it is ignored when there is no open trade, or when the trade was opened by another strategy or manually. If a signal exit fails, or the market turns out to be closed, the strategy tries again on its next run the same day while the trade is still open, and the first failed attempt that day sends a `CLOSE_FAILED` alert.

**Trailing stop:** a stop that moves up as the price rises, locking in more of the gain. The raised stop is saved with the trade whenever it rises by at least 0.1R, so it survives a backend restart. If saving fails, for example because the database is down, the bot waits 5 seconds before trying again; the stop itself keeps working the whole time. R is the per-share risk: entry price minus the original stop. The stop order already resting at IBKR is not moved.

## Trading controls

All endpoints below are under `/api/v1`. `GET /trading/status` reports pause state, `entry_halt` (the halt reason, or null), engine state and broker connection with a "what to do" hint, and `entries_blocked_reasons`: why new entries are refused right now (empty when they are allowed; see [entry readiness](#risk-rules)).

- **Pause/resume:** `POST /trading/pause` and `POST /trading/resume`. Pause state survives restarts. Pause stops automated entries and strategy signal exits; manual buys remain possible, while stops, targets and manual closes keep working during market hours.
- **Stop all buying (entry halt):** `POST /trading/halt` (optional `{"reason": "..."}`) and `POST /trading/unhalt`, or the "Stop all buying" / "Allow buying again" button. The halt refuses every new entry, manual or automated, with `ENTRY_NOT_READY: emergency halt: <reason>`. It never blocks an exit. It lives in Redis, so it survives restarts and covers every process; if Redis can't be read, entries count as halted. It is separate from pause: clearing one leaves the other. It shows in `entry_halt`, not in `entries_blocked_reasons`, and only you can clear it (a Redis outage shows as `"Redis unreachable"` and clears when Redis is back).
- **Close one trade:** `POST /trades/{id}/close` or the UI Close button. Responses: 200 closed, 202 exit pending, 409 not open or market closed, 502 broker failure, 503 this process does not hold the engine lock.
- **Circuit breaker:** `GET /risk/circuit-breaker`; reset only after understanding why it tripped.

**Flatten** (the "Sell everything" button) uses `POST /trading/flatten` with `{"confirm": "FLATTEN"}`; the UI sends that body silently. Flatten is best effort, not a guarantee. It halts all buying and pauses trading, waits up to 30 seconds for strategy buy orders that are being sent, and cancels buy orders still working at IBKR. A buy that filled only partly has its unfilled rest cancelled. Flatten then waits until IBKR reports that cancel as finished, counts the shares that really bought, and sells them. Finally it closes all open trades, including any whose buy remainder was still working. One limit remains: an entry still being sent to IBKR after the 30-second wait can still open. Inspect every returned outcome and verify broker holdings and terminal order states; HTTP success does not prove the account is flat. Allow buying again and resume manually only after account consistency is established.

### Fills and recovery

**Fills:** a **fill** is shares that IBKR has bought or sold for one of the bot's orders. A **partial fill** means only some of the ordered shares have traded so far. Every fill and every commission (the fee IBKR charges per order) is saved to the fill journal, the `trade_fills` table with one row per IBKR execution, tagged `ENTRY` (the buy), `STOP` (the protective stop) or `EXIT` (the sell).

**Trade status:** `PENDING → SUBMITTED → OPEN → CLOSING → CLOSED`, or `CANCELLED` if it never opened. A trade becomes CLOSED only after all its shares have exited, and never while its buy order is still live at IBKR. Its P&L (profit and loss after fees) includes every fill and every fee; an entry commission that IBKR reports late is picked up. If a buy fills partly, the bot cancels the rest, waits up to 5 seconds for the cancel to finish, opens the trade with the shares that filled, and places a stop for exactly those shares. If IBKR has not confirmed the cancel, the `ENTRY_REMAINDER_WORKING` alert is sent. A protective stop that sells only some shares leaves the rest still managed, and the bot sells them later. Before a buy is sent, the bot writes a record to `logs/audit.log` and syncs it to disk. The file is append-only and never rotated; never edit it. If that write fails, the buy is cancelled with `AUDIT_WRITE_FAILED` and nothing goes to IBKR. The record written after IBKR answers can't undo an order that is already there, so if it fails the bot logs a critical error and still records the result and places the stop. The review's other [confirmed execution and recovery gaps](docs/architecture-review.md#findings) are still open too, so check them before relying on trade status or reconciliation as proof that all shares are accounted for.

**Execution journal:** three database tables keep a durable record of what the bot decided and sent. `entry_decisions` holds every proposed entry, approved or rejected: the proposal, the inputs it was judged on (quote, account balance, and for strategy buys the signal id and a fingerprint of the strategy's settings) and the risk settings in force, with `policy_sha256`, a fingerprint that changes whenever those settings change. `order_intents` is an outbox: one row for each order the bot means to send, updated with what IBKR did (`PENDING`, `SENDING`, `SENT`, `REJECTED`, `UNKNOWN`, `FAILED`, `ABANDONED` or `NOT_FOUND`). A buy's intent is saved in the same database transaction as the PENDING trade and must be marked `SENDING` before IBKR is called; if either write fails, nothing is sent and the entry is refused with `JOURNAL_WRITE_FAILED` (the manual buy route answers 503, as it does for `AUDIT_WRITE_FAILED`). Stop and sell intents are recorded on a best-effort basis, giving up after 2 seconds, so a journal problem never holds up an order that reduces risk. `reconcile_runs` gets one row per reconciler run, skipped runs included, with what it did. After a crash or a failed write, the reconciler settles intents still open after 60 seconds by looking up their order reference at IBKR. It never sends an order for them: one IBKR has becomes `SENT`; one never marked sending becomes `ABANDONED`; one marked sending that IBKR still doesn't have after 5 minutes becomes `NOT_FOUND`. IBKR only reports the current day's orders, so for a `NOT_FOUND` intent from an earlier day, check IBKR by hand. The trade rules below then adopt or cancel the trade itself.

**Reconciler:** a background check that compares the bot's records with IBKR's positions, orders and executions. It runs every 2 minutes, at startup and after each reconnect. Each run reads IBKR's executions once and journals them. It adopts shares from a partly filled entry and from later fills: `LATE_ENTRY_FILL` is alerted when the entry fills more after the trade opened, and the stop is resized (`PROTECTIVE_STOP_REPLACED`). It compares IBKR's share count with the bot's and sends a `QUANTITY_MISMATCH` alert with kind `DIRECTION` (IBKR holds shares the wrong way, a short position the bot never opens), `MISSING` (fewer shares than the bot expects) or `EXCESS` (more). Each trade and kind alerts at most once per day. The reconciler never places an order to correct a mismatch. It replaces a protective stop that no longer covers the open shares only when IBKR holds at least that many shares in the trade's direction. Under the same condition it places a protective stop that was never placed after the fill, and reports `stop_missing` if that still fails. If IBKR shows no shares but some sales are missing from the journal, it closes the trade, values the missing shares at the last known price and sends `EXIT_FILLS_MISSING`. If the buy order is still live, it cancels the buy and waits for a later run instead of closing. Before closing, it also cancels any stop or sell order still live at IBKR and waits for IBKR to confirm; if one stays live, it sends `CLOSE_FAILED` and keeps the trade open, because that order could otherwise sell shares the account no longer holds. The bot finds its stop and sell orders at IBKR by their order reference, not only by the order ID it saved, so a failed database write cannot leave an order it no longer knows about. Commission reports that arrive after a trade has closed update its journal row, but the trade's P&L is not recalculated.

## Risk rules

These apply to entries only. Nothing here can block or delay an exit.

- **1% sizing rule:** the loss if the stop is hit, fees included, is capped at 1% of equity. That loss is the shares × (entry − stop) plus the estimated round-trip friction (buy and sell commissions from `COMMISSION_PLAN` and `SLIPPAGE_BPS` of slippage on each side; "friction" means the trading costs that eat into every trade). Shares are the most that fit that budget, and never more than `floor(equity ÷ entry)`. Strategy and manual entries are shrunk to fit; an entry with a size given that still doesn't fit is rejected with `RISK_LIMIT_EXCEEDED`. Example: on $1,000 with a $25 entry and a $24.50 stop, 20 shares would lose $10 plus $1.34 of friction, so the bot buys 17 (about $9.75 all-in). Backtests with a priced commission plan (`ibkr_fixed`, `ibkr_tiered` or `zero`) size the same way; the default `legacy` plan sizes by price-to-stop risk only. The 1% ceiling is fixed in code. A stop is not a guaranteed maximum loss: if the price gaps past it (for example overnight), the loss can be much larger. Each entry's audit record and decision therefore also report the gap exposure, the shares × stop price that is still at stake below the stop.
- **Stop required:** a trade with no valid stop below the entry price is rejected. The bot only buys (long only, no shorting).
- **Reward at least 2× risk** (`MIN_REWARD_TO_RISK`): the target defaults to `entry + 2 × (entry − stop)`.
- **Aggregate risk:** active trades plus the proposed trade's price-to-stop risk are capped at 5% of equity (`MAX_PORTFOLIO_RISK_PCT`; can't be set above 10%). Each active trade counts the larger of its approved risk (saved at entry and never changed) and its current risk: the shares actually bought × (fill price − current stop), plus any ordered shares that haven't filled at their planned risk (the trade record can't tell whether IBKR cancelled them). So a fill above the planned price, or extra shares that fill late, use up more of the cap. A raised stop does not free cap room. The Portfolio page's aggregate risk uses the same numbers.
- **No margin:** open positions plus the new trade may not be worth more than the account.
- **One active trade per symbol.**
- **Circuit breaker:** a 3% daily realized loss (`DAILY_LOSS_LIMIT_PCT`) halts new entries for the day, and 5 losses in a row (`MAX_CONSECUTIVE_LOSSES`) stop that strategy until you re-enable it. Unrealized-loss and high-water-mark drawdown controls remain open work.
- **Entry readiness:** every new entry, manual or automated, is refused with `ENTRY_NOT_READY` while a safety check is failing. These are: the circuit breaker's saved state could not be restored at startup (retried before each reconciliation; the breaker starts clean so exits still work); the last reconciliation failed, was skipped (for example, IBKR's positions could not be read) or is older than three reconcile intervals (6 minutes by default); the last reconciliation found a quantity mismatch, a close that needs manual help, missing exit fills, an order still live at close, or an open trade with no protective stop; a protective stop failed for an open trade; or this process does not hold the engine lock. Each reason clears by itself once a retry succeeds. Stops, targets, signal exits, manual closes, flatten and the reconciler keep working while entries are blocked. The strategy scheduler waits instead of using up a buy signal, so the buy can still happen that day once entries resume. The Home page shows "Not opening new trades" with the reasons. Shares the bot doesn't track (`UNMANAGED_POSITION`) do not block entries. If a reason doesn't clear, inspect broker orders and holdings before doing anything else.

- **Entry data checks:** every new entry, manual or automated, needs a usable quote and recent daily history; a missing value is a rejection, never a pass. The quote needs a price, the time the bot received it and the exchange time of the last trade, both no older than `PRICE_STALE_SECONDS` (120 s by default). It must be live data. Delayed data (15-20 minutes behind) is accepted only when you chose it with `IBKR_MARKET_DATA_TYPE=3` (paper only; see DEPLOYMENT.md); its last trade may then be up to 20 minutes older. Frozen data never is. The exchange time may run up to 60 seconds ahead of the bot's clock, to allow for clock drift. With `MAX_SPREAD_BPS` above 0 (the default is 20, i.e. 0.20%) the quote also needs a bid and an ask no further apart than that. The symbol needs 20 completed daily bars up to the last session, averaging at least `MIN_AVG_DOLLAR_VOLUME` (price × shares traded, default $20M). Setting either of those two to 0 turns that check off. Rejection codes: `QUOTE_MISSING`, `QUOTE_STALE`, `QUOTE_DELAYED`, `QUOTE_INVALID` (for example a bid above the ask, or a time in the future), `SPREAD_TOO_WIDE`, `LIQUIDITY_UNKNOWN` (too few or out-of-date bars) and `LOW_LIQUIDITY`. The approved quote's price, bid/ask, both times and data mode go into the pre-submission entry in `logs/audit.log`. A strategy's buy price comes from its own earlier read of the same quote, which is checked only for receipt age, so the audited quote can differ slightly from the sized entry price.
- **Account facts:** each entry reads the account from IBKR again and refuses with `ACCOUNT_FACT_MISSING` when a value it needs is missing instead of assuming a safe one. Net liquidation must be above 0. A cash account (`ACCOUNT_TYPE=cash`) needs IBKR's settled cash, and the order plus its fee must fit in it (`INSUFFICIENT_SETTLED_CASH`). A margin account needs day trades remaining (0 gives `NO_DAY_TRADES_LEFT`) and available funds, and the order plus fee must fit in those (`INSUFFICIENT_FUNDS`). Buys sent in the last 5 minutes are subtracted first, because IBKR updates account values only about every 3 minutes. Values reported in other currencies or for other accounts are ignored. IBKR doesn't report whether the account is cash or margin, so `ACCOUNT_TYPE` must match it.

Treat quantity mismatches as unresolved until checked against broker executions, positions and working orders; OPEN/CLOSED status and reconciliation summaries alone are insufficient. Health and connection status do not establish trading readiness. The shared fail-safe gateway in the architecture review is proposed behavior; its repair target blocks additional exposure while preserving risk-reducing actions.

## Growth mode (small accounts)

The product includes paper experiments with less than $100; this is an operating scenario, not a minimum balance or the growth-mode threshold. At very small balances, fees can cost more than a trade could reasonably earn. Growth mode adds restrictions while equity is under $2,000 (`GROWTH_MODE_EXIT_EQUITY`); it never loosens the rules above. IBKR Lite has no API access, so the bot pays IBKR Pro fees: **Fixed** $0.005/share, $1 minimum, or **Tiered** $0.0035/share, $0.35 minimum plus exchange fees, both capped at 1% of trade value (rates as of October 2026). Set yours in `COMMISSION_PLAN`.

Entry checks, in order; manual and automated entries get the same decision. Automated outcomes appear in `GET /api/v1/signals` and on each symbol's page. Once an order is sent, the outcome says what IBKR did with it: `FILLED`, `PARTIAL` (some shares bought; the rest cancelled or still working), `WORKING` (live at IBKR, nothing bought yet), `REJECTED` (IBKR refused it; the reason is in `detail`), `UNKNOWN` (the bot can't tell what happened: it can't ask IBKR, IBKR reports a status it can't read, or the order was sent but saving the result failed; check IBKR, and the reconciler settles the trade) or `ORDER_FAILED` (it never reached IBKR). A manual buy (`POST /trades`) answers 201 with `broker_outcome` `FILLED` or `PARTIAL`, 202 with `WORKING` or `UNKNOWN`, 422 `ORDER_REJECTED` when IBKR refuses it and 502 `ORDER_FAILED` when it never reached IBKR. Before sending, it answers 409 when the market is closed, the broker or account can't be read, net liquidation is missing or the quote fails these checks, 422 for rejections from the order checks (the same codes, including a quote that turned stale a moment later), and 503 from a process without the engine lock or when a mandatory record can't be written.

| Check | Setting | Rejection |
|-------|---------|-----------|
| Quote present, recent, live (or chosen delayed) data, bid/ask spread at most 0.20% | `PRICE_STALE_SECONDS`, `IBKR_MARKET_DATA_TYPE`, `MAX_SPREAD_BPS` | `QUOTE_*`, `SPREAD_TOO_WIDE`; the scheduler waits and retries next cycle (`NOT_READY` if the quote fails only after the signal was claimed) |
| 20 recent daily bars averaging at least $20M a day | `MIN_AVG_DOLLAR_VOLUME` | `LIQUIDITY_UNKNOWN`, `LOW_LIQUIDITY`; the scheduler marks the signal `INELIGIBLE` |
| No active trade in this symbol | | `SYMBOL_ALREADY_ACTIVE` |
| Risk rules above | | `RISK_LIMIT_EXCEEDED` and similar |
| Growth mode: symbol is one of 14 liquid ETFs | `GROWTH_UNIVERSE` | `GROWTH_SYMBOL_NOT_ALLOWED` |
| Break-even win rate after fees at most 45% | `MAX_BREAKEVEN_WIN_RATE`, `SLIPPAGE_BPS` | `COSTS_TOO_HIGH` |
| Position value within the account | | `NOTIONAL_LIMIT_EXCEEDED` |
| Growth mode: at most 2 active trades | `GROWTH_MAX_OPEN_POSITIONS` | `GROWTH_MAX_POSITIONS` |
| Account values reported (net liquidation above 0; settled cash, or day trades and available funds) | | `ACCOUNT_FACT_MISSING` |
| Cash account: order fits in reported settled cash | `ACCOUNT_TYPE=cash` | `INSUFFICIENT_SETTLED_CASH` |
| Margin account: day trades remaining is not zero, order fits in available funds | `ACCOUNT_TYPE=margin` | `NO_DAY_TRADES_LEFT`, `INSUFFICIENT_FUNDS` |

The margin check represents the current implementation. Confirm the broker/account's applicable margin regime before extending support; FINRA's replacement intraday-margin standards took effect June 4, 2026, with broker phase-in through October 20, 2027. See [FINRA Regulatory Notice 26-10](https://www.finra.org/rules-guidance/notices/26-10), checked November 13, 2026.

**What to expect:** holding cash for days or weeks is the intended result at small sizes. Example with a $25 ETF, a stop 2% below entry and a target of twice the risk:

| Equity | 1% budget (loss at the stop, fees included) | Shares, Tiered / Fixed | Fees + slippage, Tiered / Fixed | Win rate to break even, Tiered / Fixed | 45% fee check, Tiered / Fixed |
|--------|------|--------|---------------------------------|----------------------------------------|-------------------------------|
| $100 | $1.00 | 0 / 0 | n/a | n/a | no trade: even 1 share would lose $1.03 with fees |
| $250 | $2.50 | 3 / 2 | $0.80 / $1.05 | 51% / 68% | blocked / blocked |
| $500 | $5.00 | 8 / 5 | $0.96 / $2.13 | 41% / 62% | passes / blocked |
| $1,000 | $10.00 | 17 / 15 | $1.25 / $2.38 | 38% / 44% | passes / passes |

These examples are estimates from the configured cost model, using 5 bps slippage per leg. They do not establish a minimum starting balance or a profitable strategy. Actual eligibility depends on price, stop distance, available cash and fees. Fees come out of the 1% budget, so the bot buys fewer shares than the stop distance alone allows: at $1,000 on Tiered, 20 shares would lose $10 plus $1.34 of fees and slippage at the stop, so it buys 17 (about $9.75 all-in), before gaps.

`trades.pnl` is recorded profit after commissions, built from every fill in the `trade_fills` journal. A commission that IBKR reports after a trade has closed updates the journal but not `pnl`. The daily summary compares estimated and actual fees. `TRADING_CAPITAL_LIMIT` only caps sizing equity: a large paper account capped at $100 still sizes on $100 after a $10 loss. To test a small account properly, use the paper ledger below. The My Trades page shows the real broker balance. `GET /api/v1/trading/status` reports growth mode as `growth_mode`.

**Paper ledger.** A ledger is a running record of money in and out. Set both values in `.env` to run a pretend small account inside your IBKR paper account:

```
PAPER_LEDGER_CAPITAL=100          # pretend starting balance in dollars
PAPER_LEDGER_START=2026-12-08     # trades created from this day (US Eastern) belong to it
```

Position sizing, growth mode and the cash checks then use the ledger instead of IBKR's balance, so losing $10 of $100 leaves $90 to size from. It counts profit and loss on closed trades, the current value of open ones, commissions (estimated while IBKR has not reported them), cash set aside for orders still waiting to fill, and, on a cash account, sale money that can't be spent until the next trading day. An open position with no price yet is valued at its stop. `TRADING_CAPITAL_LIMIT` still applies on top if set. The daily summary and `paper_ledger` in `GET /api/v1/trading/status` report the figures next to the real account, which the My Trades page keeps showing.

The ledger is worked out from the trade history, so a restart keeps it and a new `PAPER_LEDGER_START` begins a fresh experiment. Close all positions before starting one: trades from earlier days are left out. It does not model bank holidays that delay settlement, interest or dividends. Live mode refuses to start with it set.

The break-even threshold is a cost filter; it does not predict the strategy's win rate. Include data, hosting and AI expenses in validation: a hypothetical $10/month costs $120/year, or 12% of $1,000 of capital before trading costs.

**Terms**
- **Risk (R):** planned price-to-stop risk: shares × (entry − stop), before fees, slippage and gaps.
- **Round trip:** a buy plus the later sell; both pay fees.
- **Break-even win rate:** share of trades that must win to cover losses and fees: (risk + fees) ÷ (reward + risk).
- **Slippage, bps:** filling at a slightly worse price than planned; 1 bp = 0.01%.
- **Spread:** the gap between the best price buyers offer (bid) and sellers ask (ask).
- **Settled cash, T+1:** sale proceeds become spendable one business day after the sale.
- **Day trade:** buying and selling the same stock on the same day.
- **SMA:** average close of the last N days. **ATR:** typical daily price range. **VWAP:** average price weighted by volume.
- **Regime filter:** buy only while the market (SPY) is above its 200-day average.
- **Gap:** the market opens beyond a price level, so the order fills at the open.

## Dividend data

A dividend is cash a company pays its shareholders. The **ex-dividend date** is the cutoff: you must own the stock before this date to get the payment. A **dividend cut** is when a company lowers or stops its payment.

Once a day the backend fetches dividend history (paid and declared future payments) for each symbol in `DIVIDEND_SYMBOLS` from Alpha Vantage's free `DIVIDENDS` API and stores it in the `dividend_events` table (migration `0013`). It places no orders and changes no trading behavior. `app/core/dividends.py` computes trailing and forward yield (special one-off dividends excluded) and payment frequency (from the 3 latest gaps between ex-dates). `app/core/dividend_cuts.py` detects cuts (the latest payment, annualized, below the previous one) and missed payments, for later dividend features. A drop to exactly 1/2, 1/3 ... 1/10 is treated as a stock split, so a real cut to exactly that size is missed.

| Setting | Default | Meaning |
|---------|---------|---------|
| `ALPHA_VANTAGE_API_KEY` | empty | Free key from alphavantage.co. While empty, the job does nothing and logs that once a day. |
| `DIVIDEND_REFRESH_DAILY_BUDGET` | `20` | Most Alpha Vantage requests the job may make per day, 1 to 25. The free tier allows 25, so 5 stay free for manual use. |
| `DIVIDEND_SYMBOLS` | `[]` | JSON list of symbols to track, e.g. `["KO","PEP"]`. |

The budget is counted in Redis per US Eastern date, checked and incremented in one atomic step so requests made at the same moment can't overspend it. Every HTTP attempt counts, including retries and failures. Symbols are refreshed oldest-first; any left over when the budget runs out are logged and go first the next day. A symbol fetched in the last 7 days is skipped unless one of its stored ex-dividend dates has passed since. A failed or rate-limited reply never overwrites stored data. Rows that can't be stored are dropped while parsing: a repeated ex-dividend date (the first, newest row is kept) or an amount of 10 billion or more. If the database still rejects one symbol's data, that symbol is logged as "Dividend store failed", left unmarked so it's retried next day, and the run carries on with the rest. Any other database error stops the run.

These settings are not in `.env.example` yet. When you add them to `.env`, add them to `.env.example` too, with a comment.

## Strategies

| Type | Buys when |
|------|-----------|
| `trend_pullback` | Price bounces after a dip inside an uptrend. Enters the day after the bounce. The first candidate for small-account validation. |
| `moving_average` | The 50-day average crosses above the 200-day |
| `stock_trend` | Price crosses above its N-day average |
| `mean_reversion` | Price falls well below its rolling average. `max_trend_pct` limits it to range-bound markets. |
| `intra_week_reversion` | Price dips to the weekly VWAP in an uptrend |
| `bull_bear` | Entries allowed only while SPY is above its long-term average |
| `vwap_reclaim` | Day trade: price climbs back above the day's VWAP |
| `opening_range_breakout` | Day trade: first 5-minute close above the opening range |
| `composite` | Combines other strategies into one signal |

Strategies use completed daily bars, refreshed at 16:30 ET; the two day-trade strategies also use 5-minute bars. Configure them on the Strategies page; changes apply on the next cycle without a restart.

**Backtesting** runs one strategy or a portfolio on stored daily bars. Fee schedule and compounding are options, and the Small account preset applies a $100 balance, Fixed fees and compounding. A bar that gaps past a stop or target fills at its open. Each run needs enough history to warm up: a 50/200 average needs 200 bars before it can trade. The day-trade strategies can't be backtested.

Backtests apply the same entry limits as live trading, read from your settings: one trade per symbol, the 1% and portfolio risk caps, no margin (open positions plus the new one can't be worth more than the account), the growth-mode symbol list and position limit, and cash for the order plus its fee. Rejected buys are counted by reason in the result's `rejections`. They also apply the live exits: stop, target, the strategy's SELL signal (sold at the next day's open), the trailing stop (the stop moves up behind a winning trade; daily bars hide the order of prices within a day, so a raised stop applies from the next day) and the `STALE_TRADE_MAX_DAYS` timeout. Portfolio runs move all symbols through the same dates, even when their histories differ in length. Not simulated: the circuit breaker, day-trade time exits and bank holidays that delay settlement.

**Reading the results.** Max drawdown is the biggest fall from a high point in the account's value, measured at the end of each simulated day with open positions at that day's closing price, so a loss counts while the trade is still open. The Sharpe ratio is return compared with how much it swings (higher is steadier), annualised from those daily values with a risk-free rate of 0. With fewer than 20 trades or 60 days the sample is too small to judge: Sharpe shows `n/a` and the page says why. Days before a strategy has enough history are not counted.

**Walk-forward testing** checks a strategy on data it was not tuned on, to catch settings that only fit the past. It is a Python helper (`app/core/backtesting/walk_forward.py`), not a page: `evaluate_rolling` moves a tuning window and a following test window through the history, gives each run the earlier bars as warm-up and the history of any market-filter symbol, and uses the same limits, fees and exit rules as the Backtesting page. A window with fewer than 5 trades, or fewer than 20 test trades in all, is reported as inconclusive. It does not search for settings.

Backtest results support investigation; on their own they are not enough to approve live trading.

## Pages

The dashboard uses a dark theme; retain it when changing the UI. Watchlist, backtesting, system health and strategy parameters are optional tools, kept out of the main flow.

| Page | Shows |
|------|-------|
| Home | Plain-English status, pause and resume, stop all buying, alerts, open trades; risk, watchlist and system panels under "Risk & system details" |
| My Trades | Positions and P&L |
| Strategies | Enable, configure and assign symbols |
| Watchlist | Add and remove symbols; open one for its price chart, signals and trades |
| Backtesting | Single-strategy and portfolio backtests |
| System Health | Component status, latency, circuit breaker, alerts, performance by date range |

The daily summary goes out at 16:45 ET. Trades, risk alerts and system alerts go by email (`NOTIFICATION_EMAIL_SMTP`) and SMS (`NOTIFICATION_SMS_TWILIO`).

## Internals

One backend process and one uvicorn worker run everything. `TradingEngine` (`backend/app/core/engine.py`) owns the broker, market data feed, scheduler, position monitor, reconciler, risk monitor and notifier. A Redis lease (the engine lock) selects the leader. Only the leader sends or cancels broker orders. Immediately before each order, retry and cancel, it checks in Redis that it still holds the lease. If Redis can't be read, it trusts a renewal from the last 20 seconds; the lease lasts 30. A process without the lease refuses entries and returns `CloseOutcome.NOT_LEADER`; the manual buy, close and flatten routes answer 503. A strategy sell refused this way is retried by the next leader the same day; a stop that failed this way is checked again when the process next takes the lock. Pause and halt work from any process. New entries also take a Postgres advisory lock around the duplicate-symbol, risk-cap and cash checks and the PENDING insert, so two processes can't both reserve the same room. Still deploy one backend instance and one worker: IBKR can't verify the lease, so a small window remains between the check and the send.

| Path | Holds |
|------|-------|
| `backend/app/api/` | Thin routes under `/api/v1`, one dashboard WebSocket at `/ws/dashboard` |
| `backend/app/core/` | Strategies, risk, execution, backtesting, jobs |
| `backend/app/brokers/` | `BaseBroker` interface, `IBKRClient`, `MockBroker` |
| `backend/app/data/` | Market data feed and Redis cache |
| `backend/app/db/` | SQLAlchemy models and repositories |
| `backend/app/monitoring/` | JSON logs: `trading`, `risk`, `system`, `error` (10 MB, 5 backups) and `audit` |
| `backend/app/notifications/` | Email and SMS delivery |
| `frontend/src/` | Pages, components, React Query hooks, Zustand live store |

**API responses:** `{"data": ..., "meta": {"timestamp", "request_id"}, "error": null | {"code", "message"}}`.

**Live events** are built by `app/core/events.py` as `{"event", "payload", "timestamp"}`:

| Redis channel | Events |
|---------------|--------|
| `watchlist_prices` | `price_update` |
| `trade_events` | `trade_executed`, `trade_closed` |
| `risk_updates` | `risk_alert` |
| `system_alerts` | `system_alert` |

These Redis Pub/Sub events are transient; they do not provide durable decision replay. Input bars can change on refresh. Backups preserve available records, but do not establish complete decision lineage or deterministic replay. Leadership's proposed pipeline adds versioned inputs, proposals, deterministic authorizations, an execution journal and recoverable dispatch. ML/LLM workers would propose signals and research without broker mutation access.

**Background tasks:**

| Task | Runs |
|------|------|
| Gateway connection supervisor | Every 5 s, reconnecting with 5-60 s backoff |
| Position monitor | Every price tick; database resync every 5 s |
| Strategy cycle | Every 60 s in the trading window, unless paused or the broker is down |
| Reconciler | Every 120 s, at startup and after every reconnect |
| Risk monitor | Every 30 s |
| Feed sync | Every 60 s while the broker is connected |
| Bar refresh, daily summary | 16:30 and 16:45 ET on trading days |

## Development

```bash
cd backend && ruff check . && python -m pytest tests/unit -q
cd frontend && npm run typecheck && npm run lint && npm run build
```

Integration tests erase tables, so they refuse to run unless the database name ends in `_test`:
```bash
docker compose up -d db redis
docker compose exec db createdb -U trading trading_bot_test    # once
cd backend
export DATABASE_URL=postgresql+asyncpg://trading:trading@localhost:5432/trading_bot_test
export REDIS_URL=redis://localhost:6379/1
export SECRET_KEY=local-test-secret-key-0123456789abcdef0123456789
export ENVIRONMENT=development
alembic upgrade head && python -m pytest tests/integration -q
```

Coding rules and guardrails are in [.claude/CLAUDE.md](.claude/CLAUDE.md).
