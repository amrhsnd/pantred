"""Build the BTCUSDT Binance USD-M futures 5-minute FVG backtest report."""

import argparse
from bisect import bisect_left
import csv
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path

try:
    from .sharp_backtest import MINUTE, NOTIONAL, ROOT
    from .trade_preview import preview
    from .fetch_binance import validate_funding
    from .only3_atr import ATR_PERIODS, ENTRY_MODES, TARGET_PERCENTS, backtest_atr
except ImportError:
    from sharp_backtest import MINUTE, NOTIONAL, ROOT
    from trade_preview import preview
    from fetch_binance import validate_funding
    from only3_atr import ATR_PERIODS, ENTRY_MODES, TARGET_PERCENTS, backtest_atr

BINANCE_RATE = Decimal("0.001")
FUTURES_MAKER = Decimal("0.0002")
FUTURES_TAKER = Decimal("0.0005")
INTERVAL = "5m"
STEP = 5 * MINUTE


class CandleReplay:
    """Conservative OHLC execution; never infer an unknown intrabar trade path."""

    def __init__(self, bars, market="spot", funding=None, step=MINUTE):
        self.bars = bars
        self.times = [bar[0] for bar in bars]
        if market not in ("spot", "usdm"):
            raise ValueError("Unknown execution market.")
        if market == "usdm" and funding is None:
            raise ValueError("Futures replay requires historical funding records.")
        self.step = step
        self.market = market
        self.funding = funding or []

    def __call__(self, entry, stop, target, active, expiry, end, _times, _prices):
        result = dict(entry=float(entry), stop=float(stop), target=float(target),
                      fill=None, exit=None, pnl=None, gross=None, fees=0, reason=None,
                      ambiguous=False, status="Expired" if expiry <= end else "Pending")
        futures = self.market == "usdm"
        if futures:
            result.update(funding=0, funding_events=0, funding_ambiguous=False, entry_liquidity=None)
        filled = False
        for index in range(bisect_left(self.times, active), len(self.bars)):
            time, opening, high, low, close = self.bars[index]
            if time >= end:
                break
            just_filled = False
            if not filled:
                if time >= expiry:
                    break
                if low > entry:
                    continue
                filled = just_filled = True
                entry_rate = (FUTURES_TAKER if time == active and opening <= entry else FUTURES_MAKER) if futures else BINANCE_RATE
                entry_fee = NOTIONAL * entry_rate
                result.update(fill=time, status="Open", fees=float(entry_fee))
                if futures:
                    result["entry_liquidity"] = "Taker" if entry_rate == FUTURES_TAKER else "Maker"
            stopped = low <= stop
            touched_target = high >= target
            # When the bar starts above entry, its high can precede the fill.
            target_known_after_fill = not just_filled or opening <= entry or close >= target
            if touched_target and (stopped or not target_known_after_fill):
                result["ambiguous"] = True
            if not stopped and not (touched_target and target_known_after_fill):
                continue
            exit_price = min(opening, stop) if stopped else target
            before_fee_notional = NOTIONAL * exit_price / entry
            gross = before_fee_notional - NOTIONAL
            if futures:
                fees = entry_fee + before_fee_notional * (FUTURES_TAKER if stopped else FUTURES_MAKER)
                net = gross - fees
            else:
                # Spot buy fees reduce received BTC; sell only net BTC.
                sell_notional = before_fee_notional * (1 - BINANCE_RATE)
                fees = before_fee_notional * BINANCE_RATE + sell_notional * BINANCE_RATE
                net = sell_notional * (1 - BINANCE_RATE) - NOTIONAL
            result.update(exit=time, out=float(exit_price), gross=float(gross),
                          fees=float(fees), pnl=float(net), reason="Stop" if stopped else "Target",
                          status="Win" if net > 0 else "Loss" if net < 0 else "Flat")
            break
        if futures and filled:
            cashflow = Decimal(0)
            possible_end = min(result["exit"] + self.step, end) if result["exit"] is not None else end
            for event in self.funding:
                timestamp = int(event["fundingTime"])
                if not result["fill"] <= timestamp < possible_end:
                    continue
                rate, mark = Decimal(event["fundingRate"]), Decimal(event["markPrice"])
                uncertain = (timestamp < result["fill"] + self.step
                             or (result["exit"] is not None and timestamp >= result["exit"]))
                if uncertain:
                    result["funding_ambiguous"] = True
                    # With unknown intrabar ordering, include possible charges,
                    # and credit receipts only when the position is definitely open.
                    if rate < 0:
                        continue
                cashflow -= NOTIONAL / entry * mark * rate
                result["funding_events"] += 1
            result["funding"] = float(cashflow)
            if result["pnl"] is not None:
                net += cashflow
                result.update(pnl=float(net), status="Win" if net > 0 else "Loss" if net < 0 else "Flat")
        return result


