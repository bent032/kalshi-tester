# Kalshi 15-min paper trading bot

Paper money only. The bot reads Kalshi's public market data (no API key, no account needed) and keeps a pretend balance. No real orders are ever sent.

## 4 versions tested side by side

Each version has its own $1,000 paper balance and its own folder in `data/`. They all watch the same markets at the same time. Each one changes just one rule from the baseline:

| Version | What's different |
|---|---|
| `baseline` | 81c entry, 95c max, 65c stop loss, enters in the last 3 min |
| `no_stop` | no stop loss: holds every trade until the market ends |
| `max_90` | 90c max entry instead of 95c |
| `last_90s` | only enters in the last 90 seconds |

To add or change a version, edit the `strategies` list at the bottom of `config.json`. `python bot.py --report` prints a comparison table. The first night's results (old rules) are in `data/run1_archive/`.

## Base rules (all editable in `config.json`)

| Setting | Default | Meaning |
|---|---|---|
| `series` | `["KXBTC15M"]` | Markets to watch. Add more later, e.g. `"KXETH15M"`, `"KXSOL15M"` |
| `entry_window_seconds` | 180 | Only trade in the last 3:00 of each 15-min market |
| `entry_cutoff_seconds` | 30 | Don't open new trades with under 0:30 left |
| `entry_threshold_cents` | 81 | Buy Yes or No when its price is ≥ 81¢ |
| `max_entry_price_cents` | 95 | Skip if it's above this (too little upside) |
| `stop_loss_cents` | 65 | Sell right away if your side's bid drops below 65¢ |
| `stake_fraction` | 0.10 | Each trade uses 10% of the paper balance |
| `check_interval_seconds` | 1 | How often to re-check prices while waiting to enter |
| `position_check_interval_seconds` | 1 | How often to check the stop loss while holding |
| `starting_paper_balance` | 1000 | Fake starting money |
| `include_fees` | true | Charges Kalshi's taker fee so results are realistic |
| `daily_loss_limit_fraction` | 0.15 | Stop for the day after losing 15% |
| `max_consecutive_losses` | 3 | Pause after 3 losses in a row (restart with `--resume`) |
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

Paper fills are optimistic. The bot assumes it buys at the ask and sells at the bid, filling the full amount instantly. Real orders can fill partly or at a worse price, especially when the market moves fast near the close. A sudden drop can also skip right past 65¢, and the real sale would happen lower. The report counts trades that lost at settlement separately so you can see how often that happens.
