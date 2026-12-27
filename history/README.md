# Past 15-minute markets

Three months of Kalshi's Bitcoin, Ethereum and Solana 15-minute markets (Sep 27 to Dec 26, 2026), for backtests. The data is on the [`history-data`](https://github.com/bent032/kalshi-tester/tree/history-data) branch.

| Folder | What's in it |
|---|---|
| `markets/` | every market: target, final average, result, contracts traded |
| `minutes/` | Kalshi's bid and ask for every minute of every market |
| `last5/` | every trade in the last 5 minutes, summed up per second |
| `first10/` | the same for the first 10 minutes |
| `coins/` | the coin's price every second (Binance, in USDT) |

- `download.py` gets the Kalshi data. The "Download past markets" workflow runs it, and starts itself again until everything is there.
- `coins.py` gets the coin prices.

Checks on Dec 25: 99% of the trade prices were within 1c of the prices our own bot recorded that second, and the coin prices gave the right result for all 288 markets.

Trades show the price someone really paid, not how many contracts were on offer. Seconds without a trade have no price, so carry the last one forward or use the minute prices.

## Backtesting on it

```
git clone --depth 1 --branch history-data https://github.com/bent032/kalshi-tester.git history_data
python history/backtest_history.py --data history_data
```

`markets.py` rebuilds the bid, the ask and the model's odds for every second, and `backtest_history.py` runs the live bot's own rules on them. Checked on 472 Ethereum and Solana markets that our bot also recorded: the rebuilt prices were 0.4c off on average, and the strats made about the same trades as on our own recordings.
