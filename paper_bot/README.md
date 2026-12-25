# Kalshi 15-min paper trading bot

Paper money only. The bot reads Kalshi's public market data and live coin prices from Coinbase (no API key, no account needed) and keeps pretend balances. It never sends real orders.

## Versions tested side by side

**Trading now (8):** `wait_10s`, `wait_model`, `calm_only`, `wait_10s_nostop`, `far_from_line`, `adaptive`, `no_stop` and `model_stop`.

The other 22 below lost money in the real round 1 test, so they were stopped on Dec 24 with `"live": false` in `config.json`. Their results are still in `data/`. Remove that line to start one again where it left off.

Each version has its own $1,000 paper balance and its own folder in `data/`. They all trade the Bitcoin, Ethereum and Solana 15-min markets at the same time.

**Favorite strategies** (buy the likely winner)

| Version | What it does |
|---|---|
| `baseline` | buys a side at 81-95c in the last 3 min, 70c stop loss, 10% per trade |
| `no_stop` | baseline with no stop loss: holds every trade until the market ends |
| `max_90` | baseline with a 90c max entry |
| `last_90s` | baseline, but only buys in the last 90 seconds |
| `last_90s_nostop` | last 90 seconds and no stop loss |
| `btc_confirm` | baseline, but only buys if the coin-price model gives that side 90%+ |
| `smart_size` | baseline, but bets 7.5-8% on risky trades and 10-12% on safe ones |
| `model_stop` | baseline, but sells when the coin-price model drops below 60%, before Kalshi's price crashes, instead of using the 70c stop |
| `avoid_news` | baseline, but skips weekday news and market-open times (8:20-8:50, 9:20-9:50, 1:50-2:20, 3:50-4:10 New York) |
| `limit_entry` | baseline, but places a limit order 2c below the asking price (cheaper, with a lower fee) and cancels it if it isn't filled in 15s |

**Added Dec 24** (ended above $1,000 in the backtest)

| Version | What it does |
|---|---|
| `wait_10s` | baseline, but the price must stay at 81-95c for 10 seconds before buying, with a 65c stop |
| `wait_model` | `wait_10s`, and the coin-price model must also give that side 90%+ |
| `wait_10s_nostop` | `wait_10s` with no stop loss |
| `calm_only` | baseline, but skips markets that swung more than 15c in the last minute, with a 65c stop |
| `far_from_line` | baseline, but the coin must be well past the target for the time left, with a 65c stop (very few trades) |
| `adaptive` | changes its entry price, wait and stop with conditions (below) |

`adaptive` counts warning points each time it looks: price swing over 15c in the last minute (1) or over 30c (2), a weekday report or market-open time (1), a sudden coin jump (1), and a gap of more than 1.5c between the buy and sell price (1). The news times are fixed New York times; it does not read headlines.

| Points | Buys at | Price must hold | Stop |
|---|---|---|---|
| 0 | 78-95c | 10s | 30c below entry |
| 1 | 81-95c | 15s | 35c below entry |
| 2+ | no trade | | |

**Model and speed strategies**

| Version | What it does |
|---|---|
| `btc_predict` | the model picks the side: buys whenever the model's odds beat Kalshi's price by 5c or more (prices 50-95c, model 75%+, no stop) |
| `lag_snipe` | at any time in the market: if the coin's real price jumps sharply and Kalshi hasn't caught up yet, buys and holds to the end |
| `lag_scalp` | same entry as lag_snipe, but sells once Kalshi catches up: at +6c profit, at -6c, or after 30 seconds. Up to 5 trades per market |
| `follow_btc` | Ethereum and Solana only: Bitcoin just jumped and this coin hasn't followed yet. Same scalp exits as lag_scalp |

**Underdog strategies** (buy the cheap side in swingy markets)

| Version | What it does |
|---|---|
| `underdog` | when the market moved 25c+ in the last minute, buys the cheap side at 3-15c and holds |
| `underdog_tp2x` ... `underdog_tp8x` | underdog, but sells when the price hits 2x, 3x, 4x, 5x, 6x or 8x what it paid |
| `underdog_tp50c`, `underdog_tp80c` | underdog, but sells when the price reaches 50c or 80c |
| `underdog_small` | underdog with only 3% per trade |

