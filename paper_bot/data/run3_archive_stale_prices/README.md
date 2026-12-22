# Run 3 (Dec 21, 3:38pm-9:08pm New York): DO NOT TRUST THESE RESULTS

Two bugs made this run's profits and losses wrong:

1. Kalshi's market summary (GET /markets) only refreshes prices about every 15 seconds.
   The bot made decisions on those old prices, but filled trades from the live order book.
   That created fake wins (lag_scalp "+$9,200") and fake losses.
2. The coin-price model used momentum and was far too confident (often 0% or 100%).

The coin prices (spot column) and market results ARE accurate, and were used to
re-tune the model: with momentum off, its accuracy roughly matched Kalshi's own prices.
