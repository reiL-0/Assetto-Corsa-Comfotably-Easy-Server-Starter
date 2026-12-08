# Endurance — plan y estado

Diseño debatido el 2026-12-06 (Gemini + Codex: `multi-agent-mcp/logs/debate-20261206-134230-193996.md`). Qué hace acServer lo sacamos del decompilado (`~/Documents/acserver-re/decomp/main.c`) y de sus strings, NO de pruebas en juego.

## Fase 1 (en esta rama: `feat/endurance`)
- `SessionIn.classes` = `[{name, models, ballast, restrictor}]`, la más rápida primero. El BoP va a la entry list: lastre/restrictor del slot > clase > general de la sesión; un espectador no lleva lastre.
- `app/classes.py`: `decorate()` añade `Class`, `ClassPosition` y `TeamName` (del `TEAM` de la entry list por `CarID`) a `leaderboard.json`, más `Classes` arriba. `Position` general no cambia.
- Tope por pit boxes: `content.pitboxes(track, layout)` lee `ui_track.json` (`pitboxes`), `list_tracks` lo ofrece como `pitboxes` y `check_pitboxes` rechaza guardar o arrancar con más slots. Una pista que no lo dice no tiene tope.
- Falta: la vista en `/live` (web OPR WP) y el panel del manager (clases y BoP).

