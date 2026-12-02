"""Three-candle FVG signals with an optional Wilder ATR filter."""

from decimal import Decimal

try:
    from .sharp_backtest import MINUTE, replay_order
except ImportError:
    from sharp_backtest import MINUTE, replay_order

ATR_PERIODS = (10, 15, 20, 30, 50)
ATR_MULTIPLIER = Decimal("1.5")
TARGET_PERCENTS = tuple(range(50, 201, 25))
ENTRY_MODES = {"midpoint": "FVG midpoint", "third-low": "Candle 3 low"}


def wilder_atr(bars, period, step=MINUTE):
    """Seed with mean(TR, period), then RMA; restart after missing candles.

    TR = max(high-low, abs(high-previous close), abs(low-previous close)).
    A segment's first TR is high-low. None means the seed is not ready.
    Each value uses only candles through that index, including that candle.
    """
    if period < 1 or step <= 0:
        raise ValueError("ATR period and candle step must be positive.")
    values, seed = [], []
    previous = average = None
    for candle in bars:
        time, _, high, low, close = candle
        if previous is None or time - previous[0] != step:
            seed, average = [], None
            true_range = high - low
        else:
            true_range = max(high - low, abs(high - previous[4]), abs(low - previous[4]))
        if average is None:
            seed.append(true_range)
            if len(seed) == period:
                average = sum(seed, Decimal(0)) / period
        else:
            average = (average * (period - 1) + true_range) / period
        values.append(average)
        previous = candle
    return values


def backtest_atr(bars, times, prices, start, end, atr_period, expiration,
                 replayer=None, step=MINUTE, target_percent=100, entry_mode="midpoint"):
    """Trade bullish gaps from the midpoint or candle 3 low.

    FVG is the positive wick-to-wick gap between candles 1 and 3 in either
    direction. ATR is measured at candle 2, never candle 3 or a future bar.
    Earlier candles contribute only to ATR, not to the three-candle pattern.
    Expiration is measured in candles starting at the close of candle 3.
    """
    if atr_period is not None and atr_period not in ATR_PERIODS:
        raise ValueError("ATR period must be None, 10, 15, 20, 30 or 50.")
    if entry_mode not in ENTRY_MODES:
        raise ValueError("Entry mode must be midpoint or third-low.")
    if expiration < 1 or step <= 0 or not 50 <= target_percent <= 200:
        raise ValueError("Expiration in candles and step must be positive, and target must be 50–200%.")
    averages = wilder_atr(bars, atr_period, step) if atr_period is not None else None
    orders, invalid, warmup = [], 0, 0
    for index in range(2, len(bars)):
        first, middle, third = bars[index-2:index+1]
        if first[0] < start or third[0] + step > end:
            continue
        if middle[0] - first[0] != step or third[0] - middle[0] != step:
            continue
        average = None
        if averages is not None:
            average = averages[index-1]
            if average is None:
                warmup += 1
                continue
            if average <= 0 or middle[2] - middle[3] < ATR_MULTIPLIER * average:
                continue
        _, opening, high, low, close = middle
        candle_range, body = high - low, abs(close - opening)
        upper, lower = high - max(opening, close), min(opening, close) - low
        bullish_gap = third[3] - first[2]
        fvg = max(Decimal(0), bullish_gap, first[3] - third[2])
        if (candle_range <= 0 or body <= 0
                or 100 * body < 80 * candle_range
                or 100 * upper > 10 * candle_range
                or 100 * lower > 10 * candle_range
                or 100 * fvg < 50 * body):
            continue
        if bullish_gap <= 0:
            invalid += 1
            continue
        entry = third[3] if entry_mode == "third-low" else first[2] + fvg / 2
        stop = first[3]
        target = entry + fvg * target_percent / 100
        active = third[0] + step
        order = (replayer or replay_order)(entry, stop, target, active,
                                          active + expiration * step, end, times, prices)
        order.update(i=index, side="Green" if close > opening else "Red",
                     atr=float(average) if average is not None else None,
                     range_c2=float(candle_range),
                     body_c2=float(body), upper_wick_c2=float(upper),
                     lower_wick_c2=float(lower), fvg=float(fvg),
                     fvg_low=float(first[2]), fvg_high=float(third[3]), fvg_direction="Bullish")
        orders.append(order)
    return dict(entry_mode=entry_mode, atr_period=atr_period, target_percent=target_percent,
                atr_multiplier=float(ATR_MULTIPLIER) if atr_period is not None else None,
                orders=orders, invalid=invalid, warmup=warmup)


if __name__ == "__main__":
    try:
        from .market_backtest import main
    except ImportError:
        from market_backtest import main
    main()