To add or change a version, edit the `strategies` list at the bottom of `config.json`. Results from earlier rule sets are in `data/run1_archive/`, `data/run2_archive/` and `data/run3_archive_stale_prices/`, `data/run4_archive_test/` and `data/run5_archive_test/` (runs 3-5 had data bugs, so don't trust them).

## The coin-price model

Kalshi decides each market by comparing the coin's average price over the final minute with the target price (`floor_strike`). Every second, the bot reads the live price from Coinbase (with Kraken as backup). The model looks at three things: where the price is now, how much it has been jumping around, and which way it moved over the last minute. From those it works out the odds that the final-minute average ends above the target. `momentum_weight` sets how much the last minute's direction counts. It's **0 (off)**, because on real results momentum made the model less accurate. `model_clamp` (0.02) keeps the odds between 2% and 98%, because a model that says 0% and is wrong loses the whole bet. On Dec 21 data, the tuned model was about as accurate as Kalshi's own prices: no edge yet.

How `smart_size` decides how much to bet. Confidence is the model's odds, or the price if the model has no data:

| Confidence | Calm market | Swingy market (moved 15c+ in the last minute) |
|---|---|---|
| 96%+ | 12% | 8% |
| 92-96% | 10% | 8% |
| 88-92% | 8% | 8% |
| under 88% | 7.5% | 7.5% |

## Where prices come from (important)

Kalshi's market summary (`GET /markets`) only refreshes its prices about every **15 seconds**. The **order book** is live. So every tick, the bot reads each open market's order book, takes the best prices from it, and makes every decision and fill from that same snapshot. The market summary is only used for the close time, target and result, and is re-read every 5 seconds. With `require_live_prices: true` (the default), a strategy **never** buys, sells or fills a limit order on anything but live order-book prices. If prices aren't live at that moment, it waits for the next check. The backtester also skips any recorded row that wasn't live. The order books for all coins are fetched at the same time. Prices up to 3 seconds old count as live, which is still far fresher than the summary. Recorded price files have a `live` column (1 = order-book prices) and a `book_age` column (seconds). The log prints an order-book check at startup, a `status:` line every minute (live-price share, order-book errors, waits, coin stream), and any `DATA PROBLEM:` it finds. Every run writes `data/health.json` with:

- the share of checks that used live prices
- the average price age
- Kalshi's request speed
- the Coinbase stream status

## Speed

- **4 checks a second** (`tick_seconds: 0.25`), and never more than one every 0.15s. If Kalshi says "too many requests", the bot slows down by itself.
- **Checks early when a coin jumps**: a move of 0.02% on Coinbase since the last check starts the next check right away instead of waiting for the timer.
- **Slow lookups run in the background** (which markets exist, close times, results), so they never hold up live prices.
- **One failed request costs about 0.25s**, not 5s. Longer outages back off to one try every 30s.
- **Live coin prices**: a Coinbase websocket stream (public, no login) pushes every trade within milliseconds. If the stream drops, the bot falls back to asking once a second, and it reconnects by itself.
- **Few Kalshi requests**: live order books for the current markets (in one request if Kalshi allows it without a login, otherwise one per coin). Summaries come back in a single `GET /markets?tickers=...` request every 5 seconds. Finding the next market happens when one closes, then every second until the next one is listed.
- **Keep-alive connections**: one HTTPS connection stays open, instead of a new one every request (that saves about 0.1-0.3s each time).

Limits that are still there: Kalshi's own live websocket needs an API key (that means a Kalshi account, 18+), so Kalshi prices still come from asking several times a second. GitHub's servers are also not next to Kalshi's. Professional bots react in milliseconds; this reacts in about a quarter-second. Every run writes its real reaction times to `data/health.json` under `reaction`.

## Two scores for every trade

Every trade is scored two ways:

- **P&L real**: filled through Kalshi's actual order book, level by level. This is what really trades. Balances use this.
- **P&L simple**: the same trade with every fill at the best listed price, as if the order book were endless.

The comparison table shows both side by side, plus the difference (**slippage**). Each trade in `trades.csv` also has `ideal_entry`, `ideal_exit` and `pnl_simple`. Backtests add the average slippage measured live, since recorded prices only have the best price.

## Slippage: how the bot measures it and cuts it

- **Realistic fills** (`realistic_fills: true`): every paper buy and sell reads Kalshi's real order book and fills level by level, the way a real order would. Buys never pay more than `max_entry_slippage_cents` (3c) over the asking price. If a sale is bigger than the order book can take, the rest is assumed to sell 5c below the last level, which is deliberately pessimistic.
- **Model stop** (`model_stop`): the real coin price moves before Kalshi's price does, so the model can tell a trade is going bad while Kalshi still shows a decent price. Selling then beats selling after the crash.
- **Limit orders** (`limit_entry`): instead of paying the asking price, the bot waits a few seconds for a seller to come down 2c. That gives a better price and a lower fee, but some orders don't fill.
- **Skip the wild times** (`avoid_news`, `last_90s`): fewer gaps mean less slippage.

## Price recording and backtesting

While it runs, the bot records every 15-min market (all 3 coins) once a second: Kalshi's prices, the live coin price, the target, and the model's odds. Files are `data/prices/prices_*.csv.gz`, and how each market ended goes in `data/prices/results.csv`. Recording continues even when every version is paused.

`python backtest.py` replays all of it through the strategies marked `"backtest": true` in `config.json`: `wait_10s`, `wait_model`, `btc_predict`, `calm_only`, `wait_10s_nostop`, `far_from_line` and `adaptive`. Each starts with $1,000 and bets 10% of the cash it has at that moment, fees included, using the same entry and exit code as the live bot. It prints:

1. **Results**: trades, win rate, end balance, biggest drop, and the same strategy started fresh on only the first 60% or last 40% of the time.
2. **Model accuracy**: when the model says 80-90% YES, how often YES really won, next to Kalshi's own price.

Prices are saved once a second, so quick dips in between are missing. The backtest corrects for that, and for real fills being a little worse than the best price, using what round 1 of the live test showed. It still tends to come out higher than live trading. The six were also picked using the Dec 21-24 markets, so only markets recorded later are a fair test.

```
python backtest.py --series KXBTC15M     # Bitcoin only
python backtest.py --trades wait_10s     # every trade one strategy made
python backtest.py --all                 # the other versions too, stopped ones included (not the lag, BTC-follow or limit-order ones)
```

## On GitHub

Go to **Actions → Kalshi paper bot → Run workflow**. Each run lasts about 5.5 hours, saves `data/` back to the repo, and then starts the next run with the same balances. (A 6-hourly schedule is the backup if a run fails or is cancelled.) While a run is going, the [live-balances branch](https://github.com/bent032/kalshi-tester/tree/live-balances) shows the current balances, updated every 10 minutes. **Every run's page shows the results table and the full backtest at the top**, so you can check them on your phone.

## Base rules (all editable in `config.json`)

| Setting | Default | Meaning |
|---|---|---|
| `series` | BTC, ETH, SOL | Markets to watch |
| `entry_window_seconds` | 180 | Only trade in the last 3:00 of each market |
| `entry_cutoff_seconds` | 30 | No new trades with under 0:30 left |
| `entry_threshold_cents` | 81 | Buy Yes or No when its price is ≥ 81c |
| `max_entry_price_cents` | 95 | Skip if it's above this (too little upside) |
| `stop_loss_cents` | 70 | Sell if your side's bid drops below 70c (0 = no stop) |
| `stake_fraction` | 0.10 | Each trade uses 10% of the paper balance |
| `tick_seconds` | 0.25 | How often everything runs (4x a second) |
| `price_stream` | true | Use the live Coinbase stream for coin prices |
| `realistic_fills` | true | Fill paper trades from the real order book |
| `max_trades_per_market` | 1 | Scalping versions allow 5 |
| `include_fees` | true | Charges Kalshi's fees (7% taker formula; 1.75% for limit orders) |
| `daily_loss_limit_fraction` | 0 (off) | Stop for the day after losing this share |
| `max_consecutive_losses` | 0 (off) | Pause after this many losses in a row |
| `stop_after_trades` | 100 | Each version stops after 100 closed trades |

## Run it on a computer

Python 3.9+, nothing to install:

```
python bot.py              # run
python bot.py --report     # see results
python bot.py --resume     # continue after a pause
python bot.py --reset      # wipe all paper accounts
python -m unittest -v      # offline tests
python backtest.py         # backtest recorded prices
```

## Output files

Each version's folder (`data/baseline/` and so on) holds:

- `trades.csv`: every closed trade with side, entry, exit, how it ended (settled win or loss, stop loss, model stop, take profit, scalp profit, scalp stop or scalp timeout), P&L and balance.
- `decisions.csv`: every decision and the reason for it.
- `paper_state.json`: the current paper balance and open positions.

## Before using real money: checklist

Don't switch any strategy to real money until all of these are true:

- [ ] **300+ trades** for that strategy, live paper and backtest combined
- [ ] **Profitable in the honest check**: still making money on the later markets it wasn't chosen on
- [ ] **Profitable after fees with realistic fills**: the paper results here already include both
- [ ] **Holds up across coins and times of day**: not just one lucky coin or hour
- [ ] **Model accuracy checked**: if the strategy uses the model, the model's error score should beat Kalshi's price
- [ ] **Start tiny**: 1-2% per trade, for a couple of weeks, and compare real fills with paper fills
- [ ] **Kalshi account**: you must be 18+. Keep the API key in GitHub Secrets, never in the code
- [ ] **Hosting**: GitHub Actions is meant for testing software. For a live bot, use a small server, such as the Oracle Cloud free tier

Paper results are still a little optimistic even with realistic fills: real orders take time to arrive, and other traders react to you.