def load_futures(folder):
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if manifest["market"] != "usdm" or manifest["symbol"] != "BTCUSDT":
        raise ValueError("Expected Binance USD-M BTCUSDT futures data.")
    metadata = next((item for item in manifest["results"] if item["timeframe"] == INTERVAL), None)
    if metadata is None:
        raise ValueError(f"Missing {INTERVAL} candles in the futures manifest.")
    path = folder / metadata["file"]
    if hashlib.sha256(path.read_bytes()).hexdigest() != metadata["sha256"]:
        raise ValueError(f"CSV checksum mismatch: {path}")
    with path.open(newline="", encoding="utf-8") as source:
        rows = list(csv.DictReader(source))
    bars = [(int(row["open_time_ms"]), *[Decimal(row[key]) for key in ("open", "high", "low", "close")])
            for row in rows]
    start, end = [int(datetime.fromisoformat(manifest[key]).timestamp()) * 1000
                  for key in ("start_inclusive", "end_exclusive")]
    if (len(bars) != metadata["rows"] or len(bars) * STEP != end - start
            or any(bar[0] != start + index * STEP for index, bar in enumerate(bars))):
        raise ValueError(f"Incomplete {INTERVAL} Binance futures candles.")
    if any(row["symbol"] != "BTCUSDT" or row["timeframe"] != INTERVAL for row in rows):
        raise ValueError("CSV market/interval does not match its manifest.")
    return bars, start, end, manifest, metadata["sha256"]


def load_funding(folder, manifest, start, end):
    metadata = manifest["funding"]
    path = folder / metadata["file"]
    if hashlib.sha256(path.read_bytes()).hexdigest() != metadata["sha256"]:
        raise ValueError("Funding file checksum mismatch.")
    rows = json.loads(path.read_text(encoding="utf-8"))
    if len(rows) != metadata["rows"]:
        raise ValueError("Funding record count does not match the manifest.")
    validate_funding(rows, "BTCUSDT", start, end)
    return rows


