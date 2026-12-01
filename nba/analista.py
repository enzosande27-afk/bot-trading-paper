#!/usr/bin/env python3
"""
Analista de apuestas NBA (simulación) — datos gratis de ESPN (resultados + cuotas DraftKings).

Cada día:
  1. Actualiza el historial de partidos y liquida las apuestas de días anteriores
  2. Calcula un rating Elo por equipo (con margen de victoria, ventaja de campo y back-to-backs)
     y un modelo de puntos para los totales
  3. Compara sus probabilidades con las cuotas y apuesta (en simulación) solo donde ve valor:
       - moneyline, hándicap (spread) y over/under
       - tamaño de apuesta con Kelly fraccionado
       - descarta apuestas si la cuota se ha movido en contra (el mercado sabe algo: lesiones...)
       - descarta si el modelo discrepa demasiado del mercado (falta de información)
  4. Escribe informe.md con el bankroll, el ROI y las apuestas del día

Solo librería estándar de Python.  Uso: python analista.py [diario|backtest|informe]
"""
import json, os, sys, csv, math, datetime as dt, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
GAMES_FILE = os.path.join(HERE, "partidos.json")
BETS_FILE = os.path.join(HERE, "apuestas.csv")
REPORT_FILE = os.path.join(HERE, "informe.md")
LOG_FILE = os.path.join(HERE, "analista.log")
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
FIELDS = ["id", "fecha_apuesta", "fecha_partido", "partido", "mercado", "seleccion", "linea", "cuota",
          "prob_modelo", "prob_mercado", "valor_%", "stake", "estado", "beneficio", "cuota_cierre", "bankroll"]

UTC = dt.timezone.utc
ET = dt.timezone(dt.timedelta(hours=-5))   # hora de la costa este (aprox., suficiente para fechas de partido)


def log(msg):
    line = f"[{dt.datetime.now(UTC).strftime('%Y-%m-%d %H:%M')}Z] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# ----------------------------------------------------------------- datos ESPN
def fetch_day(d):
    url = f"{ESPN}?dates={d.strftime('%Y%m%d')}&limit=100"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            if attempt == 2:
                raise
    return {}


def american_to_decimal(a):
    try:
        a = float(str(a).replace("+", ""))
    except (TypeError, ValueError):
        return None
    if a == 0:
        return None
    return 1 + (a / 100 if a > 0 else 100 / -a)


def _get(d, *path):
    for p in path:
        if isinstance(d, list):
            d = d[p] if len(d) > p else None
        elif isinstance(d, dict):
            d = d.get(p)
        if d is None:
            return None
    return d


def parse_event(ev):
    comp = (ev.get("competitions") or [{}])[0]
    teams = {c.get("homeAway"): c for c in comp.get("competitors", [])}
    if "home" not in teams or "away" not in teams:
        return None
    h, a = teams["home"], teams["away"]
    g = {
        "id": ev.get("id"),
        "fecha": ev.get("date"),
        "local": _get(h, "team", "abbreviation"), "visitante": _get(a, "team", "abbreviation"),
        "local_nombre": _get(h, "team", "displayName"), "visitante_nombre": _get(a, "team", "displayName"),
        "terminado": bool(_get(comp, "status", "type", "completed")),
        "pts_local": None, "pts_visitante": None, "cuotas": None,
    }
    if g["terminado"]:
        try:
            g["pts_local"], g["pts_visitante"] = int(h.get("score")), int(a.get("score"))
        except (TypeError, ValueError):
            g["terminado"] = False
    odds = (comp.get("odds") or [None])[0]
    if odds:
        def both(market, side, field):
            o = _get(odds, market, side, "open", field)
            c = _get(odds, market, side, "close", field)
            if c is None:
                c = _get(odds, market, side, "current", field)
            return o, (c if c is not None else o)
        q = {"proveedor": _get(odds, "provider", "name")}
        for side, key in (("home", "local"), ("away", "visitante")):
            o, c = both("moneyline", side, "odds")
            q[f"ml_{key}"] = (american_to_decimal(o), american_to_decimal(c))
            lo, lc = both("pointSpread", side, "line")
            oo, oc = both("pointSpread", side, "odds")
            q[f"sp_{key}"] = (_num(lo), _num(lc), american_to_decimal(oo), american_to_decimal(oc))
        for side in ("over", "under"):
            lo, lc = both("total", side, "line")
            oo, oc = both("total", side, "odds")
            q[f"tot_{side}"] = (_num(lo), _num(lc), american_to_decimal(oo), american_to_decimal(oc))
        if q.get("tot_over") and q["tot_over"][1] is None and odds.get("overUnder"):
            q["tot_over"] = (None, float(odds["overUnder"]), None, None)
        g["cuotas"] = q
    return g


