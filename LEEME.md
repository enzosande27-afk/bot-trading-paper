# Bot de trading rápido (paper) — Alpaca + Gemini

- Velas de 1 minuto, revisa el mercado cada 20 segundos
- Compra cuando la SMA 9 cruza por encima de la SMA 21 y Gemini da el visto bueno
- Vende por stop-loss (-1,5 %), take-profit (+3 %), cruce a la baja o a los 30 minutos como máximo
- Capital: 1000 $ simulados, hasta 250 $ por operación, 1 posición por grupo correlacionado
- Mercados: BTC, ETH, SOL, DOGE, AVAX, SHIB, LINK (24/7), TSLA, COIN, MSTR (horario de EE. UU.)

## Puesta en marcha en GitHub (gratis, 24/7)
1. Crea el repositorio público `bot-trading-paper`.
2. Sube `bot.py`, `config.json`, `LEEME.md` y `.github/workflows/bot.yml`.
3. En Settings → Secrets and variables → Actions → New repository secret, crea:
   - `ALPACA_KEY` y `ALPACA_SECRET` (Alpaca → Paper → API Keys → Generate)
   - `GEMINI_API_KEY`
4. En la pestaña Actions, activa los workflows y pulsa "Run workflow" en `bot-trading`.

GitHub lo ejecuta en turnos de unas 6 horas seguidas. Al terminar cada turno guarda
`operaciones.csv`, `estado.json` y `bot.log` en el repositorio, y el siguiente turno empieza solo.

## Comandos (si lo quieres ejecutar en tu ordenador)
```
python bot.py backtest   # prueba con datos reales de los últimos 7 días
python bot.py run        # bucle rápido
python bot.py resumen    # resultados
```
