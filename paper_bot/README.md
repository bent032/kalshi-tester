# Kalshi 15-min paper trading bot

Paper money only. The bot reads Kalshi's public market data and live coin prices from Coinbase (no API key, no account needed) and keeps pretend balances. It never sends real orders.

## Strats tested side by side

**Round 3 (from Dec 26): 30 strats**, all started together. Each has its own $1,000 paper balance and its own folder in `data/round3/`, bets 10% of its cash per trade, and stops after 100 trades. Unless the table says otherwise, a strat trades the Bitcoin, Ethereum and Solana 15-min markets.

**Price must hold first**

| Strat | What it does |
|---|---|
| `wait_10s` | buys a side at 81-95c in the last 3 min once the price has held for 10 seconds; 65c stop |
| `wait_10s_nostop` | wait_10s with no stop loss (hold to the end) |
| `wait_10s_55c` | wait_10s with a 55c stop |
| `wait_10s_60c` | wait_10s with a 60c stop |
| `wait_10s_70c` | wait_10s with a 70c stop |
| `wait_10s_60c_last90` | wait_10s with a 60c stop, only buys in the last 90 seconds |
| `wait_10s_60c_sol` | wait_10s with a 60c stop, Solana only |
| `wait_10s_60c_half` | wait_10s with a 60c stop and half-size bets (5%) |
| `wait_10s_max90` | wait_10s, but never pays over 90c |
| `wait_20s` | wait_10s, but the price must hold for 20 seconds |

**Sell when the model changes its mind**

| Strat | What it does |
|---|---|
| `model_stop` | buys a side at 81-95c in the last 3 min; sells when the coin-price model drops below 60% |
| `model_stop_wait10` | model_stop, but the price must hold for 10 seconds before buying |
| `model_stop_90` | model_stop, but only buys when the model gives that side 90%+ |

**Model must agree before buying**

| Strat | What it does |
|---|---|
| `wait_model` | wait_10s, but the coin-price model must also give that side 90%+; 65c stop |
| `wait_model_exit70` | wait_model, but sells when the model drops below 70% instead of at a price stop |
| `wait_model_60c_80` | wait_model with a 60c stop, and the model only has to give 80%+ |

**Adapts to conditions, or skips swingy markets**

| Strat | What it does |
|---|---|
| `adaptive` | changes its entry price, wait and stop with market conditions, news times and coin jumps |
| `adaptive_wide_stop` | adaptive, with every stop 10c lower |
| `calm_only` | buys at 81-95c in the last 3 min, but skips markets that swung over 15c in the last minute; 65c stop |
| `calm_only_wait10` | calm_only, but the price must hold for 10 seconds; 60c stop |

**Baseline family** (from the first rounds)

| Strat | What it does |
|---|---|
| `baseline` | buys a side at 81-95c in the last 3 min; 70c stop |
| `no_stop` | baseline with no stop loss: holds every trade to the end |
| `max_90` | baseline, but never pays over 90c |
| `last_90s_nostop` | baseline, but only buys in the last 90 seconds, with no stop loss |
| `smart_size` | baseline, but bets 7.5-8% on risky trades and 10-12% on safe ones |
| `avoid_news` | baseline, but skips weekday news and market-open times (8:20-8:50, 9:20-9:50, 1:50-2:20, 3:50-4:10 New York) |

**New ideas**

| Strat | What it does |
|---|---|
| `last30_95` | last 30 seconds: buys a side the model gives 95%+ if it costs 97c or less, and holds |
| `last30_97` | last 30 seconds: buys a side the model gives 97%+ if it costs 95c or less, and holds |
| `streak3_ends` | the coin finished the same way 3 markets in a row: early in the next one, bets on the other side at 35-60c and holds |
| `leader_early` | buys the leading side at 70-80c with 7 to 3 minutes left; 50c stop |

`adaptive` counts warning points each time it looks: price swing over 15c in the last minute (1) or over 30c (2), a weekday report or market-open time (1), a sudden coin jump (1), and a gap of more than 1.5c between the buy and sell price (1). The news times are fixed New York times; it does not read headlines.

| Points | Buys at | Price must hold | Stop |
|---|---|---|---|
| 0 | 78-95c | 10s | 30c below entry |
| 1 | 81-95c | 15s | 35c below entry |
| 2+ | no trade | | |

`adaptive_wide_stop` uses 40c and 45c below entry instead.

`streak3_ends` needs the results of the last three markets. The bot saves every result itself, and looks up the ones that finished between two runs. If one is missing, it doesn't bet.

To add or change a strat, edit the `strategies` list at the bottom of `config.json`. To start everyone at $1,000 again, change `round` in `config.json`: balances are kept in `data/<round>/`, so the old ones stay. Results of removed strats are in `data/` (rounds 1 and 2 and older test runs; runs 3-5 had data bugs, so don't trust them).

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

`python backtest.py` replays all of it through every strat in `config.json`. Each starts with $1,000 and bets 10% of the cash it has at that moment, fees included, using the same entry and exit code as the live bot. It prints:

1. **Results**: trades, win rate, end balance, biggest drop, and the same strategy started fresh on only the first 60% or last 40% of the time.
2. **Model accuracy**: when the model says 80-90% YES, how often YES really won, next to Kalshi's own price.

Prices are saved once a second, so quick dips in between are missing. The backtest corrects for that, and for real fills being a little worse than the best price, using what round 1 of the live test showed. It still tends to come out higher than live trading. The six were also picked using the Dec 21-24 markets, so only markets recorded later are a fair test.

```
python backtest.py --series KXBTC15M     # Bitcoin only
python backtest.py --trades wait_10s     # every trade one strategy made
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

Each version's folder (`data/round3/baseline/` and so on) holds:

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
