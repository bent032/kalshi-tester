# Kalshi weather paper bot

Paper money only. The bot reads public data and has no Kalshi account, API key or order code.
It bets on daily high temperature markets, with $1,000 per strat, 10% of its cash per bet, one bet
per city per day, and a stop at 100 trades. Bets are held until Kalshi settles them.

| Strat | Rule |
|---|---|
| `forecast` | Turns the National Weather Service blended forecast into a chance for each range. Buys when that chance beats the price by 10¢ or more after fees, up to 9am on the day. |
| `late_day` | From 4pm, reads the high so far from the official climate report. Buys that range at 95¢ or less if no later reading beat it and the rest of the day is forecast at least 2°F cooler. |

Ten more strats are in `strats.py`. `run` in `config.json` lists the strats that trade.

| Strat | Rule |
|---|---|
| `too_hot_already` | Buys No on a range the temperature has already passed. |
| `peak_passed` | After 2pm, buys the range of the day's top reading once it is 3°F cooler and 2 hours have gone by. |
| `morning_low` | 8am to noon, buys the range of the low so far once it is 4°F warmer (daily-low markets). |
| `afternoon_favorite` | 3 to 5pm, buys the top range at 70 to 95¢. |
| `fade_longshots` | Evening before to 9am, buys No on a range priced at 10¢ or less. |
| `forecast_change` | Buys the forecast's top range when a new forecast moves 2°F or more. |
| `forecast_agrees` | Buys the favorite at 25 to 60¢ when the forecast picks the same range. |
| `far_from_forecast` | Buys No on ranges priced 10 to 35¢ that the forecast gives 4% or less. |
| `patient_favorite` | Posts an offer 3¢ under the asking price on a 50 to 85¢ favorite and waits until noon. |
| `follow_the_move` | 10am to 6pm, buys a range that rose 15¢ or more in two hours. |

Hours are local standard time, because the official weather day ignores daylight saving.

- **Settings:** `config.json`. Changing `round` restarts both strats at $1,000.
- **Forecast spread:** `bias_f`, `sd_scale` and `extra_sd_f` were fitted on forecasts for Nov 9 to Dec 11,
  2026 against official readings at 24 stations. They come from about one month of late fall, so refit them
  as seasons change. Daily lows were left out because the forecast missed them by much more.
- **Fills:** buys only from offers really on the order book, cheapest first, and skips a bet when less than half
  the stake can be filled.
- **Results:** `weather-results` branch: `paper_state.json` and `trades.csv` per strat, `health.json`, and
  a price record every 30 minutes for later backtests.

```
python bot.py --once      # one pass
python bot.py --report    # balances
python -m unittest        # offline tests
```

## Backtest before launch (Nov 9 to Dec 25, 2026)

The forecast strat had no edge. Kalshi's prices predicted the high much better than the forecast did, and
the strat lost about 26 cents per $1 bet. The late-day strat found few bets, too few to judge.

All 10 strats in `strats.py` lost money over Nov 8 to Dec 24 ($1,000 start, 10% bets, hourly prices).
`fade_longshots` came closest to breaking even before the extra cost of a 1¢ worse price.
