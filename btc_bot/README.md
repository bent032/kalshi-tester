# Kalshi hourly and daily BTC paper bot

Paper money only. The bot reads public data and has no Kalshi account, API key or order code.
It bets on "Bitcoin above $X at this time" (Kalshi series `KXBTCD`). The 5pm New York market is the daily
one; every other hour is an hourly one. Each strat has its own $1,000. The daily strats bet 20% of their cash and the hourly ones 10%. Each makes at most
one bet per market time, and holds until Kalshi settles.

**30-day test:** round 2 started from $1,000 on Dec 27, 2026, with no trade limit. The last bets are placed before
8pm New York time on Jan 26, 2027 (`last_bet_before`). Round 1 (Dec 27, 100-trade limit) is kept in `round1/`.

| Strat | Market | Rule |
|---|---|---|
| `day_favorite` | daily | 11am to 4pm: buys the first side priced 80 to 90¢. |
| `day_favorite_patient` | daily | 11am to 3pm: offers to buy at the best bid, 80 to 90¢, and waits for someone to sell. No fee. |
| `day_safe` | daily | 11am to 3pm: buys the first side priced 90 to 97¢. |
| `day_dip` | daily | noon to 4pm: buys a side at 75 to 90¢ that cost at least 8¢ more an hour ago. |
| `day_two_ways` | daily | 11am to 4pm: buys a Yes and a No, both 80 to 90¢. Both win if Bitcoin ends between the two prices. Counts as one bet. |
| `day_calm` | daily | `day_favorite`, only when Bitcoin moved less in the last hour than over the last 4. |
| `day_far` | daily | 11am to 4pm: buys a side at 80 to 95¢ when Bitcoin is at least 1% past the market's price. |
| `day_steady` | daily | noon to 4pm: buys a side at 80 to 95¢ that stayed above 75¢ for two hours. |
| `hour_safe` | hourly | 25 to 10 minutes before the end: buys the first side priced 95 to 98¢. |
| `hour_hot` | hourly | 25 to 4 minutes before the end: buys the first side priced 80 to 97¢, only while Bitcoin is moving more than it did over the last 4 hours. |

Times are New York. When several prices fit, it takes the one traded most in the last minute.

- **Settings:** `config.json`. Changing `round` restarts every strat at $1,000.
- **Fills:** buys only what is really on the order book, up to 1¢ above the asking price. A posted offer
  counts as taken only after someone trades at a worse price than ours.
- **Results:** `btc-results` branch: `README.md` has the balances, plus `paper_state.json` and `trades.csv`
  per strat.

```
python bot.py --once      # one pass
python bot.py --report    # balances
python -m unittest        # offline tests
```

## Backtest (minute-by-minute Kalshi prices, $1,000 start, 10% bets, fees included)

About 150 rules were tried on practice weeks (Aug 2 to Sep 29 for daily, Nov 14 to Dec 8 for both). The numbers
below are from other weeks: daily Sep 30 to Nov 13 and Dec 9 to 26, hourly part of Oct 21 to Nov 13
and Dec 9 to 26. "1¢ worse" pays 1¢ more on every bet.

| Strat | Practice balance | Bets | Won | Balance | 1¢ worse |
|---|---|---|---|---|---|
| `day_favorite_patient` | $1,893 | 62 | 96.8% | $2,558 | $2,352 |
| `day_favorite` | $2,169 | 62 | 93.5% | $1,768 | $1,640 |
| `day_dip` | $2,448 | 57 | 89.5% | $1,870 | $1,734 |
| `day_two_ways` | $1,604 | 62 | 82.3% | $1,481 | $1,376 |
| `day_calm` | $2,416 | 62 | 90.3% | $1,407 | $1,310 |
| `day_far` | $1,412 | 54 | 94.4% | $1,190 | $1,124 |
| `day_steady` | $1,674 | 61 | 93.4% | $1,166 | $1,094 |
| `day_safe` | $1,321 | 62 | 96.8% | $1,155 | $1,085 |
| `hour_hot` | $947 | 334 | 93.4% | $2,650 | $1,856 |
| `hour_safe` | $1,711 | 621 | 97.3% | $1,699 | $931 |

- The daily favorites are the strongest: 80 to 90¢ sides won clearly more often than their price
  when bought from 6.5 to 4 hours before the end, but not when starting 3, 7, 9 or 10 hours before. The daily strats often bet on the same move, so they win and lose together.
- The hourly strats are thin. `hour_safe` loses money if fills are 1¢ worse, and `hour_hot` lost a little in
  the practice weeks and was added after its results on the other weeks were seen.
- What lost: buying cheap long shots, betting on a Bitcoin price model against Kalshi's price, trading price
  gaps between the range markets and the above/below markets, and buying daily sides at 55 to 80¢ overnight.
- Stop losses from 30 to 80¢: none beat holding in both sets of weeks.
- Adaptive versions (learning the best price range, copying the best recent strat, warning points, changing the
  bet size) did not beat plain `day_favorite` in both sets of weeks at the same average bet size.
