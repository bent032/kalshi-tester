# Run 5 (Dec 21, 10:36-11:14pm New York): test run, no trades

The batch order-book request was sent as ?tickers=A,B,C but Kalshi needs ?tickers=A&tickers=B.
The reply was useless, the bot did not notice, so almost no live prices arrived and the
require-live rule (correctly) blocked every trade. Fixed: repeated parameters, replies are
checked, and the bot switches to one request per market if a batch reply is unusable.
