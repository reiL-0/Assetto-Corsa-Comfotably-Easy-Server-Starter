# Endurance — plan y estado

Diseño debatido el 2026-12-06 (Gemini + Codex: `multi-agent-mcp/logs/debate-20261206-134230-193996.md`). Qué hace acServer lo sacamos del decompilado (`~/Documents/acserver-re/decomp/main.c`) y de sus strings, NO de pruebas en juego.

## Fase 1 (en esta rama: `feat/endurance`)
- `SessionIn.classes` = `[{name, models, ballast, restrictor}]`, la más rápida primero. El BoP va a la entry list: lastre/restrictor del slot > clase > general de la sesión; un espectador no lleva lastre.
- `app/classes.py`: `decorate()` añade `Class`, `ClassPosition` y `TeamName` (del `TEAM` de la entry list por `CarID`) a `leaderboard.json`, más `Classes` arriba. `Position` general no cambia.
- Tope por pit boxes: `content.pitboxes(track, layout)` lee `ui_track.json` (`pitboxes`), `list_tracks` lo ofrece como `pitboxes` y `check_pitboxes` rechaza guardar o arrancar con más slots. Una pista que no lo dice no tiene tope.
- Falta: la vista en `/live` (web OPR WP) y el panel del manager (clases y BoP).

## Fase 0 — pruebas en staging con 2 clientes (antes de fiarse de la Fase 2/3)
1. **`GUID=a;b` en un `CAR_n`.** Decompilado: `Driver.GuidsList` se parte con `strings.Split`, el primero es `Driver.Guid` y un coche sin conexión se ofrece a cualquiera de la lista. Probar: reconexión, qué pasa con combustible y daños, y a quién atribuye el resultado.
2. **Pool de espectadores:** K slots con la MISMA lista de GUID. Probar que dos entran a la vez y cada uno toma un slot, y que no roban el de un piloto.
3. **`MandatoryPit` nativo.** Strings del binario: `Recieved MandatoryPit`, `WARNING: pitstop window needs a valid range`. El esquema ya tiene `race_pit_window_start/end`. Probar qué exige, qué informa y si el resultado dice quién lo cumplió.
4. Auto detenido en su pit box (para medir una parada real) y alcance de `setPenalties` (CSP 0.3.1).
5. Sin sesión sin coche: acServer exige un `CAR_n` por conexión (`No slot for GUID`, `NO SLOTS AVAILABLE...`; `SPECTATOR_MODE=1` = panic, ya cubierto por `5e64d73`). El espectador es un slot bloqueado en boxes.

## Pedidos del dueño aún sin diseñar (2026-12-06)
- **Banners** que recuerden hacer el pit (ventana, stint máximo, parada pendiente).
- **Swap conserva el estado del auto** (combustible, daños, neumáticos). acServer vanilla reinicia al reconectar (wiki de ACSM): necesita mitigación CSP o aceptarlo por reglamento — decisión del dueño.
- **Setup parcial por slot:** el primer piloto del slot puede ajustar todo; los siguientes solo ciertas partes (alerones…), no altura ni compresión de la suspensión. Reutilizar el setup firmado / `/admin/setup` del anti-cheat y comparar contra el del primer piloto con lista blanca de campos.
