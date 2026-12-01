"""Deterministic alert condition evaluation. No market data fabrication."""

from __future__ import annotations

import math
from typing import Any, Mapping


def _f(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _price_from_quote(quote: Mapping[str, Any], source: str) -> float | None:
    source = str(source or "mid").lower()
    if source == "bid":
        return _f(quote.get("bid"))
    if source == "ask":
        return _f(quote.get("ask"))
    if source == "last":
        last = _f(quote.get("last"))
        return last if last and last > 0 else _f(quote.get("mid"))
    mid = _f(quote.get("mid"))
    if mid is not None:
        return mid
    bid, ask = _f(quote.get("bid")), _f(quote.get("ask"))
    if bid is not None and ask is not None:
        return (bid + ask) / 2.0
    return None


def _side(value: float, target: float) -> str:
    if value > target:
        return "above"
    if value < target:
        return "below"
    return "equal"


def evaluate_price_alert(alert: Mapping[str, Any], quote: Mapping[str, Any], prev_state: Mapping[str, Any]) -> dict[str, Any] | None:
    condition = dict(alert.get("condition") or {})
    alert_type = str(alert.get("alert_type"))
    source = str(condition.get("price_source") or "mid")
    value = _price_from_quote(quote, source)
    target = _f(condition.get("target_price"))
    if value is None or target is None:
        return None
    state = dict(prev_state)
    state["last_price"] = value
    state["last_source"] = source

    if alert_type == "price_above":
        side = _side(value, target)
        prev_side = state.get("side")
        state["side"] = side
        if value > target and prev_side != "above":
            return {
                "triggered": True,
                "state": state,
                "payload": {"reason": f"Price moved above {target}", "observed": value, "target": target, "source": source},
            }
        return {"triggered": False, "state": state}

    if alert_type == "price_below":
        side = _side(value, target)
        prev_side = state.get("side")
        state["side"] = side
        if value < target and prev_side != "below":
            return {
                "triggered": True,
                "state": state,
                "payload": {"reason": f"Price moved below {target}", "observed": value, "target": target, "source": source},
            }
        return {"triggered": False, "state": state}

    if alert_type == "price_crossing":
        side = _side(value, target)
        prev_side = state.get("side")
        state["side"] = side
        if prev_side in {"above", "below"} and side in {"above", "below"} and prev_side != side:
            direction = "upward" if side == "above" else "downward"
            return {
                "triggered": True,
                "state": state,
                "payload": {
                    "reason": f"Price crossed {target} {direction}",
                    "observed": value,
                    "target": target,
                    "source": source,
                    "previous_side": prev_side,
                    "current_side": side,
                },
            }
        return {"triggered": False, "state": state}

    if alert_type == "price_approaching":
        distance = _f(condition.get("approach_distance"))
        unit = str(condition.get("approach_unit") or "price").lower()
        if distance is None:
            return {"triggered": False, "state": state}
        actual_distance = abs(value - target)
        threshold = distance
        if unit == "percent":
            threshold = abs(target) * (distance / 100.0)
        elif unit in {"points", "pips"}:
            point = _f(quote.get("point")) or 0.0
            if point <= 0:
                return {"triggered": False, "state": state}
            # pips are best-effort; caller may provide points for non-FX.
            scale = 10.0 if unit == "pips" and int(_f(quote.get("digits")) or 0) in {3, 5} else 1.0
            threshold = distance * point * scale
        near = actual_distance <= threshold
        was_near = bool(state.get("near"))
        state["near"] = near
        state["distance"] = actual_distance
        if near and not was_near:
            return {
                "triggered": True,
                "state": state,
                "payload": {
                    "reason": f"Price approaching {target}",
                    "observed": value,
                    "target": target,
                    "distance": actual_distance,
                    "threshold": threshold,
                    "unit": unit,
                    "source": source,
                },
            }
        return {"triggered": False, "state": state}

    return None


def evaluate_spread_alert(alert: Mapping[str, Any], quote: Mapping[str, Any], prev_state: Mapping[str, Any]) -> dict[str, Any] | None:
    condition = dict(alert.get("condition") or {})
    alert_type = str(alert.get("alert_type"))
    spread_points = _f(quote.get("spread_points"))
    if spread_points is None:
        spread = _f(quote.get("spread"))
        point = _f(quote.get("point"))
        if spread is not None and point not in (None, 0.0):
            spread_points = spread / point
    if spread_points is None:
        return None
    state = dict(prev_state)
    state["last_spread_points"] = spread_points

    if alert_type == "spread_above":
        threshold = _f(condition.get("spread_points"))
        if threshold is None and _f(condition.get("spread_pips")) is not None:
            # best-effort; prefer points in config for non-FX.
            digits = int(_f(quote.get("digits")) or 0)
            scale = 10.0 if digits in {3, 5} else 1.0
            threshold = float(condition["spread_pips"]) * scale
        if threshold is None:
            return {"triggered": False, "state": state}
        active = spread_points > threshold
        was_active = bool(state.get("active"))
        state["active"] = active
        if active and not was_active:
            return {
                "triggered": True,
                "state": state,
                "payload": {"reason": f"Spread above threshold", "observed": spread_points, "target": threshold, "unit": "points"},
            }
        if not active and was_active:
            state["recovered"] = True
        return {"triggered": False, "state": state}

    if alert_type == "spread_spike":
        mult = _f(condition.get("spike_multiplier"))
        if mult is None:
            return {"triggered": False, "state": state}
        baseline = _f(state.get("baseline_spread"))
        # Keep a simple EWMA baseline; bounded and deterministic.
        alpha = 0.2
        if baseline is None:
            baseline = spread_points
        state["baseline_spread"] = (alpha * spread_points) + ((1 - alpha) * baseline)
        threshold = baseline * mult if baseline > 0 else None
        active = bool(threshold is not None and spread_points > threshold)
        was_active = bool(state.get("active"))
        state["active"] = active
        if active and not was_active:
            return {
                "triggered": True,
                "state": state,
                "payload": {
                    "reason": "Spread spike detected",
                    "observed": spread_points,
                    "baseline": baseline,
                    "target": threshold,
                    "multiplier": mult,
                },
            }
        return {"triggered": False, "state": state}

    return None


def evaluate_candle_alert(alert: Mapping[str, Any], candle: Mapping[str, Any], prev_state: Mapping[str, Any]) -> dict[str, Any] | None:
    if not bool(candle.get("completed", False)):
        return None
    condition = dict(alert.get("condition") or {})
    alert_type = str(alert.get("alert_type"))
    epoch = int(float(candle.get("epoch") or 0))
    if epoch <= 0:
        return None
    state = dict(prev_state)
    if int(state.get("last_epoch") or 0) == epoch:
        return {"triggered": False, "state": state}
    state["last_epoch"] = epoch

    o = _f(candle.get("open"))
    h = _f(candle.get("high"))
    l = _f(candle.get("low"))
    c = _f(candle.get("close"))
    if None in (o, h, l, c):
        return {"triggered": False, "state": state}
    point = _f(condition.get("point"))
    # point may be injected by engine from symbol metadata.
    point = point if point and point > 0 else 1.0
    body_points = abs(c - o) / point
    range_points = abs(h - l) / point

    if alert_type == "candle_close":
        return {
            "triggered": True,
            "state": state,
            "payload": {"reason": "Candle closed", "observed": {"epoch": epoch, "close": c}, "epoch": epoch},
        }

    if alert_type == "candle_body_size":
        min_p = _f(condition.get("body_min_points"))
        max_p = _f(condition.get("body_max_points"))
        ok = True
        if min_p is not None and body_points < min_p:
            ok = False
        if max_p is not None and body_points > max_p:
            ok = False
        if ok:
            return {
                "triggered": True,
                "state": state,
                "payload": {"reason": "Candle body size matched", "observed": body_points, "target": {"min": min_p, "max": max_p}, "epoch": epoch},
            }
        return {"triggered": False, "state": state}

    if alert_type == "candle_range":
        min_p = _f(condition.get("range_min_points"))
        max_p = _f(condition.get("range_max_points"))
        ok = True
        if min_p is not None and range_points < min_p:
            ok = False
        if max_p is not None and range_points > max_p:
            ok = False
        if ok:
            return {
                "triggered": True,
                "state": state,
                "payload": {"reason": "Candle range matched", "observed": range_points, "target": {"min": min_p, "max": max_p}, "epoch": epoch},
            }
        return {"triggered": False, "state": state}

    if alert_type == "candle_direction":
        direction = str(condition.get("direction") or "").lower()
        actual = "bullish" if c > o else "bearish" if c < o else "neutral"
        if actual == direction:
            return {
                "triggered": True,
                "state": state,
                "payload": {"reason": f"Candle direction matched ({actual})", "observed": actual, "target": direction, "epoch": epoch},
            }
        return {"triggered": False, "state": state}

    return None


def _ema(values: list[float], period: int) -> list[float | None]:
    if period <= 0 or len(values) < period:
        return [None] * len(values)
    k = 2 / (period + 1)
    out: list[float | None] = [None] * len(values)
    sma = sum(values[:period]) / period
    ema = sma
    out[period - 1] = ema
    for i in range(period, len(values)):
        ema = (values[i] * k) + (ema * (1 - k))
        out[i] = ema
    return out


def _atr(candles: list[Mapping[str, Any]], period: int) -> list[float | None]:
    if len(candles) < period + 1:
        return [None] * len(candles)
    trs: list[float] = []
    prev_close = _f(candles[0].get("close"))
    for i, candle in enumerate(candles):
        h, l, c = _f(candle.get("high")), _f(candle.get("low")), _f(candle.get("close"))
        if None in (h, l, c):
            trs.append(float("nan"))
            prev_close = c if c is not None else prev_close
            continue
        if i == 0 or prev_close is None:
            tr = h - l
        else:
            tr = max(h - l, abs(h - prev_close), abs(l - prev_close))
        trs.append(tr)
        prev_close = c
    out: list[float | None] = [None] * len(candles)
    # Wilder-style simple average seed then EMA-like smoothing.
    first = trs[1 : period + 1]
    if any(not math.isfinite(x) for x in first):
        return out
    atr = sum(first) / period
    out[period] = atr
    for i in range(period + 1, len(candles)):
        tr = trs[i]
        if not math.isfinite(tr):
            out[i] = None
            continue
        atr = ((atr * (period - 1)) + tr) / period
        out[i] = atr
    return out


def evaluate_indicator_alert(alert: Mapping[str, Any], candles: list[Mapping[str, Any]], prev_state: Mapping[str, Any]) -> dict[str, Any] | None:
    condition = dict(alert.get("condition") or {})
    alert_type = str(alert.get("alert_type"))
    completed = [c for c in candles if bool(c.get("completed", False))]
    if len(completed) < 2:
        return {"triggered": False, "state": dict(prev_state)}
    last = completed[-1]
    epoch = int(float(last.get("epoch") or 0))
    state = dict(prev_state)
    if epoch <= 0 or int(state.get("last_epoch") or 0) == epoch:
        return {"triggered": False, "state": state}
    state["last_epoch"] = epoch

    closes = []
    for cndl in completed:
        close = _f(cndl.get("close"))
        if close is None:
            return {"triggered": False, "state": state}
        closes.append(close)

    if alert_type == "ema_crossover":
        fast_p = int(condition.get("ema_fast") or 0)
        slow_p = int(condition.get("ema_slow") or 0)
        if fast_p < 2 or slow_p <= fast_p:
            return {"triggered": False, "state": state}
        fast = _ema(closes, fast_p)
        slow = _ema(closes, slow_p)
        if fast[-1] is None or slow[-1] is None or fast[-2] is None or slow[-2] is None:
            return {"triggered": False, "state": state}
        prev_diff = float(fast[-2] - slow[-2])
        curr_diff = float(fast[-1] - slow[-1])
        prev_side = "above" if prev_diff > 0 else "below" if prev_diff < 0 else "equal"
        curr_side = "above" if curr_diff > 0 else "below" if curr_diff < 0 else "equal"
        state["ema_side"] = curr_side
        wanted = str(condition.get("crossover_direction") or "any").lower()
        if prev_side in {"above", "below"} and curr_side in {"above", "below"} and prev_side != curr_side:
            direction = "bullish" if curr_side == "above" else "bearish"
            if wanted in {"any", direction}:
                return {
                    "triggered": True,
                    "state": state,
                    "payload": {
                        "reason": f"EMA crossover {direction}",
                        "observed": {"fast": fast[-1], "slow": slow[-1], "direction": direction},
                        "target": {"fast": fast_p, "slow": slow_p},
                        "epoch": epoch,
                    },
                }
        return {"triggered": False, "state": state}

    if alert_type == "atr_threshold":
        period = int(condition.get("atr_period") or 14)
        atr_vals = _atr(completed, period)
        atr = atr_vals[-1]
        if atr is None:
            return {"triggered": False, "state": state}
        min_v = _f(condition.get("atr_min"))
        max_v = _f(condition.get("atr_max"))
        active = True
        if min_v is not None and atr < min_v:
            active = False
        if max_v is not None and atr > max_v:
            active = False
        was_active = bool(state.get("active"))
        state["active"] = active
        state["atr"] = atr
        if active and not was_active:
            return {
                "triggered": True,
                "state": state,
                "payload": {
                    "reason": "ATR threshold matched",
                    "observed": atr,
                    "target": {"min": min_v, "max": max_v, "period": period},
                    "epoch": epoch,
                },
            }
        return {"triggered": False, "state": state}

    return None