def summarize(run):
    orders = run["orders"]
    closed = [order["pnl"] for order in orders if order["pnl"] is not None]
    gains = sum(net for net in closed if net > 0)
    losses = -sum(net for net in closed if net < 0)
    gross = sum(order["gross"] or 0 for order in orders)
    fees = sum(order["fees"] for order in orders)
    funding = sum(order["funding"] for order in orders)
    return {
        **{key: value for key, value in run.items() if key != "orders"},
        "orders": len(orders),
        "filled": sum(order["fill"] is not None for order in orders),
        "closed": len(closed),
        "wins": sum(net > 0 for net in closed),
        "losses": sum(net < 0 for net in closed),
        "profit_factor": gains / losses if losses else "Infinity" if gains else None,
        "ambiguous": sum(order["ambiguous"] for order in orders),
        "funding_ambiguous": sum(order["funding_ambiguous"] for order in orders),
        "gross": gross,
        "fees": fees,
        "funding": funding,
        "net": gross - fees + funding,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--futures-dir", type=Path,
                        default=ROOT / "data/raw/binance-futures/BTCUSDT/2026-10-24_2026-11-23")
    parser.add_argument("--output", type=Path,
                        default=ROOT / "data/processed/only3-withATR-backtest.html")
    parser.add_argument("--atr", choices=("both", "off", "on"), default="both")
    parser.add_argument("--atr-period", type=int, nargs="+", choices=ATR_PERIODS,
                        default=ATR_PERIODS, help="Wilder ATR periods measured at candle 2.")
    parser.add_argument("--target-percent", type=int, nargs="+", metavar="50–200",
                        default=TARGET_PERCENTS, help="Target distance from entry as a percentage of the FVG.")
    parser.add_argument("--entry-mode", nargs="+", choices=ENTRY_MODES, default=ENTRY_MODES,
                        help="Buy limit price basis (default: compare both).")
    parser.add_argument("--order-expiration", type=int, default=10,
                        help="Number of candles an unfilled entry stays active (default: 10).")
    args = parser.parse_args(argv)
    if args.order_expiration <= 0:
        parser.error("Expiration must be a positive candle count.")
    if any(not 50 <= value <= 200 for value in args.target_percent):
        parser.error("Target percentages must be between 50 and 200.")
    if args.output.suffix.lower() != ".html":
        parser.error("Choose an .html output file.")

    bars, start, end, manifest, candle_sha256 = load_futures(args.futures_dir)
    if len(bars) < 3:
        parser.error("At least three futures candles are required.")
    funding = load_funding(args.futures_dir, manifest, start, end)
    replay = CandleReplay(bars, market="usdm", funding=funding, step=STEP)
    periods = [None] if args.atr != "on" else []
    if args.atr != "off":
        periods.extend(dict.fromkeys(args.atr_period))
    targets = sorted(set(args.target_percent))
    entry_modes = {mode: ENTRY_MODES[mode] for mode in args.entry_mode}
    runs = [
        backtest_atr(bars, [], [], start, end, period, args.order_expiration,
                     replayer=replay, step=STEP, target_percent=target, entry_mode=mode)
        for mode in entry_modes for period in periods for target in targets
    ]
    dates = [datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")
             for t in (start, end)]
    expiration_minutes = args.order_expiration * (STEP // MINUTE)
    data = dict(market="binance-futures", interval=INTERVAL, step=STEP,
                entry_modes=entry_modes,
                expiration_candles=args.order_expiration, expiration_minutes=expiration_minutes,
                label="Binance USD-M · BTC/USDT perpetual", symbol="BTC/USDT PERP", currency="USDT",
                window=" – ".join(dates) + " UTC (end exclusive)",
                funding_records=len(funding),
                bars=[[t, *map(float, values)] for t, *values in bars], runs=runs)
    # Keep one example per configuration for viewers with JavaScript disabled.
    fallback = {**data, "runs": [{**run, "orders": run["orders"][:1]} for run in runs]}
    template = (ROOT / "web/market_backtest.html").read_text(encoding="utf-8")
    for key, value in dict(METRICS_JS=(ROOT / "web/backtest_metrics.js").read_text(encoding="utf-8"),
                           DATA=json.dumps(data, separators=(",", ":")),
                           EXPIRY=args.order_expiration, EXPIRY_MINUTES=expiration_minutes,
                           PREVIEW=preview(fallback, expiration_minutes)).items():
        template = template.replace("{{" + key + "}}", str(value))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(template, encoding="utf-8")
    summary = {key: value for key, value in data.items() if key not in ("bars", "runs")}
    summary.update(candles=len(bars),
                   candle_sha256=candle_sha256, funding_sha256=manifest["funding"]["sha256"],
                   maker_rate=float(FUTURES_MAKER), taker_rate=float(FUTURES_TAKER),
                   runs=[summarize(run) for run in runs])
    args.output.with_suffix(".summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"Binance futures {INTERVAL} · {len(bars):,} candles · {len(runs)} settings")
    print(args.output.resolve())


if __name__ == "__main__":
    main()
