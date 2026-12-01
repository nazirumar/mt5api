"""Phase 24 IntelligenceEngine: deterministic, read-only market event intelligence.

This engine derives events from completed candles/known context. It does not emit
trading signals, does not place orders, and does not fabricate data.
"""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timezone
from typing import Any

from ..core.logging import get_logger
from ..mt5.timeframes import TIMEFRAME_SECONDS, normalize_timeframe
from .common import dedupe_key, event_envelope, quality_payload, utc_now_iso
from .repository import IntelligenceRepository

logger = get_logger("nazbeen_mt5.intelligence.engine")

_EVENT_TYPES = {
    "structure": [
        "market.structure.swing_high",
        "market.structure.swing_low",
        "market.structure.bos_bullish",
        "market.structure.bos_bearish",
        "market.structure.state_changed",
    ],
    "fvg": ["market.fvg.detected", "market.fvg.mitigated"],
    "displacement": ["market.displacement.detected"],
    "regime": ["market.regime.changed"],
    "liquidity": ["market.liquidity.equal_highs_detected", "market.liquidity.equal_lows_detected", "market.liquidity.sweep_high", "market.liquidity.sweep_low"],
    "session": ["market.session.open", "market.session.close"],
    "reference": ["market.level.touched", "market.level.broken"],
    "mtf": ["market.mtf.alignment_changed"],
    "confluence": ["market.confluence.detected"],
}


def _as_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except Exception:
        return None


