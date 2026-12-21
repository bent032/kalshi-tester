# Kalshi 15-min paper trading bot

Paper money only. The bot reads Kalshi's public market data (no API key, no account needed) and keeps a pretend balance. No real orders are ever sent.

## 5 versions tested side by side

Each version has its own $1,000 paper balance and its own folder in `data/`. They all trade Bitcoin, Ethereum and Solana 15-min markets at the same time. Each one changes just one rule from the baseline:

| Version | What's different |
|---|---|
| `baseline` | 81c entry, 95c max, 70c stop loss, enters in the last 3 min |
| `no_stop` | no stop loss: holds every trade until the market ends |
| `max_90` | 90c max entry instead of 95c |
| `last_90s` | only enters in the last 90 seconds |
| `last_90s_nostop` | last 90 seconds and no stop loss |

To add or change a version, edit the `strategies` list at the bottom of `config.json`. `python bot.py --report` prints a comparison table. Earlier results (old rules) are in `data/run1_archive/` and `data/run2_archive/`.

## Price recording and backtesting

While it runs, the bot also saves every 15-min market's prices (all 3 coins) once a second (`data/prices/prices_*.csv.gz`), plus how each market ended (`data/prices/results.csv`). It keeps recording even when every version is paused.

`python backtest.py` replays all of that through 192 rule combinations: stop loss (none/65/70/75), entry window (180/90/60 seconds), max entry (90/95), entry price (81/85), hold (0 or 10 seconds) and calm (off or 15c).

- **hold**: the price has to stay qualified this many seconds before buying, so the bot doesn't buy a quick spike.
- **calm**: skip the market if the price swung more than this many cents in the last 60 seconds. Each combination puts $100 per trade, with fees included, and the results are ranked by P&L. Every GitHub run prints this table at the end. Options:

```
python backtest.py --stops 65,70,75,none --windows 180,90 --caps 95 --entries 81,85
python backtest.py --trades "stop70 win90 cap95 entry81"    # list that combo's trades
```

## Base rules (all editable in `config.json`)

| Setting | Default | Meaning |
|---|---|---|
| `series` | BTC, ETH, SOL | Markets to watch. Add more later, e.g. `"KXETH15M"`, `"KXSOL15M"` |
| `entry_window_seconds` | 180 | Only trade in the last 3:00 of each 15-min market |
| `entry_cutoff_seconds` | 30 | Don't open new trades with under 0:30 left |
| `entry_threshold_cents` | 81 | Buy Yes or No when its price is ≥ 81¢ |
| `max_entry_price_cents` | 95 | Skip if it's above this (too little upside) |
| `stop_loss_cents` | 70 | Sell right away if your side's bid drops below 70¢ |
| `stake_fraction` | 0.10 | Each trade uses 10% of the paper balance |
| `check_interval_seconds` | 1 | How often to re-check prices while waiting to enter |
| `position_check_interval_seconds` | 1 | How often to check the stop loss while holding |
| `starting_paper_balance` | 1000 | Fake starting money |
| `include_fees` | true | Charges Kalshi's taker fee so results are realistic |
| `daily_loss_limit_fraction` | 0 (off) | Stop for the day after losing this share (e.g. 0.15) |
| `max_consecutive_losses` | 0 (off) | Pause after this many losses in a row (restart with `--resume`) |
| `stop_after_trades` | 100 | End the test after 100 closed trades |

Rules that aren't in the table: the bot makes one trade per market and never re-enters, even after a stop loss. It skips the market if both sides show ≥ 81¢. If it can't reach Kalshi, it stops trading and tries again.

## Run it

On your computer (Python 3.9+, nothing to install):

```
python bot.py              # run until 100 trades or Ctrl+C
python bot.py --report     # see results
python bot.py --resume     # continue after a 3-loss pause
python bot.py --reset      # wipe the paper account and start over
python -m unittest -v      # offline tests
```

On GitHub: push this folder to your repo. Go to **Actions → Kalshi paper bot → Run workflow**. Each run lasts about 5h40m and saves `data/` back to the repo. The schedule then starts a new run every 6 hours, which carries on with the same balance.

## Output files

Each version's folder (`data/baseline/`, `data/no_stop/` and so on) holds:

- `trades.csv`: every closed trade with side, entry, exit, how it exited (win, stop loss, or loss at settlement), P&L, and balance.
- `decisions.csv`: every check the bot made and why it waited, bought, skipped, or sold.
- `paper_state.json`: the current paper balance and open positions.

## Paper vs. real

Paper fills are optimistic. The bot assumes it buys at the ask and sells at the bid, filling the full amount instantly. Real orders can fill partly or at a worse price, especially when the market moves fast near the close. A sudden drop can also skip right past the stop, and the real sale would happen lower. The report counts trades that lost at settlement separately so you can see how often that happens.
