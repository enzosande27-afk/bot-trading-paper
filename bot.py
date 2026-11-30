#!/usr/bin/env python3
"""
Bot de trading rápido (paper) — Alpaca + Gemini como "checker".

  - Velas de 1 minuto, revisa el mercado cada pocos segundos
  - Entrada: cruce al alza de SMA rápida sobre SMA lenta (+ visto bueno de Gemini)
  - Salida: stop-loss, take-profit, cruce a la baja o 30 minutos máximo por operación
  - Riesgo: % fijo del capital por operación, 1 posición por grupo correlacionado
  - Logs: bot.log, operaciones.csv, estado.json

Solo librería estándar de Python.
  python bot.py backtest | run | once | resumen
Claves por variables de entorno: ALPACA_KEY, ALPACA_SECRET, GEMINI_API_KEY
"""
import json, os, sys, time, csv, datetime as dt, urllib.request, urllib.parse, urllib.error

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
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode()[:300]}")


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


# ----------------------------------------------------------------- datos (en bloque, 1 llamada por tipo de activo)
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


# ----------------------------------------------------------------- estrategia
def signal(closes):
    f, s = CFG["sma_rapida"], CFG["sma_lenta"]
    if len(closes) < s + 1:
        return None
    f_now, s_now = sma(closes, f), sma(closes, s)
    f_prev, s_prev = sma(closes[:-1], f), sma(closes[:-1], s)
    if f_prev <= s_prev and f_now > s_now:
        return "buy"
    if f_prev >= s_prev and f_now < s_now:
        return "sell"
    return None


def position_size(capital, price):
    risk_cash = capital * CFG["riesgo_por_operacion"]
    notional = risk_cash / CFG["stop_loss"]
    notional = min(notional, capital * CFG["max_capital_por_operacion"])
    return round(notional, 2)