def _num(x):
    if x is None:
        return None
    s = str(x).lower().lstrip("ou").replace("+", "")
    try:
        return float(s)
    except ValueError:
        return None


def load_games():
    if os.path.exists(GAMES_FILE):
        return json.load(open(GAMES_FILE, encoding="utf-8"))
    return {"hasta": None, "partidos": {}}


def update_history(db):
    """Descarga los días que faltan hasta ayer (hora ET)."""
    today_et = dt.datetime.now(UTC).astimezone(ET).date()
    start = dt.date.fromisoformat(db["hasta"]) + dt.timedelta(days=1) if db["hasta"] else dt.date.fromisoformat(CFG["inicio_historial"])
    d, n = start, 0
    while d < today_et:
        try:
            data = fetch_day(d)
            for ev in data.get("events", []):
                g = parse_event(ev)
                if g and g["terminado"]:
                    old = db["partidos"].get(g["id"], {})
                    if old.get("cuotas") and not g.get("cuotas"):
                        g["cuotas"] = old["cuotas"]
                    db["partidos"][g["id"]] = g
                    n += 1
            db["hasta"] = d.isoformat()
        except Exception as e:
            log(f"historial {d}: error {e} (se reintenta en la próxima ejecución)")
            break
        d += dt.timedelta(days=1)
    log(f"Historial actualizado hasta {db['hasta']} (+{n} partidos, total {len(db['partidos'])})")
    json.dump(db, open(GAMES_FILE, "w", encoding="utf-8"))


# ----------------------------------------------------------------- modelo
def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


class Model:
    def __init__(self):
        self.elo, self.last_game, self.pts_for, self.pts_against = {}, {}, {}, {}
        self.season = None

    def rating(self, t):
        return self.elo.get(t, 1500.0)

    def _season_of(self, iso):
        d = dt.date.fromisoformat(iso[:10])
        return d.year if d.month >= 8 else d.year - 1

    def rest_adj(self, team, when):
        last = self.last_game.get(team)
        if last and (dt.date.fromisoformat(when[:10]) - dt.date.fromisoformat(last[:10])).days <= 1:
            return -CFG["elo_back_to_back"]
        return 0.0

    def diff(self, g):
        """Diferencia Elo local - visitante con ventaja de campo y descanso."""
        return (self.rating(g["local"]) + CFG["elo_ventaja_local"] + self.rest_adj(g["local"], g["fecha"])
                - self.rating(g["visitante"]) - self.rest_adj(g["visitante"], g["fecha"]))

    def predict(self, g):
        d = self.diff(g)
        p_home = 1 / (1 + 10 ** (-d / 400))
        margin = d / CFG["elo_por_punto"]
        exp_total = None
        hf, ha = self.pts_for.get(g["local"], []), self.pts_against.get(g["local"], [])
        af, aa = self.pts_for.get(g["visitante"], []), self.pts_against.get(g["visitante"], [])
        n = CFG["partidos_forma"]
        if min(len(hf), len(af)) >= 5:
            avg = lambda x: sum(x[-n:]) / len(x[-n:])
            exp_total = (avg(hf) + avg(aa)) / 2 + (avg(af) + avg(ha)) / 2
        return p_home, margin, exp_total

    def update(self, g):
        s = self._season_of(g["fecha"])
        if self.season is not None and s != self.season:      # nueva temporada: regresión a la media
            self.elo = {t: 0.75 * r + 0.25 * 1505 for t, r in self.elo.items()}
            self.pts_for, self.pts_against = {}, {}
        self.season = s
        d = self.diff(g)
        mov = g["pts_local"] - g["pts_visitante"]
        p_home = 1 / (1 + 10 ** (-d / 400))
        result = 1.0 if mov > 0 else 0.0
        elo_w = d if mov > 0 else -d
        mult = ((abs(mov) + 3) ** 0.8) / (7.5 + 0.006 * elo_w)
        delta = CFG["elo_k"] * mult * (result - p_home)
        self.elo[g["local"]] = self.rating(g["local"]) + delta
        self.elo[g["visitante"]] = self.rating(g["visitante"]) - delta
        for t, pf, pa in ((g["local"], g["pts_local"], g["pts_visitante"]), (g["visitante"], g["pts_visitante"], g["pts_local"])):
            self.pts_for.setdefault(t, []).append(pf)
            self.pts_against.setdefault(t, []).append(pa)
            self.last_game[t] = g["fecha"]


