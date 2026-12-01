#!/usr/bin/env python3
"""
Bot de trading rápido v2 (paper) — Alpaca + Gemini como "checker".

Novedades v2:
  - Universo automático: cada hora elige las criptos más volátiles que Alpaca permite operar
  - Stops dinámicos según la volatilidad real (ATR) + stop que persigue el precio (trailing)
  - Filtro de tendencia para evitar entradas en falso; ya no vende en cada cruce bajista
  - "Latido" cada 5 min con el valor real de la cuenta en Alpaca
  - Gemini: si la clave falla, lo dice una vez con el error completo y sigue sin él

Solo librería estándar de Python.
  python bot.py backtest | run | once | resumen
Claves por variables de entorno: ALPACA_KEY, ALPACA_SECRET, GEMINI_API_KEY
"""
import json, os, sys, time, csv, math, datetime as dt, urllib.request, urllib.parse, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
STATE_FILE = os.path.join(HERE, "estado.json")
TRADES_FILE = os.path.join(HERE, "operaciones.csv")
LOG_FILE = os.path.join(HERE, "bot.log")

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

UTC = dt.timezone.utc
now = lambda: dt.datetime.now(UTC)
GEMINI_OFF = {"motivo": None}


# ----------------------------------------------------------------- utilidades
def log(msg):
    line = f"[{now().strftime('%Y-%m-%d %H:%M:%S')}Z] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def trading_url():
    if CFG.get("modo") == "live":
        if os.environ.get("CONFIRMO_DINERO_REAL") != "si":
            sys.exit("Modo live bloqueado: define CONFIRMO_DINERO_REAL=si si de verdad quieres dinero real.")
        return LIVE_URL
    return PAPER_URL


def http(method, url, body=None, params=None, headers=None, timeout=20):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode()
            return json.loads(txt) if txt else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode()[:600]}")


def api(method, url, body=None, params=None):
    return http(method, url, body, params, {
        "APCA-API-KEY-ID": os.environ.get("ALPACA_KEY", ""),
        "APCA-API-SECRET-KEY": os.environ.get("ALPACA_SECRET", ""),
        "Content-Type": "application/json",
    })


def is_crypto(sym):
    return "/" in sym


def sma(values, n):
    return sum(values[-n:]) / n if len(values) >= n else None