# ----------------------------------------------------------------- Gemini (checker)
def gemini_check(sym, closes):
    """Segunda opinión antes de comprar. Si Gemini no responde, decide config['si_gemini_falla']."""
    key = os.environ.get("GEMINI_API_KEY", "")
    if not CFG.get("usar_gemini") or not key:
        return True, "sin Gemini"
    last = closes[-60:]
    chg = lambda n: (last[-1] / last[-n] - 1) * 100 if len(last) >= n else 0
    prompt = (
        "Eres el 'checker' de un bot de trading intradía en una cuenta de simulación. "
        f"La estrategia ha dado señal de COMPRA en {sym} (cruce SMA{CFG['sma_rapida']}/SMA{CFG['sma_lenta']} en velas de 1 min). "
        f"La operación durará como máximo {CFG['max_minutos_operacion']} min, stop-loss {CFG['stop_loss']*100:.1f}%, "
        f"take-profit {CFG['take_profit']*100:.1f}%. Últimos {len(last)} cierres (1 min): {[round(x, 6) for x in last]}. "
        f"Cambio 5 min: {chg(5):.2f}%, 15 min: {chg(15):.2f}%, 60 min: {chg(60):.2f}%. "
        "Actúa como abogado del diablo: busca motivos para NO entrar (sobreextensión, rebote muerto, volatilidad sin dirección). "
        'Responde SOLO con JSON: {"aprobar": true|false, "motivo": "máx 20 palabras"}'
    )
    try:
        r = http("POST", GEMINI_URL.format(model=CFG["modelo_gemini"]),
                 {"contents": [{"parts": [{"text": prompt}]}],
                  "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}},
                 headers={"x-goog-api-key": key, "Content-Type": "application/json"}, timeout=30)
        txt = r["candidates"][0]["content"]["parts"][0]["text"]
        j = json.loads(txt[txt.find("{"): txt.rfind("}") + 1])
        return bool(j.get("aprobar")), str(j.get("motivo", ""))[:120]
    except Exception as e:
        ok = CFG.get("si_gemini_falla", "aprobar") == "aprobar"
        return ok, f"Gemini no disponible ({str(e)[:80]})"


# ----------------------------------------------------------------- backtest
def backtest(series):
    capital, fee = CFG["presupuesto_usd"], CFG["comision"]
    trades, curve, open_pos = [], [], {}
    timeline = sorted({b["t"] for bars in series.values() for b in bars})
    idx = {s: {b["t"]: i for i, b in enumerate(bars)} for s, bars in series.items()}
    max_bars = CFG["max_minutos_operacion"]  # velas de 1 min
    for t in timeline:
        for sym, bars in series.items():
            i = idx[sym].get(t)
            if i is None:
                continue
            bar, pos = bars[i], open_pos.get(sym)
            if pos:
                exit_price = reason = None
                if bar["l"] <= pos["stop"]:
                    exit_price, reason = pos["stop"], "stop-loss"
                elif bar["h"] >= pos["tp"]:
                    exit_price, reason = pos["tp"], "take-profit"
                elif i - pos["i"] >= max_bars:
                    exit_price, reason = bar["c"], "tiempo 30m"
                elif signal([b["c"] for b in bars[: i + 1]]) == "sell":
                    exit_price, reason = bar["c"], "señal venta"
                if exit_price:
                    gross = pos["qty"] * exit_price * (1 - fee)
                    capital += gross
                    trades.append({"simbolo": sym, "motivo": reason, "pnl": gross - pos["cost"]})
                    del open_pos[sym]
            else:
                grp = CFG["grupos"].get(sym, sym)
                if any(CFG["grupos"].get(s, s) == grp for s in open_pos):
                    continue
                if signal([b["c"] for b in bars[max(0, i - 200): i + 1]]) == "buy":
                    n = position_size(capital, bar["c"])
                    if n < CFG["orden_minima_usd"] or n > capital:
                        continue
                    capital -= n
                    open_pos[sym] = {"i": i, "qty": n * (1 - fee) / bar["c"], "cost": n,
                                     "stop": bar["c"] * (1 - CFG["stop_loss"]),
                                     "tp": bar["c"] * (1 + CFG["take_profit"])}
        curve.append(capital + sum(p["qty"] * series[s][idx[s][t]]["c"] for s, p in open_pos.items() if t in idx[s]))
    final = curve[-1] if curve else capital
    peak = mdd = 0
    for e in curve:
        peak = max(peak, e); mdd = max(mdd, (peak - e) / peak if peak else 0)
    wins = [x for x in trades if x["pnl"] > 0]
    return {"capital_inicial": CFG["presupuesto_usd"], "capital_final": round(final, 2),
            "rentabilidad_%": round((final / CFG["presupuesto_usd"] - 1) * 100, 2),
            "operaciones": len(trades), "win_rate_%": round(len(wins) / len(trades) * 100, 1) if trades else 0,
            "max_drawdown_%": round(mdd * 100, 2)}, trades


def cmd_backtest():
    data = get_bars(CFG["simbolos"], CFG["dias_backtest"] * 1440)
    data = {s: b for s, b in data.items() if len(b) > CFG["sma_lenta"] + 1}
    for s, b in data.items():
        log(f"{s}: {len(b)} velas")
    stats, trades = backtest(data)
    print(json.dumps(stats, indent=2, ensure_ascii=False))
    reasons = {}
    for t in trades:
        reasons[t["motivo"]] = reasons.get(t["motivo"], 0) + 1
    print("Salidas:", reasons)


# ----------------------------------------------------------------- operativa (paper)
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


def cycle(st):
    base = trading_url()
    stocks_open = None
    syms = list(CFG["simbolos"])
    if any(not is_crypto(s) for s in syms):
        try:
            stocks_open = api("GET", base + "/v2/clock").get("is_open", False)
        except Exception as e:
            log(f"reloj: error {e}")
            stocks_open = False
        if not stocks_open:
            syms = [s for s in syms if is_crypto(s) or s in st["posiciones"]]
    try:
        data = get_bars(syms, CFG["minutos_historial"])
    except Exception as e:
        log(f"datos: error {e} -> no se opera este ciclo")
        return
    for sym in syms:
        bars = data.get(sym, [])
        try:
            if len(bars) < CFG["sma_lenta"] + 1:
                continue  # sin datos suficientes, no se opera
            closes = [b["c"] for b in bars]
            price, sig, pos = closes[-1], signal(closes), st["posiciones"].get(sym)
            if pos:
                held = (now() - dt.datetime.fromisoformat(pos["abierta"])).total_seconds() / 60
                reason = ("stop-loss" if price <= pos["stop"] else
                          "take-profit" if price >= pos["tp"] else
                          "tiempo 30m" if held >= CFG["max_minutos_operacion"] else
                          "señal venta" if sig == "sell" else None)
                if reason:
                    if not is_crypto(sym) and not stocks_open:
                        continue
                    api("DELETE", f"{base}/v2/positions/{sym.replace('/', '')}")
                    value = pos["qty"] * price * (1 - CFG["comision"])
                    pnl = value - pos["coste"]
                    st["capital"] += value
                    del st["posiciones"][sym]
                    record_trade({"fecha": now().isoformat(timespec="seconds"), "simbolo": sym, "accion": "VENTA",
                                  "motivo": reason, "precio": price, "importe_usd": round(value, 2),
                                  "pnl_usd": round(pnl, 4), "capital": round(st["capital"], 2)})
                    log(f"VENTA {sym} a {price} ({reason}, {held:.0f} min) pnl {pnl:+.2f} $")
            elif sig == "buy":
                grp = CFG["grupos"].get(sym, sym)
                if any(CFG["grupos"].get(s, s) == grp for s in st["posiciones"]):
                    log(f"{sym}: compra ignorada (ya hay posición en el grupo '{grp}')")
                    continue
                notional = position_size(st["capital"], price)
                if notional < CFG["orden_minima_usd"] or notional > st["capital"]:
                    continue
                ok, why = gemini_check(sym, closes)
                log(f"{sym}: señal de compra -> Gemini {'APRUEBA' if ok else 'RECHAZA'}: {why}")
                if not ok:
                    continue
                api("POST", f"{base}/v2/orders", {"symbol": sym, "notional": str(notional), "side": "buy",
                                                  "type": "market", "time_in_force": "gtc" if is_crypto(sym) else "day"})
                st["capital"] -= notional
                st["posiciones"][sym] = {"qty": notional * (1 - CFG["comision"]) / price, "coste": notional,
                                         "precio": price, "abierta": now().isoformat(),
                                         "stop": price * (1 - CFG["stop_loss"]), "tp": price * (1 + CFG["take_profit"])}
                record_trade({"fecha": now().isoformat(timespec="seconds"), "simbolo": sym, "accion": "COMPRA",
                              "motivo": f"SMA cruce + Gemini: {why}", "precio": price, "importe_usd": notional,
                              "pnl_usd": 0, "capital": round(st["capital"], 2)})
                log(f"COMPRA {sym} {notional}$ a {price}")
        except Exception as e:
            log(f"{sym}: error {e} -> no se opera")


def cmd_run():
    """Bucle rápido. Con MAX_MINUTOS (variable de entorno) se para solo (para GitHub Actions)."""
    limit = float(os.environ.get("MAX_MINUTOS", "0"))
    t0 = time.time()
    st = load_state()
    log(f"Bot en modo {CFG.get('modo', 'paper').upper()} | capital libre {st['capital']:.2f} $ | "
        f"ciclo cada {CFG['segundos_entre_ciclos']} s | Gemini {'ON' if os.environ.get('GEMINI_API_KEY') and CFG.get('usar_gemini') else 'OFF'}")
    last_save = 0
    while True:
        cycle(st)
        if time.time() - last_save > 60:
            save_state(st); last_save = time.time()
        if limit and time.time() - t0 > limit * 60:
            save_state(st)
            log("Fin de turno, se guarda el estado.")
            return
        time.sleep(CFG["segundos_entre_ciclos"])


def cmd_once():
    st = load_state(); cycle(st); save_state(st)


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