def build_model(games):
    m = Model()
    for g in sorted(games, key=lambda x: x["fecha"]):
        m.update(g)
    return m


# ----------------------------------------------------------------- búsqueda de valor
def candidates(g, m):
    """Todas las apuestas posibles del partido con su probabilidad según el modelo y según el mercado."""
    q = g.get("cuotas") or {}
    p_home, margin, exp_total = m.predict(g)
    out = []
    # moneyline
    (oh, ch), (oa, ca) = q.get("ml_local", (None, None)), q.get("ml_visitante", (None, None))
    if ch and ca:
        fair_h = (1 / ch) / (1 / ch + 1 / ca)
        out.append(("moneyline", g["local"], None, ch, p_home, fair_h, oh))
        out.append(("moneyline", g["visitante"], None, ca, 1 - p_home, 1 - fair_h, oa))
    # hándicap
    sh, sa = q.get("sp_local"), q.get("sp_visitante")
    if sh and sa and sh[1] is not None and sh[3] and sa[3]:
        line_h = sh[1]
        p_cover_h = 1 - norm_cdf((-line_h - margin) / CFG["desv_margen"])
        fair_h = (1 / sh[3]) / (1 / sh[3] + 1 / sa[3])
        out.append(("handicap", g["local"], line_h, sh[3], p_cover_h, fair_h, sh[0]))
        out.append(("handicap", g["visitante"], -line_h, sa[3], 1 - p_cover_h, 1 - fair_h, sa[0]))
    # totales
    to, tu = q.get("tot_over"), q.get("tot_under")
    if exp_total and to and tu and to[1] and to[3] and tu[3]:
        line = to[1]
        p_over = 1 - norm_cdf((line - exp_total) / CFG["desv_total"])
        fair_o = (1 / to[3]) / (1 / to[3] + 1 / tu[3])
        out.append(("total", "over", line, to[3], p_over, fair_o, to[0]))
        out.append(("total", "under", line, tu[3], 1 - p_over, 1 - fair_o, tu[0]))
    return out, (p_home, margin, exp_total)


def moved_against(mkt, line_now, open_ref, odds_now):
    """True si el mercado se ha movido claramente en contra de la selección desde la apertura."""
    if open_ref is None:
        return False
    if mkt == "moneyline":       # open_ref = cuota decimal de apertura
        return (1 / odds_now) - (1 / open_ref) < -CFG["filtro_movimiento_prob"]
    return False                 # en hándicap/total la línea de apertura se compara aparte


