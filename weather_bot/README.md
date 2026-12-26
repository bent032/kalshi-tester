# Kalshi weather paper bot

Paper money only. The bot reads public data and has no Kalshi account, API key or order code.
It bets on daily high temperature markets, with $1,000 per strat, 10% of its cash per bet, one bet
per city per day, and a stop at 100 trades. Bets are held until Kalshi settles them.

| Strat | Rule |
|---|---|
| `forecast` | Turns the National Weather Service blended forecast into a chance for each range. Buys when that chance beats the price by 10¢ or more after fees, up to 9am on the day. |
| `late_day` | From 4pm, reads the high so far from the official climate report. Buys that range at 95¢ or less if no later reading beat it and the rest of the day is forecast at least 2°F cooler. |

Hours are local standard time, because the official weather day ignores daylight saving.

- **Settings:** `config.json`. Changing `round` restarts both strats at $1,000.
- **Forecast spread:** `bias_f`, `sd_scale` and `extra_sd_f` were fitted on forecasts for Nov 9 to Dec 11,
  2026 against official readings at 24 stations. They come from about one month of late fall, so refit them
  as seasons change. Daily lows were left out because the forecast missed them by much more.
- **Fills:** buys at the asking price, and never more contracts than are offered at that price.
- **Results:** `weather-results` branch: `paper_state.json` and `trades.csv` per strat, `health.json`, and
  a price record every 30 minutes for later backtests.

```
python bot.py --once      # one pass
python bot.py --report    # balances
python -m unittest        # offline tests
```