def atr(bars, n):
    if len(bars) < n + 1:
        return None
    trs = []
    for i in range(len(bars) - n, len(bars)):
        h, l, pc = bars[i]["h"], bars[i]["l"], bars[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / n


def volatility(bars):
    """Desviación típica de los retornos de 1 min, en %."""
    c = [b["c"] for b in bars if b["c"] > 0]
    if len(c) < 30:
        return 0
    r = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
    m = sum(r) / len(r)
    return math.sqrt(sum((x - m) ** 2 for x in r) / len(r)) * 100


# ----------------------------------------------------------------- datos
def get_bars(symbols, minutes_back, timeframe=None):
    timeframe = timeframe or CFG["timeframe"]
    start = (now() - dt.timedelta(minutes=minutes_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = {}
    for crypto in (True, False):
        group = [s for s in symbols if is_crypto(s) == crypto]
        if not group:
            continue
        params = {"symbols": ",".join(group), "timeframe": timeframe, "start": start, "limit": 10000}
        if crypto:
            url = f"{DATA_URL}/v1beta3/crypto/us/bars"
        else:
            url = f"{DATA_URL}/v2/stocks/bars"
            params["feed"] = "iex"
        token = None
        while True:
            if token:
                params["page_token"] = token
            r = api("GET", url, params=params)
            for s, bars in (r.get("bars") or {}).items():
                out.setdefault(s, []).extend(
                    {"t": b["t"], "c": float(b["c"]), "h": float(b["h"]), "l": float(b["l"])} for b in bars)
            token = r.get("next_page_token")
            if not token:
                break
    return out


def pick_universe():
    """Las criptos /USD operables más volátiles de las últimas horas (con liquidez mínima)."""
    fixed = list(CFG.get("simbolos_fijos", []))
    if not CFG.get("universo_auto"):
        return fixed
    try:
        assets = api("GET", trading_url() + "/v2/assets", params={"asset_class": "crypto", "status": "active"})
        cands = [a["symbol"] for a in assets if a.get("tradable") and a["symbol"].endswith("/USD")
                 and a["symbol"] not in CFG.get("excluir", [])]
        bars = get_bars(cands, 180)
        scored = []
        for s in cands:
            b = bars.get(s, [])
            if len(b) >= CFG["min_velas_liquidez"]:
                scored.append((volatility(b), s, len(b)))
        scored.sort(reverse=True)
        top = [s for _, s, _ in scored[: CFG["max_simbolos"]]]
        log("Criptos disponibles en Alpaca: " + ", ".join(sorted(cands)))
        log("Universo elegido (volatilidad 1 min): " +
            ", ".join(f"{s} {v:.2f}%" for v, s, _ in scored[: CFG["max_simbolos"]]))
        return list(dict.fromkeys(top + fixed))
    except Exception as e:
        log(f"universo: error {e} -> uso la lista fija")
        return fixed


# ----------------------------------------------------------------- estrategia
def entry_signal(bars):
    """Cruce al alza SMA rápida/lenta + precio por encima de la SMA de tendencia + vela verde."""
    closes = [b["c"] for b in bars]
    f, s, tr = CFG["sma_rapida"], CFG["sma_lenta"], CFG["sma_tendencia"]
    if len(closes) < max(s, tr) + 1:
        return False
    f_now, s_now = sma(closes, f), sma(closes, s)
    f_prev, s_prev = sma(closes[:-1], f), sma(closes[:-1], s)
    crossed = f_prev <= s_prev and f_now > s_now
    return crossed and closes[-1] > sma(closes, tr) and closes[-1] > closes[-2]


def stops_for(bars, price):
    a = atr(bars, CFG["atr_periodo"]) or price * 0.005
    stop_pct = min(max(a * CFG["stop_atr"] / price, CFG["stop_min"]), CFG["stop_max"])
    return stop_pct, stop_pct * CFG["ratio_tp"], a


def position_size(capital, stop_pct):
    notional = capital * CFG["riesgo_por_operacion"] / stop_pct
    return round(min(notional, capital * CFG["max_capital_por_operacion"]), 2)


def exit_reason(pos, price, high_since, held_min):
    """Devuelve el motivo de salida o None. Actualiza el trailing stop en pos."""
    if price <= pos["stop"]:
        return "trailing" if pos["stop"] > pos["precio"] else "stop-loss"
    if price >= pos["tp"]:
        return "take-profit"
    if held_min >= CFG["max_minutos_operacion"]:
        return "tiempo 30m"
    # trailing: cuando gana >= 1 ATR, el stop sube y persigue al máximo
    a = pos.get("atr", pos["precio"] * 0.005)
    if high_since >= pos["precio"] + a:
        pos["stop"] = max(pos["stop"], pos["precio"] * (1 + CFG["comision"] * 2), high_since - a * CFG["trailing_atr"])
    return None


# ----------------------------------------------------------------- Gemini (checker)
def gemini_check(sym, closes):
    key = os.environ.get("GEMINI_API_KEY", "")
    if not CFG.get("usar_gemini") or not key or GEMINI_OFF["motivo"]:
        return True, "sin Gemini"
    last = closes[-60:]
    chg = lambda n: (last[-1] / last[-n] - 1) * 100 if len(last) >= n else 0
    prompt = (
        "Eres el 'checker' de un bot de trading intradía muy agresivo en una cuenta de simulación. "
        f"Señal de COMPRA en {sym} (cruce SMA{CFG['sma_rapida']}/SMA{CFG['sma_lenta']} en velas de 1 min, precio sobre SMA{CFG['sma_tendencia']}). "
        f"Operación de máx. {CFG['max_minutos_operacion']} min. Últimos {len(last)} cierres: {[round(x, 8) for x in last]}. "
        f"Cambio 5 min: {chg(5):.2f}%, 15 min: {chg(15):.2f}%, 60 min: {chg(60):.2f}%. "
        "Rechaza solo si ves un motivo claro (subida ya agotada, pico vertical, rango lateral sin dirección). "
        'Responde SOLO con JSON: {"aprobar": true|false, "motivo": "máx 15 palabras"}'
    )
    try:
        r = http("POST", GEMINI_URL.format(model=CFG["modelo_gemini"]),
                 {"contents": [{"parts": [{"text": prompt}]}],
                  "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}},
                 headers={"x-goog-api-key": key, "Content-Type": "application/json"}, timeout=30)
        txt = r["candidates"][0]["content"]["parts"][0]["text"]
        j = json.loads(txt[txt.find("{"): txt.rfind("}") + 1])
        return bool(j.get("aprobar")), str(j.get("motivo", ""))[:100]
    except Exception as e:
        msg = str(e)
        if "HTTP 4" in msg and "HTTP 429" not in msg:   # error de clave/permiso: no insistir
            GEMINI_OFF["motivo"] = msg
            log("GEMINI DESACTIVADO este turno. Error completo: " + msg.replace("\n", " "))
        return CFG.get("si_gemini_falla", "aprobar") == "aprobar", "Gemini no disponible"


# ----------------------------------------------------------------- backtest
def backtest(series):
    capital, fee = CFG["presupuesto_usd"], CFG["comision"]
    trades, curve, open_pos = [], [], {}
    timeline = sorted({b["t"] for bars in series.values() for b in bars})
    idx = {s: {b["t"]: i for i, b in enumerate(bars)} for s, bars in series.items()}
    for t in timeline:
        for sym, bars in series.items():
            i = idx[sym].get(t)
            if i is None:
                continue
            bar, pos = bars[i], open_pos.get(sym)
            if pos:
                pos["max"] = max(pos["max"], bar["h"])
                reason, px = None, None
                if bar["l"] <= pos["stop"]:
                    reason, px = ("trailing" if pos["stop"] > pos["precio"] else "stop-loss"), pos["stop"]
                elif bar["h"] >= pos["tp"]:
                    reason, px = "take-profit", pos["tp"]
                else:
                    reason = exit_reason(pos, bar["c"], pos["max"], i - pos["i"])
                    px = bar["c"]
                if reason:
                    gross = pos["qty"] * px * (1 - fee)
                    capital += gross
                    trades.append({"simbolo": sym, "motivo": reason, "pnl": gross - pos["coste"]})
                    del open_pos[sym]
            else:
                grp = CFG["grupos"].get(sym, sym)
                if sum(1 for s in open_pos if CFG["grupos"].get(s, s) == grp) >= CFG["max_por_grupo"]:
                    continue
                if len(open_pos) >= CFG["max_posiciones"]:
                    continue
                window = bars[max(0, i - 120): i + 1]
                if entry_signal(window):
                    sp, tp, a = stops_for(window, bar["c"])
                    n = position_size(capital, sp)
                    if n < CFG["orden_minima_usd"] or n > capital:
                        continue
                    capital -= n
                    open_pos[sym] = {"i": i, "qty": n * (1 - fee) / bar["c"], "coste": n, "precio": bar["c"],
                                     "stop": bar["c"] * (1 - sp), "tp": bar["c"] * (1 + tp), "atr": a, "max": bar["c"]}
        curve.append(capital + sum(p["qty"] * series[s][idx[s][t]]["c"] for s, p in open_pos.items() if t in idx[s]))
    final = curve[-1] if curve else capital
    peak = mdd = 0
    for e in curve:
        peak = max(peak, e); mdd = max(mdd, (peak - e) / peak if peak else 0)
    wins = [x for x in trades if x["pnl"] > 0]
    reasons = {}
    for x in trades:
        reasons[x["motivo"]] = reasons.get(x["motivo"], 0) + 1
    return {"capital_inicial": CFG["presupuesto_usd"], "capital_final": round(final, 2),
            "rentabilidad_%": round((final / CFG["presupuesto_usd"] - 1) * 100, 2),
            "operaciones": len(trades), "win_rate_%": round(len(wins) / len(trades) * 100, 1) if trades else 0,
            "max_drawdown_%": round(mdd * 100, 2), "salidas": reasons}, trades


def cmd_backtest():
    syms = pick_universe()
    data = get_bars(syms, CFG["dias_backtest"] * 1440)
    data = {s: b for s, b in data.items() if len(b) > 60}
    stats, _ = backtest(data)
    print(json.dumps(stats, indent=2, ensure_ascii=False))


# ----------------------------------------------------------------- operativa
def load_state():
    if os.path.exists(STATE_FILE):
        return json.load(open(STATE_FILE, encoding="utf-8"))
    return {"capital": CFG["presupuesto_usd"], "posiciones": {}}


def save_state(st):
    json.dump(st, open(STATE_FILE, "w", encoding="utf-8"), indent=2, ensure_ascii=False)


def record_trade(row):
    new = not os.path.exists(TRADES_FILE)
    with open(TRADES_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["fecha", "simbolo", "accion", "motivo", "precio", "importe_usd", "pnl_usd", "capital"])
        if new:
            w.writeheader()
        w.writerow(row)


def heartbeat(st, universe):
    try:
        acc = api("GET", trading_url() + "/v2/account")
        eq = float(acc.get("equity", 0)); last = float(acc.get("last_equity", eq))
        extra = f"cuenta Alpaca {eq:,.2f} $ (hoy {eq - last:+.2f} $)"
    except Exception as e:
        extra = f"cuenta Alpaca: error {str(e)[:80]}"
    pos = ", ".join(f"{s} stop {p['stop']:.6g} tp {p['tp']:.6g}" for s, p in st["posiciones"].items()) or "ninguna"
    log(f"LATIDO | {extra} | capital libre del bot {st['capital']:.2f} $ | posiciones: {pos} | vigilando {len(universe)} activos")


def cycle(st, universe):
    base = trading_url()
    syms = list(dict.fromkeys(universe + list(st["posiciones"])))
    stocks_open = False
    acciones = CFG.get("acciones", [])
    if acciones:
        try:
            stocks_open = api("GET", base + "/v2/clock").get("is_open", False)
        except Exception as e:
            log(f"reloj: error {e}")
        if stocks_open:
            syms += [s for s in acciones if s not in syms]
    try:
        data = get_bars(syms, CFG["minutos_historial"])
    except Exception as e:
        log(f"datos: error {e} -> no se opera este ciclo")
        return
    for sym in syms:
        bars = data.get(sym, [])
        try:
            if len(bars) < CFG["sma_tendencia"] + 1:
                continue
            closes = [b["c"] for b in bars]
            price, pos = closes[-1], st["posiciones"].get(sym)
            if pos:
                if not is_crypto(sym) and not stocks_open:
                    continue
                opened = dt.datetime.fromisoformat(pos["abierta"])
                pos["max"] = max(pos.get("max", pos["precio"]),
                                 max([b["h"] for b in bars if dt.datetime.fromisoformat(b["t"].replace("Z", "+00:00")) >= opened] or [price]))
                held = (now() - opened).total_seconds() / 60
                reason = exit_reason(pos, price, pos["max"], held)
                if reason:
                    api("DELETE", f"{base}/v2/positions/{sym.replace('/', '')}")
                    value = pos["qty"] * price * (1 - CFG["comision"])
                    pnl = value - pos["coste"]
                    st["capital"] += value
                    del st["posiciones"][sym]
                    record_trade({"fecha": now().isoformat(timespec="seconds"), "simbolo": sym, "accion": "VENTA",
                                  "motivo": reason, "precio": price, "importe_usd": round(value, 2),
                                  "pnl_usd": round(pnl, 4), "capital": round(st["capital"], 2)})
                    log(f"VENTA {sym} a {price} ({reason}, {held:.0f} min) pnl {pnl:+.2f} $")
            elif entry_signal(bars):
                grp = CFG["grupos"].get(sym, "cripto" if is_crypto(sym) else sym)
                same = sum(1 for s in st["posiciones"] if CFG["grupos"].get(s, "cripto" if is_crypto(s) else s) == grp)
                if same >= CFG["max_por_grupo"] or len(st["posiciones"]) >= CFG["max_posiciones"]:
                    continue
                sp, tp, a = stops_for(bars, price)
                notional = position_size(st["capital"], sp)
                if notional < CFG["orden_minima_usd"] or notional > st["capital"]:
                    continue
                ok, why = gemini_check(sym, closes)
                log(f"{sym}: señal de compra (stop -{sp*100:.2f}%, objetivo +{tp*100:.2f}%) -> Gemini {'APRUEBA' if ok else 'RECHAZA'}: {why}")
                if not ok:
                    continue
                api("POST", f"{base}/v2/orders", {"symbol": sym, "notional": str(notional), "side": "buy",
                                                  "type": "market", "time_in_force": "gtc" if is_crypto(sym) else "day"})
                st["capital"] -= notional
                st["posiciones"][sym] = {"qty": notional * (1 - CFG["comision"]) / price, "coste": notional,
                                         "precio": price, "abierta": now().isoformat(), "atr": a, "max": price,
                                         "stop": price * (1 - sp), "tp": price * (1 + tp)}
                record_trade({"fecha": now().isoformat(timespec="seconds"), "simbolo": sym, "accion": "COMPRA",
                              "motivo": f"cruce+tendencia | Gemini: {why}", "precio": price, "importe_usd": notional,
                              "pnl_usd": 0, "capital": round(st["capital"], 2)})
                log(f"COMPRA {sym} {notional}$ a {price}")
        except Exception as e:
            log(f"{sym}: error {e} -> no se opera")


def cmd_run():
    limit = float(os.environ.get("MAX_MINUTOS", "0"))
    t0 = time.time()
    st = load_state()
    for p in st["posiciones"].values():   # compatibilidad con estado v1
        p.setdefault("max", p["precio"]); p.setdefault("atr", p["precio"] * 0.005)
    log(f"Bot v2 en modo {CFG.get('modo', 'paper').upper()} | capital libre {st['capital']:.2f} $ | "
        f"ciclo cada {CFG['segundos_entre_ciclos']} s | Gemini {'ON' if os.environ.get('GEMINI_API_KEY') and CFG.get('usar_gemini') else 'OFF'}")
    universe, last_uni, last_save, last_beat = [], 0, 0, 0
    while True:
        if time.time() - last_uni > CFG["minutos_cambio_universo"] * 60:
            universe, last_uni = pick_universe(), time.time()
        cycle(st, universe)
        if time.time() - last_save > 60:
            save_state(st); last_save = time.time()
        if time.time() - last_beat > CFG["minutos_latido"] * 60:
            heartbeat(st, universe); last_beat = time.time()
        if limit and time.time() - t0 > limit * 60:
            save_state(st)
            log("Fin de turno, se guarda el estado.")
            return
        time.sleep(CFG["segundos_entre_ciclos"])


def cmd_once():
    st = load_state(); cycle(st, pick_universe()); save_state(st)


def cmd_resumen():
    st = load_state()
    rows = list(csv.DictReader(open(TRADES_FILE, encoding="utf-8"))) if os.path.exists(TRADES_FILE) else []
    sells = [r for r in rows if r["accion"] == "VENTA"]
    pnl = sum(float(r["pnl_usd"]) for r in sells)
    wins = sum(1 for r in sells if float(r["pnl_usd"]) > 0)
    print(f"Capital libre: {st['capital']:.2f} $ | Abiertas: {list(st['posiciones'])}")
    print(f"Cerradas: {len(sells)} | Ganadoras: {wins} | PnL: {pnl:+.2f} $")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    {"backtest": cmd_backtest, "run": cmd_run, "once": cmd_once, "resumen": cmd_resumen}[cmd]()