def pick_bets(g, m, bankroll):
    cands, pred = candidates(g, m)
    best = None
    for mkt, sel, line, odds, p, fair, open_ref in cands:
        if not odds or odds <= 1.01:
            continue
        ev = p * odds - 1
        if ev < CFG["valor_minimo"][mkt]:
            continue
        if abs(p - fair) > CFG["max_discrepancia_mercado"]:
            continue                       # demasiado lejos del mercado: probablemente nos falta información
        if moved_against(mkt, line, open_ref, odds):
            continue
        if mkt in ("handicap", "total"):
            sp = (g["cuotas"] or {}).get({"handicap": "sp_local" if sel == g["local"] else "sp_visitante",
                                          "total": "tot_over" if sel == "over" else "tot_under"}[mkt])
            if sp and sp[0] is not None and sp[1] is not None:
                drift = sp[1] - sp[0]
                against = (drift < 0) if mkt == "handicap" else ((drift > 0) if sel == "over" else (drift < 0))
                if against and abs(drift) >= CFG["filtro_movimiento_puntos"]:
                    continue
        kelly = (p * odds - 1) / (odds - 1)
        stake = round(min(kelly * CFG["fraccion_kelly"], CFG["max_stake_pct"]) * bankroll, 2)
        if stake < CFG["stake_minimo"]:
            continue
        cand = {"mercado": mkt, "seleccion": sel, "linea": line, "cuota": round(odds, 3),
                "prob_modelo": round(p, 4), "prob_mercado": round(fair, 4), "valor": round(ev * 100, 2), "stake": stake}
        if best is None or cand["valor"] > best["valor"]:
            best = cand
    return best, pred


# ----------------------------------------------------------------- registro de apuestas
def load_bets():
    if not os.path.exists(BETS_FILE):
        return []
    return list(csv.DictReader(open(BETS_FILE, encoding="utf-8")))


def save_bets(rows):
    with open(BETS_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})


def bankroll_now(rows):
    b = CFG["bankroll_inicial"]
    for r in rows:
        if r["estado"] in ("ganada", "perdida", "nula"):
            b += float(r["beneficio"])
    return b


def settle(rows, db, quiet=False):
    changed = 0
    for r in rows:
        if r["estado"] != "pendiente":
            continue
        g = db["partidos"].get(r["id"])
        if not g or not g.get("terminado"):
            continue
        hl, vs = g["pts_local"], g["pts_visitante"]
        stake, odds = float(r["stake"]), float(r["cuota"])
        if r["mercado"] == "moneyline":
            won = (hl > vs) if r["seleccion"] == g["local"] else (vs > hl)
            res = "ganada" if won else "perdida"
        elif r["mercado"] == "handicap":
            margin = (hl - vs) if r["seleccion"] == g["local"] else (vs - hl)
            v = margin + float(r["linea"])
            res = "ganada" if v > 0 else ("nula" if v == 0 else "perdida")
        else:
            tot = hl + vs
            v = (tot - float(r["linea"])) * (1 if r["seleccion"] == "over" else -1)
            res = "ganada" if v > 0 else ("nula" if v == 0 else "perdida")
        r["estado"] = res
        r["beneficio"] = round(stake * (odds - 1), 2) if res == "ganada" else (0 if res == "nula" else -stake)
        q = g.get("cuotas") or {}
        key = {"moneyline": "ml_local" if r["seleccion"] == g["local"] else "ml_visitante",
               "handicap": "sp_local" if r["seleccion"] == g["local"] else "sp_visitante",
               "total": "tot_over" if r["seleccion"] == "over" else "tot_under"}[r["mercado"]]
        val = q.get(key)
        if val:
            r["cuota_cierre"] = round(val[1], 3) if r["mercado"] == "moneyline" and val[1] else (val[3] and round(val[3], 3)) or ""
        changed += 1
    b = CFG["bankroll_inicial"]
    for r in rows:
        if r["estado"] in ("ganada", "perdida", "nula"):
            b += float(r["beneficio"]); r["bankroll"] = round(b, 2)
    if changed and not quiet:
        log(f"Liquidadas {changed} apuestas")
    return rows


