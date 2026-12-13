# Informe vdriver (bots como pilotos reales) — 2026-12-12/13

Rama `feat/vdriver` (desde `staging`), **sin desplegar, nada en producción**.

## Qué hacen ahora los bots
- Paquete de posición completo como el cliente real (decompilado `sendCarPosition`): rotación con roll, 4 ruedas independientes, volante, rpm, marcha, estado (`ops/kinematics.py`).
- Pace car y bots de carrera: curvatura real, seguimiento, adelantamientos solo en recta, banderas (amarilla, VSC/FCY, final), salida con luces y reacción, salida en falso modelada (solo para probar el juez).
- Boxes: cada bot tiene su caja, cierra la vuelta al cruzar la meta del pit lane, espera hueco a la salida, no sale delante de un coche que llega, los coches del pit lane que van por el ancho de la pista llenan el carril (se les hace cola).

## Banco sobre todas las pistas instaladas (OPR + Grid, 64 layouts)
`python3 ops/race_sim_all.py <opr> <grid> --cars 8 --laps 2 --pit-every 60`
Evolución: 11/64 → 31 → 52 → **61/64** limpias.

Quedan (≈1 %):
- `t78_hockenheimring/gp`: roce 1,15 m en el conector de entrada a boxes (queda a >3 m de la línea y no cuenta como "en pista").
- `jr_daytona/rallycross`: salto 0,51 m a 47 km/h (pista muy cerrada).
- `mirandopolis/-`: línea ruidosa (sobre-agarre 17,8) y **sin cajas en los datos**.
- 22 layouts sin cajas en el manager (hay que volver a subir la pista): fn_bahrain ×6, rj_imola_2024, vir ×6, authentic_gateway, vrc_mexico, kleine_nordschleife…

## QA
Gemini (2 pasadas; Codex cancelado). Cada hallazgo verificado en código: ~16 reales arreglados, 4 falsos descartados (signo lateral medido con cliente real; bandera roja no existe en `flag`).

## Para decidir contigo (mañana)
1. **Salida en falso configurable**: con el hub el manager fuerza `START_RULE=0`. Opciones: regla nativa del juego (1 teletransporte a boxes / 2 drive-through) o juez del manager (ventana 12 s, umbral 0,35 m, penalización configurable por servidor/liga). Recomiendo el juez del manager (el juego bloquea la marcha hasta las luces).
2. **Reasignar cajones**: se puede. La caja es `AC_PIT_<plaza>`, es decir, qué GUID ocupa qué plaza; se aplica al reiniciar el servidor. Propuesta: vista «Cajones» en el panel, arrastrando pilotos, con posiciones desde `pace_pits`. Un coche compartido (`a;b`) usa una caja.
3. Fix aparte, sin desplegar: `fix/anticheat-metrics-value` (18 tracebacks/48 h en producción por `value='ai'`).
4. Web en staging bloqueado por `check_i18n.js` (traducciones inglesas ajenas faltantes).