## Fase 2 (hecha en esta rama)
- **Coche compartido:** una entrada con `GUID=a;b` es UN coche. `LiveBoard.shared` (los `car_id` con `;`, `app/endurance.py`) hace que el tablero conserve vueltas y posición aunque cambie el piloto; sin eso el relevo salía como otra fila con 0 vueltas. Se carga al conectar el cliente ACSP y se refresca en cada `apply`.
- **Equipos:** `SessionIn.team_cars` (evento de liga): los miembros del mismo `team` y modelo comparten coche. El nombre del equipo distingue los coches («Rojo #1», «Rojo #2»). Sin el interruptor, `team` sigue siendo una etiqueta.
- **Espectadores:** `SessionIn.spectator_slots` = K slots con la MISMA lista de Steam IDs de los espectadores, en vez de un slot cada uno.
- **Entrega del coche (`swap_fresh`):** apagado, quien releva recibe combustible, daños y desgaste del anterior; encendido, otro piloto lo recibe nuevo (el mismo piloto que reconecta, como lo dejó).
- **Long pit (`long_pit_s`, 2026-12-08):** solo carrera y coche compartido. Quien entra antes de que pasen N s desde que salió el piloto queda frenado en boxes (hub, `pit_hold` etapa 8 con los segundos); si el manager lo ve alejarse > 20 m de donde apareció, un drive-through (`FlagDue` `long_pit`). En memoria: un reinicio del manager libera el coche. `app/longpit.py`.
- **Entrada tardía:** NO implementada a propósito. El mecanismo nativo es `pickup: false` (la liga lo pone solo sin coches compartidos); si cierra también a los relevos de un coche compartido es justo la prueba 1 de la Fase 0. Una regla `late_join_min` que expulse puede chocar con los relevos: se decide con esa prueba.
- **Esperar el auto (2026-12-07):** con coche compartido la liga arranca con `pickup: true` y la lista cerrada (sin pickup, un segundo piloto entraba en la MISMA plaza; medido en el sim). `wake.swap_view` enseña en `/JSON|<steam id>` solo la plaza propia y sin «reservada», que es lo que Content Manager pide para su auto-join. Con varios modelos el piloto elige su coche en CM, y si hay contraseña CM se la pide. Sin probar con CM real.

## Fase 3 (hecha en esta rama)
- Cada `Driver` guarda sus `stints` (quién, desde cuándo, hasta cuándo). Los consecutivos del mismo piloto cuentan como una tirada (una reconexión tras un choque no es un relevo).
- `SessionIn.endurance` = `{max_stint_min, min_drive_min, warn_before_min}` (0 = sin regla).
- Aviso por chat al piloto `warn_before_min` antes de agotar la tirada y otro al agotarla; una vez por tirada (cada ~10 s mira `ACSPClient.sweep`).
- `GET /servers/{id}/endurance[?final=true]`: tiradas, tiempo por piloto y faltas (`max_stint`; con `final`, también `min_drive`). Es una PROPUESTA para los comisarios: nada se sanciona solo. `min_pit_s` y mínimo de paradas NO están: dependen de saber cuándo está parado el coche (prueba 4 de la Fase 0).
- Pendiente de hub/web: banner de pit (HLH-Banners), candado de boxes del espectador, panel de clases/BoP, estado del auto en el relevo, setup parcial.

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

## Medido en el sim con pilotos falsos (2026-12-06, `tests/test_endurance_sim.py`)
- **El relevo `GUID=a;b` lo acepta el acServer real:** A y B toman el mismo `CAR_0`, las vueltas se suman en el tablero y otro piloto (C) sigue en su coche.
- **PROBLEMA:** por ACSP el servidor da el PRIMER Steam ID de la entrada y el `DRIVERNAME` de la entrada para todos (el nombre del handshake no se usa). El tablero escribe el stint de B como si fuera de A: no se sabe quién conduce. Hace falta otro testigo: el hub CSP del propio piloto avisa de su Steam ID por chat (`ac.getUserSteamID()` existe) y el manager solo lo acepta si está en la lista del coche. Efecto colateral a vigilar: el token automático de telemetría (`_claim_issue`) se emite al GUID que el tablero cree que está en el coche.
- No se puede medir sin el juego: combustible/daños al relevo (lo guarda el cliente, no el servidor).
- Bots: `ops/race_bot.py` (frena para las curvas, hace cola detrás del coche de delante, para en su box) sobre `PaceBot`; faros siempre encendidos (bit 0x20 del estado); el pace car frena en curva continua (antes el recorte a 80 km/h en la entrada y el 10→0 en la caja eran un frenazo seco).

## Plan de apoyo del CSP (debate 2026-12-06: multi-agent-mcp/logs/debate-20261206-192851-193996.md)
Decidido: ACSP no dice quién conduce un coche compartido; el hub (`ac.getUserSteamID()`) lo dice por chat y el manager lo valida contra la lista del coche. Sin parchear el acServer.
- **F0 spike en juego (2 clientes):** `ac.getUserSteamID()`, chat/OnlineEvent (≤175 B, ≥200 ms), firma de `setCarNoInput`, `physics.set*` online, unidades de `tyreWear` vs `setTyresVirtualKM`.
- **F1 identidad y token:** `LiveBoard.apply` separa `claimed_guid` (HLHWHO) de `acsp_guid` (el sweep `car_info` pisaba el GUID cada 10 s y reabría el stint del primer piloto: confirmado en `board.new_connection`). `_claim_issue`/`_claim_deliver` atados a `conn_gen` (se invalida al desconectar); token solo tras HLHWHO en coche compartido. `HLHWHO:<steamid>` decimal estricto, ≤175 B, cada 5 s hasta ACK (`/api/csp/state`), límite por slot y global. Sin HLHWHO el stint queda provisional («sin verificar»), se reasigna al confirmar y a los 60 s el coche recibe un aviso de que falta el hub; nada se sanciona.
- **F2 banners y espectador:** `endurance.remind` pasa a avisos dirigidos (`pit_soon`, `pit_now`: clave en `banner_i18n.py`, imagen en `static/csp/banners`, `test_notice_texts`); `spectator: bool` en el estado para el candado cooperativo (`setCarNoInput`); se conservan los slots explícitos de `share_cars`.
- **F3 estado del auto:** hub → sitio (`/api/csp/carstate`, token automático) → manager (`race-control/car-state`, como el `setup-report`); envoltorio `{server_id, slot, session_nonce, conn_gen, seq, ttl}`, valores acotados, se aplica una sola vez si no caduca. Campos físicos según F0.
- **F4 setup parcial:** lectura `ac.getSetupSpinners()` al salir de boxes y comparación informativa con lista blanca frente al setup del primer piloto, en `/admin/setup`.
- **Pruebas:** sim con piloto falso que manda chat (`FakeDriver.chat` por añadir): sweeps, reconexión, claims duplicados/concurrentes, reinicio, TTL, banners, espectador. Solo en juego: F0 y un relevo real.

## Construido el 2026-12-06 (F1–F4, sin probar en juego)

- **Quién conduce:** `HLHWHO:<steam id>:<nombre>` por chat; respuesta privada `HLHWHOOK:<id>`. Se repite cada 60 s. Un compañero del mismo coche podría hacerse pasar por otro; nadie de fuera.
- **Banners:** `pit-soon` y `pit-now` (con chat de respaldo si no hay hub). Cupos de espectador: coche inmóvil (`physics.setCarNoInput`).
- **Estado del auto:** `HLHSTATE:gasolina:daño×4:motor:km_virtuales×4`, por chat (no por HTTP como decía el plan: el chat ya dice de qué coche viene). Se entrega una vez por conexión; se olvida en cada sesión. Sin daño de suspensión (se lee 0–1 y se escribe en km/h: medir en juego).
- **Setup:** sin setup fijo, la referencia es el del primer piloto; libres alerones, presiones, neumáticos y cabina. Solo informa (/admin/setup).
- **Límites conocidos:** el estado y la referencia viven en memoria (un reinicio del manager los pierde); si el mensaje de entrega se perdiera no se reintenta.

**F0, en juego con 2 clientes:** que los mensajes queden ocultos, que lleguen como del servidor, que gasolina/daño/motor/neumáticos se apliquen, y el candado del espectador.