# ----------------------------------------------------------------- comandos
def cmd_diario():
    db = load_games()
    update_history(db)
    rows = settle(load_bets(), db)
    m = build_model(list(db["partidos"].values()))
    bankroll = bankroll_now(rows)
    already = {(r["id"]) for r in rows}
    today_et = dt.datetime.now(UTC).astimezone(ET).date()
    picks_today, analysis = [], []
    try:
        data = fetch_day(today_et)
    except Exception as e:
        log(f"partidos de hoy: error {e}")
        data = {}
    n_today = 0
    for ev in data.get("events", []):
        g = parse_event(ev)
        if not g or g["terminado"]:
            continue
        start = dt.datetime.fromisoformat(g["fecha"].replace("Z", "+00:00"))
        if start <= dt.datetime.now(UTC) + dt.timedelta(minutes=10):
            continue                                   # ya empezado o a punto
        best, (p_home, margin, exp_total) = pick_bets(g, m, bankroll)
        analysis.append((g, p_home, margin, exp_total, best))
        if best and g["id"] not in already and n_today < CFG["max_apuestas_dia"]:
            n_today += 1
            row = {"id": g["id"], "fecha_apuesta": dt.datetime.now(UTC).isoformat(timespec="minutes"),
                   "fecha_partido": g["fecha"], "partido": f"{g['visitante']} @ {g['local']}",
                   "mercado": best["mercado"], "seleccion": best["seleccion"], "linea": best["linea"] if best["linea"] is not None else "",
                   "cuota": best["cuota"], "prob_modelo": best["prob_modelo"], "prob_mercado": best["prob_mercado"],
                   "valor_%": best["valor"], "stake": best["stake"], "estado": "pendiente", "beneficio": "", "cuota_cierre": "", "bankroll": ""}
            rows.append(row); picks_today.append(row)
            log(f"APUESTA {row['partido']}: {best['mercado']} {best['seleccion']}{' ' + str(best['linea']) if best['linea'] is not None else ''} @ {best['cuota']} "
                f"| modelo {best['prob_modelo']:.1%} vs mercado {best['prob_mercado']:.1%} | valor {best['valor']}% | {best['stake']} €")
    save_bets(rows)
    write_report(rows, analysis, m)
    log(f"Partidos analizados hoy: {len(analysis)} | apuestas nuevas: {len(picks_today)} | bankroll {bankroll_now(rows):.2f} €")


def stats(rows):
    done = [r for r in rows if r["estado"] in ("ganada", "perdida", "nula")]
    staked = sum(float(r["stake"]) for r in done)
    profit = sum(float(r["beneficio"]) for r in done)
    wins = sum(1 for r in done if r["estado"] == "ganada")
    clv = [float(r["cuota"]) / float(r["cuota_cierre"]) - 1 for r in done if r.get("cuota_cierre") not in ("", None, "0")]
    by = {}
    for r in done:
        b = by.setdefault(r["mercado"], [0, 0.0, 0.0])
        b[0] += 1; b[1] += float(r["stake"]); b[2] += float(r["beneficio"])
    return {"n": len(done), "pendientes": sum(1 for r in rows if r["estado"] == "pendiente"), "ganadas": wins,
            "apostado": staked, "beneficio": profit, "roi": profit / staked * 100 if staked else 0,
            "clv": sum(clv) / len(clv) * 100 if clv else None, "por_mercado": by}


