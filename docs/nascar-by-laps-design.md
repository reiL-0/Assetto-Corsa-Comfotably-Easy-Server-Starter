# NASCAR por vueltas (diseño, 2026-12-15) — sin construir

Petición del dueño: la carrera NASCAR se programa por **vueltas** (no por tiempo ni porcentajes), el overtime alarga las vueltas del servidor en memoria, las **etapas se programan en vueltas**, y al terminar cada etapa sale cuadros con «GANADOR STAGE n». Debatido con Gemini (arquitecto) el 15-dic.

## Hechos verificados
1. `SET_SESSION_INFO` escribe `Laps` en el mismo bloque al que apunta `main.CurrentSession` (decomp `main.c:27460`, asignación `main.c:3536`); se puede subir o bajar en carrera. **Probado en el simulador** (`tests/test_fake_client.py::test_raising_the_laps_of_a_race_in_progress_extends_it_on_the_real_acserver`: 2 vueltas → 4 tras la primera, termina en la 4; sin el comando, en la 2).
2. En cada cruce acServer compara el contador del coche con `Laps` (`==` completa; `Laps <= contador` ignora vueltas extra, `main.c:25544` y `26046`). `has_completed` es irreversible: el aviso de ampliación debe llegar **antes** de que el líder cruce la última vuelta.
3. El **cliente** guarda `currentSession.laps` al empezar (`onNewSession_14004e4a0.c:378`) y no se actualiza. El final lo decide el servidor (`isRaceOver` en línea devuelve `hasPlayerFinished`, puesto por el `has_completed` de cada vuelta), así que la carrera termina bien. Lo viejo es el indicador local de última vuelta (`onRemoteLapCompleted:272`) y lo que lean las apps: CMRT hace `race_finished = vueltas >= session.laps` (`leaderboard/first.lua:341`) y congela intervalos.
4. `ac.getSession(i)` es una «referencia a la estructura» (SDK de CSP): **por probar en un cliente real** si `ac.getSession(i).laps = n` escribe. Si no, parche `ffi` como el de la caja de pit (`docs/pit-box-patch.md`).
5. Hoy `_end_stage` (app/live/nascar.py) dice «FIN DEL STAGE n» y pone amarilla; no hay cuadros ni ganador de etapa.

## Diseño
**Distancia del servidor.** Configuración de la sesión: `laps = total`, sin tiempo. `total` = suma de las vueltas de las etapas.
- Regla: `server_laps = F` (F = vuelta final vigente: `total` o `ot_end`) mientras la bandera sea verde o blanca.
- Con caución y el líder en vuelta `>= F-1`: subir `server_laps` a `F + ot_laps` **de antemano** (queda al menos una vuelta de margen). Si vuelve la verde antes de que el líder cruce `F`, devolverlo a `F`.
- Al arrancar un intento de overtime (verde tras `OT_WAIT`): `server_laps = ot_end` nuevo y se repite la regla.
- El motor emite una acción nueva `("laps", n)` cada vez que el valor necesario cambia; el llamador (`nascar_actions`) la manda.
- **Confirmación**: SET_SESSION_INFO es UDP sin ACK. Tras enviarlo se pide SESSION_INFO y se reenvía cada 200 ms hasta que el `laps` leído coincide (límite 5 s). *(aceptado del debate)*
- **Ventana sin cubrir**: una caución lanzada en la última fracción de segundo antes del cruce final no llega a tiempo (el líder completa bajo amarilla y la carrera acaba así). Es inherente y se documenta; no hay forma de cerrarla.
- Descartado (*fail-open*, `Laps = total + 50` hasta la blanca): todos los clientes cachearían ese total en **todas** las carreras (marcador y CMRT mostrarían 70 vueltas), y la ventana de la blanca tampoco es segura si una amarilla puede cancelarla.

**Etapas por vueltas.** El esquema NASCAR (`app/schemas/servers.py:224`, hoy `shares`) pasa a `stage_laps: [20, 30, 20]`; el motor ya acepta `ends` explícitos (suma acumulada). Las configuraciones guardadas con porcentajes se convierten con su total actual, y la última etapa absorbe el redondeo para que sume exactamente `total`. La web (formulario de la carrera NASCAR) pide vueltas por etapa y muestra el total como suma.

**Fin de etapa.** `_end_stage` añade una acción `("stage_win", n)`; el llamador pone el nombre del coche que **cruzó** la vuelta final de la etapa (el evento `LAP_COMPLETED` con `laps == fin de etapa`, no la tabla en vivo, que tiene jitter). Se muestra como **aviso** con clave propia (`stage-win`, icono de cuadros, «GANADOR STAGE n · nombre», unos 8 s para todos), **no** como estado de bandera: la bandera de cuadros real dispara `_mpit_finish` y detiene lo que solo corre en verde. Después sigue la amarilla de pausa de siempre. Requiere: aviso en `hl_hub.lua` / `opr_hub.lua`, regla en `banner_i18n.py` + muestra en `ops/check_banner_i18n.py` y `tests/notice_texts.json`.

**Cliente.** El estado del hub lleva `laps_total` (el `server_laps` vigente). El hub intenta `ac.getSession(idx).laps = laps_total` (por probar); si el cliente no deja, parche `ffi` desde HLH Banners (fase aparte, necesita cliente real). Con eso CMRT y el indicador nativo ven el total correcto sin tocar CMRT.

**Reinicio del manager a media carrera.** Hoy el motor NASCAR vive en memoria y se pierde (hallazgo de la auditoría 15-dic). Fase posterior: guardar `snapshot()` del motor junto a `rc_flag.json` y reconciliar con SESSION_INFO al volver. Mientras tanto, si no hay motor, el `server_laps` actual manda y la carrera acaba en él.

## Fases y pruebas
1. **Manager (probable ya)**: acción `laps` + confirmación; `stage_laps` + conversión; acción `stage_win`; tests de motor (puros) y del simulador real: etapa con cuadros y ganador, amarilla en la última vuelta → `server_laps` sube antes del cruce, verde antes del cruce → vuelve, doble overtime, UDP perdido (reenvío), doblados.
2. **Web/hub**: aviso `stage-win` + i18n + formulario por vueltas; `laps_total` en el estado.
3. **Cliente real (piloto)**: prueba de escritura `ac.getSession(...).laps`; si falla, parche `ffi`.
4. **Reinicio**: persistencia del motor.

Casos a probar a mano en staging con bots: meta por pits, cambio de líder en la vuelta final, caución a un segundo de la meta.