def _completed(candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for c in candles or []:
        if not isinstance(c, dict):
            continue
        if c.get("completed", True) is False:
            continue
        o, h, l, cl = _as_float(c.get("open")), _as_float(c.get("high")), _as_float(c.get("low")), _as_float(c.get("close"))
        ep = c.get("epoch")
        if None in (o, h, l, cl) or ep is None:
            continue
        try:
            epoch = int(float(ep))
        except Exception:
            continue
        out.append({"epoch": epoch, "open": o, "high": h, "low": l, "close": cl, "time": c.get("time")})
    out.sort(key=lambda x: x["epoch"])
    # dedupe by epoch keep last
    dedup: dict[int, dict[str, Any]] = {}
    for c in out:
        dedup[c["epoch"]] = c
    return [dedup[k] for k in sorted(dedup)]


def _atr(candles: list[dict[str, Any]], period: int = 14) -> float | None:
    if len(candles) < period + 1:
        return None
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < period:
        return None
    return sum(trs[-period:]) / period


class IntelligenceEngine:
    def __init__(self, settings: Any, session_factory: Any, *, subscriptions: Any = None, history: Any = None, candle_cache: Any = None):
        self.settings = settings
        self.repository = IntelligenceRepository(session_factory)
        self.subscriptions = subscriptions
        self.history = history
        self.candle_cache = candle_cache
        self._started = False
        self._last_run_at: str | None = None
        self._events_emitted = 0
        self._dedupe: deque[str] = deque(maxlen=10000)
        self._dedupe_set: set[str] = set()
        self._last_candle_epoch: dict[tuple[str, str], int] = {}
        self._structure_state: dict[tuple[str, str], dict[str, Any]] = {}
        self._regime_state: dict[tuple[str, str], str] = {}
        self._fvg_zones: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._started

    async def start(self) -> None:
        self._started = True

    async def stop(self) -> None:
        self._started = False

    def _enabled(self) -> bool:
        return bool(getattr(self.settings, "INTELLIGENCE_ENABLED", True)) and bool(
            getattr(self.settings, "INTELLIGENCE_EVALUATION_ENABLED", True)
        )

    def _timeframes(self) -> list[str]:
        raw = str(getattr(self.settings, "INTELLIGENCE_DEFAULT_TIMEFRAMES", "M5,M15,H1,H4") or "")
        out = []
        for p in raw.replace(";", ",").split(","):
            p = p.strip()
            if not p:
                continue
            try:
                out.append(normalize_timeframe(p))
            except Exception:
                continue
        max_tf = int(getattr(self.settings, "INTELLIGENCE_MAX_TIMEFRAMES", 8) or 8)
        dedup = []
        for t in out:
            if t not in dedup:
                dedup.append(t)
        return dedup[:max_tf] or ["M5", "M15", "H1", "H4"]

    def health(self) -> dict[str, Any]:
        return {
            "enabled": bool(getattr(self.settings, "INTELLIGENCE_ENABLED", True)),
            "evaluation_enabled": bool(getattr(self.settings, "INTELLIGENCE_EVALUATION_ENABLED", True)),
            "running": self._started,
            "last_run_at": self._last_run_at,
            "events_emitted": self._events_emitted,
            "tracked_keys": len(self._last_candle_epoch),
            "timeframes": self._timeframes(),
        }

    def config(self) -> dict[str, Any]:
        s = self.settings
        return {
            "default_timeframes": getattr(s, "INTELLIGENCE_DEFAULT_TIMEFRAMES", ""),
            "max_timeframes": getattr(s, "INTELLIGENCE_MAX_TIMEFRAMES", 8),
            "max_lookback_candles": getattr(s, "INTELLIGENCE_MAX_LOOKBACK_CANDLES", 300),
            "max_events_per_query": getattr(s, "INTELLIGENCE_MAX_EVENTS_PER_QUERY", 200),
            "event_retention_days": getattr(s, "INTELLIGENCE_EVENT_RETENTION_DAYS", 30),
            "dedupe_seconds": getattr(s, "INTELLIGENCE_DEDUPE_SECONDS", 300),
            "swing_left": getattr(s, "INTELLIGENCE_SWING_LEFT", 3),
            "swing_right": getattr(s, "INTELLIGENCE_SWING_RIGHT", 3),
            "bos_method": getattr(s, "INTELLIGENCE_BOS_METHOD", "close"),
            "equal_tolerance_points": getattr(s, "INTELLIGENCE_EQUAL_TOLERANCE_POINTS", 10.0),
            "fvg_min_points": getattr(s, "INTELLIGENCE_FVG_MIN_POINTS", 0.0),
            "displacement_atr_multiplier": getattr(s, "INTELLIGENCE_DISPLACEMENT_ATR_MULTIPLIER", 1.5),
            "session_timezone": getattr(s, "INTELLIGENCE_SESSION_TIMEZONE", "UTC"),
        }

    def stats(self) -> dict[str, Any]:
        return {
            "events_emitted": self._events_emitted,
            "last_run_at": self._last_run_at,
            "tracked_candle_keys": len(self._last_candle_epoch),
            "structure_states": len(self._structure_state),
            "regime_states": len(self._regime_state),
            "fvg_zone_sets": len(self._fvg_zones),
        }

    async def on_candle(self, symbol: str, timeframe: str, candle: dict[str, Any]) -> None:
        if not self._enabled() or not bool(candle.get("completed", False)):
            return
        sym = str(symbol or "").upper()
        try:
            tf = normalize_timeframe(timeframe)
        except Exception:
            return
        if tf not in self._timeframes():
            # still allow if explicitly configured? keep narrow for perf
            pass
        try:
            epoch = int(float(candle.get("epoch") or 0))
        except Exception:
            return
        key = (sym, tf)
        if epoch <= self._last_candle_epoch.get(key, 0):
            return
        self._last_candle_epoch[key] = epoch
        self._last_run_at = utc_now_iso()

        candles = await self._load_recent_candles(sym, tf)
        if len(candles) < 20:
            return

        async with self._lock:
            await asyncio.to_thread(self._evaluate_symbol_tf, sym, tf, candles)

    async def _load_recent_candles(self, symbol: str, timeframe: str) -> list[dict[str, Any]]:
        limit = int(getattr(self.settings, "INTELLIGENCE_MAX_LOOKBACK_CANDLES", 300) or 300)
        limit = max(50, min(limit, 1000))
        # Prefer history service (cache-first) to avoid direct MT5 dependency.
        if self.history is not None and hasattr(self.history, "retrieve"):
            try:
                res = await asyncio.to_thread(self.history.retrieve, symbol, timeframe, limit)
                data = ((res or {}).get("result") or {}).get("data") or []
                cleaned = _completed(list(data))
                if cleaned:
                    return cleaned[-limit:]
            except Exception:
                pass
        # Fallback to candle cache latest only
        if self.candle_cache is not None and hasattr(self.candle_cache, "get"):
            try:
                c = self.candle_cache.get(symbol, timeframe)
                if c:
                    return _completed([c])
            except Exception:
                pass
        return []

    def _remember_dedupe(self, key: str) -> bool:
        if key in self._dedupe_set:
            return False
        self._dedupe.append(key)
        self._dedupe_set.add(key)
        while len(self._dedupe_set) > self._dedupe.maxlen:
            old = self._dedupe.popleft()
            self._dedupe_set.discard(old)
        return True

    def _emit(self, envelope: dict[str, Any], dk: str | None = None) -> dict[str, Any] | None:
        if dk and not self._remember_dedupe(dk):
            return None
        saved = self.repository.add_event(envelope, dk)
        if not saved:
            return None
        self._events_emitted += 1
        self._publish(saved["event_type"], saved)
        return saved

    def _publish(self, event_type: str, env: dict[str, Any]) -> None:
        if self.subscriptions is not None:
            pub = getattr(self.subscriptions, "publish_intelligence_event", None)
            if pub:
                try:
                    pub({"type": event_type, "data": env, "timestamp": env.get("timestamp") or utc_now_iso()})
                except Exception:
                    pass
        # Best-effort Phase 23 bridge: allow alert/feed listeners to observe intelligence events.
        alert_engine = getattr(self, "alert_engine", None)
        if alert_engine is not None and hasattr(alert_engine, "on_feed_event"):
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(alert_engine.on_feed_event(event_type, dict(env)))
            except Exception:
                pass

    def _evaluate_symbol_tf(self, symbol: str, timeframe: str, candles: list[dict[str, Any]]) -> None:
        self._detect_structure(symbol, timeframe, candles)
        self._detect_fvg(symbol, timeframe, candles)
        self._detect_displacement(symbol, timeframe, candles)
        self._detect_regime(symbol, timeframe, candles)
        self._detect_liquidity(symbol, timeframe, candles)

    def _detect_structure(self, symbol: str, timeframe: str, candles: list[dict[str, Any]]) -> None:
        left = int(getattr(self.settings, "INTELLIGENCE_SWING_LEFT", 3) or 3)
        right = int(getattr(self.settings, "INTELLIGENCE_SWING_RIGHT", 3) or 3)
        if len(candles) < left + right + 5:
            return
        swings: list[dict[str, Any]] = []
        for i in range(left, len(candles) - right):
            window = candles[i - left : i + right + 1]
            c = candles[i]
            if c["high"] >= max(x["high"] for x in window):
                swings.append({"kind": "high", "epoch": c["epoch"], "price": c["high"], "index": i})
            if c["low"] <= min(x["low"] for x in window):
                swings.append({"kind": "low", "epoch": c["epoch"], "price": c["low"], "index": i})
        swings.sort(key=lambda s: (s["index"], 0 if s["kind"] == "high" else 1))
        # reduce alternating-ish by taking latest per kind around same index not necessary; keep simple
        highs = [s for s in swings if s["kind"] == "high"][-5:]
        lows = [s for s in swings if s["kind"] == "low"][-5:]
        state_key = (symbol, timeframe)
        prev = self._structure_state.get(state_key, {})
        last_close = candles[-1]["close"]
        bos_method = str(getattr(self.settings, "INTELLIGENCE_BOS_METHOD", "close") or "close").lower()
        ref_price = last_close if bos_method == "close" else candles[-1]["high"]
        ref_price_low = last_close if bos_method == "close" else candles[-1]["low"]

        if highs:
            last_high = highs[-1]
            prev_last_high = prev.get("last_high_epoch")
            if prev_last_high != last_high["epoch"]:
                dk = dedupe_key("swing_high", symbol, timeframe, last_high["epoch"], last_high["price"])
                self._emit(event_envelope(
                    event_type="market.structure.swing_high",
                    symbol=symbol, timeframe=timeframe,
                    data={"epoch": last_high["epoch"], "price": last_high["price"], "method": f"pivot_{left}_{right}"},
                    quality=quality_payload("MEDIUM", "HIGH", ["confirmed_pivot"]),
                ), dk)
            # BOS bullish: close/wick breaks last confirmed swing high
            prev_bos_high = prev.get("bos_high_epoch")
            if last_high["epoch"] != prev_bos_high and ref_price > last_high["price"] and candles[-1]["epoch"] > last_high["epoch"]:
                dk = dedupe_key("bos_bull", symbol, timeframe, last_high["epoch"], candles[-1]["epoch"])
                env = self._emit(event_envelope(
                    event_type="market.structure.bos_bullish",
                    symbol=symbol, timeframe=timeframe,
                    data={"broken_level": last_high["price"], "broken_swing_epoch": last_high["epoch"], "break_epoch": candles[-1]["epoch"], "break_price": ref_price, "method": bos_method},
                    quality=quality_payload("MEDIUM", "HIGH", ["deterministic_break_rule"]),
                    rule_id="BOS_BULLISH_CLOSE" if bos_method == "close" else "BOS_BULLISH_WICK",
                ), dk)
                if env:
                    prev["bos_high_epoch"] = last_high["epoch"]
            prev["last_high_epoch"] = last_high["epoch"]
            prev["last_high_price"] = last_high["price"]

        if lows:
            last_low = lows[-1]
            prev_last_low = prev.get("last_low_epoch")
            if prev_last_low != last_low["epoch"]:
                dk = dedupe_key("swing_low", symbol, timeframe, last_low["epoch"], last_low["price"])
                self._emit(event_envelope(
                    event_type="market.structure.swing_low",
                    symbol=symbol, timeframe=timeframe,
                    data={"epoch": last_low["epoch"], "price": last_low["price"], "method": f"pivot_{left}_{right}"},
                    quality=quality_payload("MEDIUM", "HIGH", ["confirmed_pivot"]),
                ), dk)
            prev_bos_low = prev.get("bos_low_epoch")
            if last_low["epoch"] != prev_bos_low and ref_price_low < last_low["price"] and candles[-1]["epoch"] > last_low["epoch"]:
                dk = dedupe_key("bos_bear", symbol, timeframe, last_low["epoch"], candles[-1]["epoch"])
                env = self._emit(event_envelope(
                    event_type="market.structure.bos_bearish",
                    symbol=symbol, timeframe=timeframe,
                    data={"broken_level": last_low["price"], "broken_swing_epoch": last_low["epoch"], "break_epoch": candles[-1]["epoch"], "break_price": ref_price_low, "method": bos_method},
                    quality=quality_payload("MEDIUM", "HIGH", ["deterministic_break_rule"]),
                    rule_id="BOS_BEARISH_CLOSE" if bos_method == "close" else "BOS_BEARISH_WICK",
                ), dk)
                if env:
                    prev["bos_low_epoch"] = last_low["epoch"]
            prev["last_low_epoch"] = last_low["epoch"]
            prev["last_low_price"] = last_low["price"]

        # simple structure state
        state = prev.get("state", "UNKNOWN")
        new_state = state
        if len(highs) >= 2 and len(lows) >= 2:
            hh = highs[-1]["price"] > highs[-2]["price"]
            hl = lows[-1]["price"] > lows[-2]["price"]
            lh = highs[-1]["price"] < highs[-2]["price"]
            ll = lows[-1]["price"] < lows[-2]["price"]
            if hh and hl:
                new_state = "BULLISH_STRUCTURE"
            elif lh and ll:
                new_state = "BEARISH_STRUCTURE"
            else:
                new_state = "RANGE_STRUCTURE"
        if new_state != state and new_state != "UNKNOWN":
            dk = dedupe_key("structure_state", symbol, timeframe, new_state, candles[-1]["epoch"] // max(60, TIMEFRAME_SECONDS.get(timeframe, 60)))
            self._emit(event_envelope(
                event_type="market.structure.state_changed",
                symbol=symbol, timeframe=timeframe,
                data={"previous_state": state, "state": new_state, "last_epoch": candles[-1]["epoch"]},
                quality=quality_payload("MEDIUM", "HIGH", ["derived_from_confirmed_swings"]),
            ), dk)
            prev["state"] = new_state
        self._structure_state[state_key] = prev

    def _detect_fvg(self, symbol: str, timeframe: str, candles: list[dict[str, Any]]) -> None:
        if len(candles) < 3:
            return
        min_points = float(getattr(self.settings, "INTELLIGENCE_FVG_MIN_POINTS", 0.0) or 0.0)
        zones = self._fvg_zones.setdefault((symbol, timeframe), [])
        # detect new FVG on last 3 candles
        c1, c2, c3 = candles[-3], candles[-2], candles[-1]
        bull_gap = c3["low"] - c1["high"]
        bear_gap = c1["low"] - c3["high"]
        if bull_gap > min_points:
            zone = {"type": "FVG_BULLISH", "upper": c3["low"], "lower": c1["high"], "created_epoch": c3["epoch"], "status": "ACTIVE"}
            zid = dedupe_key("fvg", symbol, timeframe, zone["type"], zone["created_epoch"], zone["upper"], zone["lower"])
            if not any(z.get("_id") == zid for z in zones):
                zone["_id"] = zid
                zones.append(zone)
                self._emit(event_envelope(
                    event_type="market.fvg.detected",
                    symbol=symbol, timeframe=timeframe,
                    data={"direction": "BULLISH", "upper": zone["upper"], "lower": zone["lower"], "midpoint": (zone["upper"] + zone["lower"]) / 2, "creation_epoch": zone["created_epoch"], "gap_size": bull_gap},
                    quality=quality_payload("MEDIUM", "HIGH", ["3_candle_gap_rule"]),
                    rule_id="FVG_BULLISH_3CANDLE",
                ), zid)
        if bear_gap > min_points:
            zone = {"type": "FVG_BEARISH", "upper": c1["low"], "lower": c3["high"], "created_epoch": c3["epoch"], "status": "ACTIVE"}
            zid = dedupe_key("fvg", symbol, timeframe, zone["type"], zone["created_epoch"], zone["upper"], zone["lower"])
            if not any(z.get("_id") == zid for z in zones):
                zone["_id"] = zid
                zones.append(zone)
                self._emit(event_envelope(
                    event_type="market.fvg.detected",
                    symbol=symbol, timeframe=timeframe,
                    data={"direction": "BEARISH", "upper": zone["upper"], "lower": zone["lower"], "midpoint": (zone["upper"] + zone["lower"]) / 2, "creation_epoch": zone["created_epoch"], "gap_size": bear_gap},
                    quality=quality_payload("MEDIUM", "HIGH", ["3_candle_gap_rule"]),
                    rule_id="FVG_BEARISH_3CANDLE",
                ), zid)
        # mitigation check on last candle
        last = candles[-1]
        for z in zones:
            if z.get("status") != "ACTIVE":
                continue
            if z["type"] == "FVG_BULLISH" and last["low"] <= z["lower"]:
                z["status"] = "MITIGATED"
                dk = dedupe_key("fvg_mitigated", z["_id"], last["epoch"])
                self._emit(event_envelope(
                    event_type="market.fvg.mitigated",
                    symbol=symbol, timeframe=timeframe,
                    data={"zone_id": z["_id"], "direction": "BULLISH", "upper": z["upper"], "lower": z["lower"], "mitigation_epoch": last["epoch"]},
                    quality=quality_payload("MEDIUM", "HIGH", ["full_mitigation_touch"]),
                ), dk)
            if z["type"] == "FVG_BEARISH" and last["high"] >= z["upper"]:
                z["status"] = "MITIGATED"
                dk = dedupe_key("fvg_mitigated", z["_id"], last["epoch"])
                self._emit(event_envelope(
                    event_type="market.fvg.mitigated",
                    symbol=symbol, timeframe=timeframe,
                    data={"zone_id": z["_id"], "direction": "BEARISH", "upper": z["upper"], "lower": z["lower"], "mitigation_epoch": last["epoch"]},
                    quality=quality_payload("MEDIUM", "HIGH", ["full_mitigation_touch"]),
                ), dk)
        # cap
        max_zones = int(getattr(self.settings, "INTELLIGENCE_MAX_ZONES_PER_SYMBOL_TF", 200) or 200)
        if len(zones) > max_zones:
            self._fvg_zones[(symbol, timeframe)] = zones[-max_zones:]

    def _detect_displacement(self, symbol: str, timeframe: str, candles: list[dict[str, Any]]) -> None:
        if len(candles) < 15:
            return
        atr_v = _atr(candles, 14)
        if atr_v is None or atr_v <= 0:
            return
        mult = float(getattr(self.settings, "INTELLIGENCE_DISPLACEMENT_ATR_MULTIPLIER", 1.5) or 1.5)
        last = candles[-1]
        body = abs(last["close"] - last["open"])
        rng = max(last["high"] - last["low"], 1e-12)
        body_ratio = body / rng
        if body >= atr_v * mult and body_ratio >= 0.6:
            direction = "BULLISH" if last["close"] >= last["open"] else "BEARISH"
            dk = dedupe_key("disp", symbol, timeframe, last["epoch"], direction, round(body / atr_v, 3))
            self._emit(event_envelope(
                event_type="market.displacement.detected",
                symbol=symbol, timeframe=timeframe,
                data={"direction": direction, "epoch": last["epoch"], "body": body, "range": rng, "body_ratio": body_ratio, "atr": atr_v, "atr_multiple": body / atr_v},
                quality=quality_payload("MEDIUM", "HIGH", ["atr_body_rule"]),
                rule_id="DISPLACEMENT_BODY_ATR",
            ), dk)

    def _detect_regime(self, symbol: str, timeframe: str, candles: list[dict[str, Any]]) -> None:
        if len(candles) < 30:
            return
        atr_v = _atr(candles, 14)
        if atr_v is None or atr_v <= 0:
            return
        closes = [c["close"] for c in candles[-30:]]
        net = closes[-1] - closes[0]
        net_atr = abs(net) / atr_v
        # simple volatility proxy
        recent_ranges = [max(c["high"] - c["low"], 1e-12) for c in candles[-14:]]
        avg_range = sum(recent_ranges) / len(recent_ranges)
        vol_ratio = avg_range / atr_v if atr_v else 1.0
        if net_atr >= 2.0:
            regime = "TRENDING_UP" if net > 0 else "TRENDING_DOWN"
        elif vol_ratio >= 1.3:
            regime = "HIGH_VOLATILITY"
        elif vol_ratio <= 0.7:
            regime = "LOW_VOLATILITY"
        else:
            regime = "RANGING"
        key = (symbol, timeframe)
        prev = self._regime_state.get(key)
        self._regime_state[key] = regime
        if prev and prev != regime:
            dk = dedupe_key("regime", symbol, timeframe, prev, regime, candles[-1]["epoch"] // max(60, TIMEFRAME_SECONDS.get(timeframe, 60)))
            self._emit(event_envelope(
                event_type="market.regime.changed",
                symbol=symbol, timeframe=timeframe,
                data={"previous_regime": prev, "regime": regime, "net_atr": net_atr, "vol_ratio": vol_ratio, "epoch": candles[-1]["epoch"]},
                quality=quality_payload("MEDIUM", "HIGH", ["atr_net_move_rule"]),
            ), dk)

    def _symbol_point(self, symbol: str) -> float | None:
        try:
            svc = getattr(getattr(self, "history", None), "symbol_service", None)
            if svc is None:
                svc = getattr(self, "symbol_service", None)
            if svc is None or not hasattr(svc, "get_symbol_info"):
                return None
            info = svc.get_symbol_info(symbol)
            point = _as_float(getattr(info, "point", None) if info is not None else None)
            if point and point > 0:
                return point
        except Exception:
            return None
        return None

    def _detect_liquidity(self, symbol: str, timeframe: str, candles: list[dict[str, Any]]) -> None:
        # Simple equal highs/lows from recent pivots; deterministic and bounded.
        left = int(getattr(self.settings, "INTELLIGENCE_SWING_LEFT", 3) or 3)
        right = int(getattr(self.settings, "INTELLIGENCE_SWING_RIGHT", 3) or 3)
        tol_points = float(getattr(self.settings, "INTELLIGENCE_EQUAL_TOLERANCE_POINTS", 10.0) or 10.0)
        point = self._symbol_point(symbol)
        tol = tol_points * point if point else tol_points  # fallback: price units
        tol_mode = "symbol_points" if point else "price_units_fallback"
        if len(candles) < left + right + 10:
            return
        highs, lows = [], []
        for i in range(left, len(candles) - right):
            w = candles[i - left:i + right + 1]
            c = candles[i]
            if c["high"] >= max(x["high"] for x in w):
                highs.append(c)
            if c["low"] <= min(x["low"] for x in w):
                lows.append(c)
        if len(highs) >= 2:
            a, b = highs[-2], highs[-1]
            if abs(a["high"] - b["high"]) <= tol:
                dk = dedupe_key("eqh", symbol, timeframe, a["epoch"], b["epoch"], round(b["high"], 6))
                self._emit(event_envelope(
                    event_type="market.liquidity.equal_highs_detected",
                    symbol=symbol, timeframe=timeframe,
                    data={"level": (a["high"] + b["high"]) / 2, "first_epoch": a["epoch"], "second_epoch": b["epoch"], "tolerance": tol, "tolerance_points": tol_points, "tolerance_mode": tol_mode},
                    quality=quality_payload("LOW", "MEDIUM", ["simple_pivot_cluster", tol_mode]),
                ), dk)
            # sweep high: last candle took high then closed below
            last = candles[-1]
            if last["high"] > b["high"] and last["close"] < b["high"] and last["epoch"] > b["epoch"]:
                dk = dedupe_key("sweep_high", symbol, timeframe, b["epoch"], last["epoch"])
                self._emit(event_envelope(
                    event_type="market.liquidity.sweep_high",
                    symbol=symbol, timeframe=timeframe,
                    data={"level": b["high"], "swing_epoch": b["epoch"], "sweep_epoch": last["epoch"], "close": last["close"], "high": last["high"]},
                    quality=quality_payload("MEDIUM", "HIGH", ["wick_above_close_below_rule"]),
                    rule_id="LIQ_SWEEP_HIGH_REJECTION",
                ), dk)
        if len(lows) >= 2:
            a, b = lows[-2], lows[-1]
            if abs(a["low"] - b["low"]) <= tol:
                dk = dedupe_key("eql", symbol, timeframe, a["epoch"], b["epoch"], round(b["low"], 6))
                self._emit(event_envelope(
                    event_type="market.liquidity.equal_lows_detected",
                    symbol=symbol, timeframe=timeframe,
                    data={"level": (a["low"] + b["low"]) / 2, "first_epoch": a["epoch"], "second_epoch": b["epoch"], "tolerance": tol, "tolerance_points": tol_points, "tolerance_mode": tol_mode},
                    quality=quality_payload("LOW", "MEDIUM", ["simple_pivot_cluster", tol_mode]),
                ), dk)
            last = candles[-1]
            if last["low"] < b["low"] and last["close"] > b["low"] and last["epoch"] > b["epoch"]:
                dk = dedupe_key("sweep_low", symbol, timeframe, b["epoch"], last["epoch"])
                self._emit(event_envelope(
                    event_type="market.liquidity.sweep_low",
                    symbol=symbol, timeframe=timeframe,
                    data={"level": b["low"], "swing_epoch": b["epoch"], "sweep_epoch": last["epoch"], "close": last["close"], "low": last["low"]},
                    quality=quality_payload("MEDIUM", "HIGH", ["wick_below_close_above_rule"]),
                    rule_id="LIQ_SWEEP_LOW_REJECTION",
                ), dk)