def write_report(rows, analysis, m):
    s = stats(rows)
    b = bankroll_now(rows)
    L = [f"# Analista NBA — informe ({dt.datetime.now(UTC).astimezone(dt.timezone(dt.timedelta(hours=1))).strftime('%d/%m/%Y %H:%M')} h España)", "",
         "> Simulación: no se apuesta dinero real.", "",
         "## Resultados", "",
         f"| Bankroll | Apuestas cerradas | Acierto | Apostado | Beneficio | ROI | CLV medio |",
         f"|---|---|---|---|---|---|---|",
         f"| **{b:.2f} €** (inicio {CFG['bankroll_inicial']} €) | {s['n']} ({s['pendientes']} pendientes) | "
         f"{(s['ganadas'] / s['n'] * 100 if s['n'] else 0):.1f}% | {s['apostado']:.2f} € | {s['beneficio']:+.2f} € | {s['roi']:+.2f}% | "
         f"{'%+.2f%%' % s['clv'] if s['clv'] is not None else '—'} |", ""]
    if s["por_mercado"]:
        L += ["| Mercado | Apuestas | Beneficio | ROI |", "|---|---|---|---|"]
        for k, (n, st, pr) in s["por_mercado"].items():
            L.append(f"| {k} | {n} | {pr:+.2f} € | {pr / st * 100 if st else 0:+.1f}% |")
        L.append("")
    L += ["## Partidos de hoy", "", "| Partido | Prob. local (modelo) | Margen previsto | Total previsto | Apuesta |", "|---|---|---|---|---|"]
    for g, p, mg, tot, best in analysis:
        bet = f"**{best['mercado']} {best['seleccion']}{' ' + str(best['linea']) if best['linea'] is not None else ''} @ {best['cuota']}** (valor {best['valor']}%, {best['stake']} €)" if best else "sin valor"
        L.append(f"| {g['visitante']} @ {g['local']} | {p:.1%} | {g['local']} {mg:+.1f} | {f'{tot:.1f}' if tot else '—'} | {bet} |")
    L += ["", "## Ranking Elo", "", "| # | Equipo | Elo |", "|---|---|---|"]
    for i, (t, r) in enumerate(sorted(m.elo.items(), key=lambda x: -x[1]), 1):
        L.append(f"| {i} | {t} | {r:.0f} |")
    L += ["", "## Últimas apuestas", "", "| Partido | Apuesta | Cuota | Stake | Resultado |", "|---|---|---|---|---|"]
    for r in rows[-15:][::-1]:
        L.append(f"| {r['partido']} | {r['mercado']} {r['seleccion']} {r['linea']} | {r['cuota']} | {r['stake']} € | "
                 f"{r['estado']} {('(' + str(r['beneficio']) + ' €)') if r['beneficio'] not in ('', None) else ''} |")
    open(REPORT_FILE, "w", encoding="utf-8").write("\n".join(L) + "\n")


def cmd_backtest():
    """Simula la temporada actual: para cada partido usa el modelo entrenado solo con partidos anteriores."""
    db = load_games()
    update_history(db)
    games = sorted(db["partidos"].values(), key=lambda x: x["fecha"])
    m, bankroll, res = Model(), CFG["bankroll_inicial"], []
    warm = dt.date.fromisoformat(CFG["inicio_backtest"])
    for g in games:
        if dt.date.fromisoformat(g["fecha"][:10]) >= warm and g.get("cuotas"):
            best, _ = pick_bets(g, m, bankroll)
            if best:
                rows = settle([{"id": g["id"], "mercado": best["mercado"], "seleccion": best["seleccion"],
                                "linea": best["linea"] if best["linea"] is not None else 0, "cuota": best["cuota"],
                                "stake": best["stake"], "estado": "pendiente"}], {"partidos": {g["id"]: g}}, quiet=True)
                bankroll += float(rows[0]["beneficio"]); res.append(rows[0])
        m.update(g)
    s = stats(res)
    print(json.dumps({"apuestas": s["n"], "acierto_%": round(s["ganadas"] / s["n"] * 100, 1) if s["n"] else 0,
                      "beneficio": round(s["beneficio"], 2), "roi_%": round(s["roi"], 2), "bankroll_final": round(bankroll, 2),
                      "por_mercado": s["por_mercado"]}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    {"diario": cmd_diario, "backtest": cmd_backtest,
     "informe": lambda: write_report(load_bets(), [], build_model(list(load_games()["partidos"].values())))}[
        sys.argv[1] if len(sys.argv) > 1 else "diario"]()
