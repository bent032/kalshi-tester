"""The 10 extra weather strats. The live bot and the backtest both call these same functions.

Each takes a View of one city-day and returns (market, side, highest price to pay, why) or None.
Prices are in cents. `hour` counts from local midnight in standard time, so -6 is 6pm the evening
before. Rules were written down before the first backtest; change them only on new data."""


class View:
    """One city, one day, at one moment."""
    def __init__(self, kind, hour, markets, wins, chances=None, prev_mean=None, mean=None,
                 forecast_age=None, top=None, low=None, now_temp=None, since_top=None, earlier=None):
        self.kind, self.hour, self.markets, self.wins = kind, hour, markets, wins
        self.chances = chances              # {temperature: chance} from the forecast
        self.mean, self.prev_mean, self.forecast_age = mean, prev_mean, forecast_age   # F, F, hours
        self.top, self.low, self.now_temp, self.since_top = top, low, now_temp, since_top
        self.earlier = earlier or {}        # {ticker: yes ask two hours ago}

    def chance(self, m):
        return sum(p for t, p in self.chances.items() if self.wins(m, t))

    def range_with(self, temp):
        return next((m for m in self.markets if self.wins(m, temp)), None)

    def favorite(self):
        return max((m for m in self.markets if m["ask"] is not None), key=lambda m: m["ask"], default=None)


def ok(price, lo, hi):
    return price is not None and lo <= price <= hi


def no_price(m):
    return 100 - m["bid"] if m["bid"] else None


def too_hot_already(v):
    if v.kind != "high" or v.hour < 10 or v.top is None:
        return None
    dead = [m for m in v.markets if m.get("cap_strike") is not None and v.top > m["cap_strike"] and
            ok(no_price(m), 10, 97)]
    m = min(dead, key=no_price, default=None)
    return m and (m, "no", 97, f"already reached {v.top}F")


def peak_passed(v):
    if v.kind != "high" or not 14 <= v.hour < 22 or v.top is None or v.since_top is None:
        return None
    m = v.range_with(v.top)
    if v.since_top >= 2 and v.now_temp <= v.top - 3 and m and ok(m["ask"], 10, 95):
        return m, "yes", 95, f"top so far {v.top}F, now {v.now_temp}F"


def morning_low(v):
    if v.kind != "low" or not 8 <= v.hour <= 12 or v.low is None:
        return None
    m = v.range_with(v.low)
    if v.now_temp >= v.low + 4 and m and ok(m["ask"], 10, 95):
        return m, "yes", 95, f"low so far {v.low}F, now {v.now_temp}F"


def afternoon_favorite(v):
    m = v.favorite()
    if v.kind == "high" and 15 <= v.hour <= 17 and m and ok(m["ask"], 70, 95):
        return m, "yes", 95, "afternoon favorite"


def fade_longshots(v):
    if v.kind != "high" or not -6 <= v.hour <= 9:
        return None
    m = max((m for m in v.markets if m["ask"] and m["ask"] <= 10 and (m["bid"] or 0) >= 3),
            key=lambda m: m["bid"], default=None)
    return m and (m, "no", 97, "longshot at 10c or less")


def forecast_change(v):
    if v.kind != "high" or v.hour >= 12 or v.prev_mean is None or v.forecast_age > 3:
        return None
    m = v.range_with(max(v.chances, key=v.chances.get))
    if abs(v.mean - v.prev_mean) >= 2 and m and ok(m["ask"], 10, 60):
        return m, "yes", 60, f"forecast moved from {v.prev_mean}F to {v.mean}F"


def forecast_agrees(v):
    if v.kind != "high" or not -9 <= v.hour <= 9 or not v.chances:
        return None
    m = v.favorite()
    if m and ok(m["ask"], 25, 60) and m is max(v.markets, key=v.chance):
        return m, "yes", 60, "forecast and Kalshi pick the same range"


def far_from_forecast(v):
    if v.kind != "high" or not -9 <= v.hour <= 9 or not v.chances:
        return None
    m = max((m for m in v.markets if ok(m["bid"], 10, 35) and v.chance(m) <= .04),
            key=lambda m: m["bid"], default=None)
    return m and (m, "no", 90, f"forecast gives it {v.chance(m):.0%}")


def patient_favorite(v):
    """Post an offer 3c under the asking price and wait. The caller handles the waiting."""
    m = v.favorite()
    if v.kind == "high" and -6 <= v.hour <= 6 and m and ok(m["ask"], 50, 85):
        return m, "yes", m["ask"] - 3, "patient order on the favorite"


def follow_the_move(v):
    if v.kind != "high" or not 10 <= v.hour <= 18:
        return None
    up = [m for m in v.markets if ok(m["ask"], 40, 90) and v.earlier.get(m["ticker"]) is not None
          and m["ask"] - v.earlier[m["ticker"]] >= 15]
    m = max(up, key=lambda m: m["ask"] - v.earlier[m["ticker"]], default=None)
    return m and (m, "yes", 90, f"up from {v.earlier[m['ticker']]:g}c two hours ago")


STRATS = {f.__name__: f for f in (too_hot_already, peak_passed, morning_low, afternoon_favorite,
          fade_longshots, forecast_change, forecast_agrees, far_from_forecast, patient_favorite,
          follow_the_move)}
PATIENT = {"patient_favorite": 12}   # strats that post an offer, and the hour it is cancelled
