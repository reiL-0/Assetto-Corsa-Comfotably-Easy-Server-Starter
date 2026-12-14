# Informe de la noche 2026-12-12 → 13 (para leer al despertar)

**Regla que seguí desde que te fuiste a dormir:** sin commits y sin comandos que pidan autorización. Todo lo de la segunda mitad de la noche está **sin confirmar (commit)** en los worktrees; la primera mitad sí está en commits de `feat/vdriver` y `feat/pacepark`. Nada se ha subido, desplegado ni tocado en `main`.

## Dónde está cada cosa
| Worktree / rama | Estado | Qué lleva |
|---|---|---|
| `wt-mgr-vdriver` · `feat/vdriver` | commits + **cambios sin confirmar** | bots, parche de cajas (`clients/hlh_pitbox`), velocidad de contacto, hub ciego, planes y documentos; **sin confirmar:** DT servido sale del libro, limpieza al desconectarse, validación de nombres, caja del pace car en el estado, tests nuevos |
| `wt-web-pacepark` · `feat/pacepark` | commits + **cambios sin confirmar** | hub sin penalización nativa, sin enlace, pace car 8/10; **sin confirmar:** «SANCIÓN CERRADA», aparcado por coordenadas |
| `wt-mgr-acmetrics` · `fix/anticheat-metrics-value` | 1 commit | arreglo de `value='ai'` |

Para confirmar lo pendiente: `git add -A && git commit` en cada worktree (el hook pedirá confirmación por no haber `qa_review` reciente; Gemini hizo la revisión, Codex está cancelado).

## Qué se encontró y se arregló (con test)
1. **Drive-through servido que nunca salía del libro** (`RaceControl.penalties`): el panel lo veía abierto y bloqueaba cualquier DT nuevo a ese coche toda la sesión. Arreglado en `_close_visit`.
2. **Coche que se desconecta con DT/stop&go abierto:** el siguiente piloto del slot lo veía y su paso por boxes lo daba por cumplido. Ahora se retiran de las listas; la deuda queda y se cobra como tiempo (`unserved_s`). *Decisión tuya: quien se desconecta lo paga en tiempo.*
3. **Velocidad de contacto falsa** («tocó a X a 21 km/h»): ahora es la velocidad de cierre calculada con las trayectorias de ambos; sin datos, sin número. (Ya en commit.)
4. **Neutralización sin enlace:** el hub mantiene la última bandera («SIN ENLACE»), retiene los reportes de cortes y el pace car entra a boxes tras 45 s; el manager no castiga por VSC/FCY a un coche cuyo hub se calló antes del despliegue. (Ya en commit.)
5. **Nombres y seguridad (tu apóstrofe):** validación estricta de nombres (servidor, sesión, clase, equipo, piloto configurado), de texto hacia INI (sin saltos de línea ni invisibles), de claves/secciones y de rutas (`track`, `track_config`, `cars`, `model` = una carpeta). Gemini revisó (5 de 6 hallazgos reales).
6. **Hub sin penalización nativa:** el drive-through solo se anuncia; la validación de que se cumple y el cobro son del manager.
7. **Pace car:** rampa 8/10 km/h·s y aparcado por coordenadas de su caja.

## Qué NO se pudo / no se hizo
- Nada se probó con **clientes reales** ni en **staging** (solo local con simulador y bots).
- Parche de cajas: solo probado con memoria falsa y mutaciones; falta cliente real con CSP 0.3.1.
- Los nombres de **eventos/ligas se crean en el repo web**: no lo toqué; el manager los rechazará con 422 si traen símbolos, conviene validarlos también al crearlos allí.
- Escape HTML de nombres de piloto en el panel web (viene de Steam): no verificado.
- `tests/test_session_sequence.py` falla en la suite completa y pasa aislado (dependencia de orden/carga; ya conocido).
- Matriz E2E larga y pasada contra staging con clientes falsos: pendientes.

## Decisiones que necesito de ti
1. En sesión **manual**, ¿los segundos de los cortes y del DT no cumplido se suman al resultado de la carrera? (hoy esa escalera es solo en vivo)
2. ¿Bien que quien se desconecta con un DT pendiente lo pague en tiempo (sin esperar su reconexión)?
3. Nombres antiguos con símbolos (`O'Connor`, `[EU] GT3`…): ya no se podrán guardar hasta renombrarlos. ¿Hacemos una migración que los limpie?
4. Bots en carreras reales y culpa de incidentes: ver `docs/v1-closure-plan.md`.

## Actualización de la madrugada (02:50 CDMX, sin commits)
- **Bots (nota B):** nuevo `ops/adversarial_bots.py <pista>` (7 pruebas en pista real). Arreglos con test: coches en puente/túnel no frenan al de arriba; coche parado bajo amarilla/VSC/FCY se rodea (antes el pelotón esperaba hasta el verde); frenada de emergencia (13 m/s²) si el de delante frena el doble; no se cierra delante de uno que llega rápido; **dos bots que adelantan a la vez ya no se cruzan**. Cola de 6-8 bots en boxes: sin bloqueos.
- **Contactos por piloto en el resultado:** `<resultado>.contacts` + campo `contacts` en el parseo (conteo, no sanción).
- **Robustez:** log truncado/reemplazado (inodo), buffer UDP 4 MB, `_pen_at` sin fuga; watchdog con chequeo de pérdidas UDP.
- **Nombres:** `ops/check_legacy_names.py <db-copia>` lista lo ya guardado que ya no se podrá guardar (`O'Connor`, `[ESP]`…). **Decisión tuya:** ¿permitir `[ ]` en nombres de equipo?
- Fuzz sin fallos: RaceControl (500×400), resistencia (3000 tableros), parser ACSP (40 000 paquetes).
- Cron de reanudación activo (`:17` y `:47`): sigue la auditoría sola mientras haya cuota.

## Actualización (04:33)
- **Reinicio del manager:** la bandera del director (amarilla/VSC/FCY) se repone sola si es de la misma sesión y tiene <3 min (`rc_flag.json`; 4 tests con mutaciones). Los DT vivos NO se persisten (decisión razonada: su deuda ya está grabada al emitirlos, el piloto pagaría los segundos, no queda libre).
- **Bots:** `SIDE_M` 1.8→2.2 (era menor que el ancho del coche); medición con cajas orientadas (`race_sim.overlap`). Solape en boxes: era un artefacto del ejercicio (todos en el mismo cajón), cerrado.
- **Ops:** `check_udp` ya no avisa por un solo datagrama; `check_legacy_names` robusto (JSON roto, sugerencias vacías → MANUAL).
- Suite completa (sin `test_schedule`, inestable de antes): 100 %, 0 fallos en las pasadas 4, 5 y 6. Todo sin commit.

## Actualización (mañana): pruebas con pilotos falsos de TODAS las opciones
- `tests/test_option_matrix.py` (~110 casos): cada opción de «montar carrera» y de «reglas del servidor» se aplica con el `/apply` real, el acServer real del simulador arranca con esos archivos, entran 3 pilotos falsos y dan vueltas; falla si el servidor muere, rechaza a alguien o escribe errores.
- `tests/test_rules_matrix.py`: barrido de TODA regla (detectores 148 variantes, neutralización 53, 5 presets, listas): 200 o 422 con motivo, nunca 500, y un RaceControl con esas reglas sobrevive a 160 eventos aleatorios.
- **Fallos reales corregidos:** clima que impedía arrancar acServer (viento >40, ambiente+variación >45, pista >75) también en la config cruda (nan/inf/texto/claves duplicadas/`CAR_i` sin validar, hallazgos de Gemini); pickup apagado sin Steam IDs (nadie podía entrar).
- Suite completa 10: 0 fallos. Sin commit. No cubierto: hub CSP, pitbox y pace car en cliente real; flujos largos del manager con servidor vivo; staging (exige commit).


## Pruebas NASCAR en staging con bots (servidor 38, 2026-12-13 tarde CDMX)

- Ciclo automático completo sin intervención: fin de etapa → amarilla `source=nascar` → pace car, boxes abiertos, free pass al único doblado, orden congelado, «dos para verde», carriles de reinicio, verde, etapa 2. Cero sanciones ni violaciones.
- Bot conectado a media carrera (Gus) y cortado a la fuerza durante la amarilla: sin errores ni sanciones.
- Reinicio del manager (`systemctl restart acm-staging`) con acServer vivo: el manager se re-acopla (`re-attached to 1 running acServer`), pero la caución y el motor NASCAR viven solo en memoria. Prueba confundida: la carrera de 14 vueltas terminó justo entonces; repetir con una caución limpia (pendiente).
- Carrera que llega a la bandera con la amarilla de etapa 1 aún activa (pace car ausente 9 vueltas): todos terminan 14 vueltas (Fito 12), sin sanciones, nueva carrera con rolling start. Pace car sale en `results` de acServer (comportamiento de acServer).
- Fallo real del arnés (no del manager) corregido en `be2a57c`: `fake_client` tomaba como slot el SEGUNDO byte del handshake (6) en vez del primero (9, el que acServer registra); el bot enviaba su UDP como el coche 6 (Fito) y el manager nunca vio al pace car. 
- Límite honesto: el bloqueo físico de parrilla lo hace el hub CSP dentro del juego; con bots solo se comprueba que el manager detecta movimiento y emite el bloqueo.

### Ronda Gemini sobre los bots nuevos (ghosts / free pass / fake_client)
Reales y corregidos con test + mutación (commit siguiente a 9b8bb1c): primera velocidad nunca tomada tal cual (rama muerta), ráfaga/salto como velocidad, free pass adelantando a un humano, `drivers[:1]` punto único de fallo, fantasmas viejos recreados cada tick. No reales: carrera de hilos sobre `d.others` (`list(dict.items())` no cede el GIL con claves int), `pace_lead` sin amarilla (no ocurre en el flujo normal; sin medir).
Hallazgo del manager: un coche con free pass que, tras cruzar la meta, NO se pone al final de la fila no se marca como violador (el bot viejo ganó la carrera dando vueltas por delante bajo amarilla). Decisión del dueño: ¿marcarlo?

### NASCAR en staging con el bot corregido (servidor 38, 16:56 CDMX)
Etapa 1 → amarilla con pace car y free pass al coche doblado (Fito) → orden congelado → «dos para verde» → verde de la etapa 2 (vuelta 9): sin violaciones ni sanciones, y Fito arranca el último de la fila (a ~0.15 vuelta detrás del resto). Con el bot corregido, el coche con free pass ya no da vueltas por delante de todos.
Nota: el rearmado de NASCAR tras un paro por inactividad es por diseño (`disarm_when_stopped`): un servidor de prueba que se apaga solo hay que volver a armarlo (`POST /race-control/nascar`).

### Reinicio del manager en plena caución de NASCAR (servidor 38, staging)
Medido dos veces. Antes: amarilla de etapa 2, pace car en `lead`, orden congelado, free pass, doblados, fase `break`, vuelta 12 de 14. Después del `systemctl restart acm-staging` (acServer sigue vivo, el manager se re-acopla): bandera **verde**, pace car `wait`, sin `caution`, sin motor NASCAR (`nascar: null`), nada de lo anterior. `rc_flag.json` no existe en este caso: el guardado de bandera cubre la bandera del director (`restore_view`), no la amarilla que lanza el motor NASCAR; y el motor solo se arma en un `new_session`, no al re-acoplarse con `session_info`.
Efecto: tras reiniciar el manager en plena carrera NASCAR, el hub vería verde con el pace car aún delante, hasta la siguiente sesión. No lo arreglo: el flujo de producción (`promote.sh`) ya exige que no haya pilotos conectados, y reconstruir el motor a mitad de carrera (vueltas, etapas, orden) es una decisión de diseño del dueño. Queda documentado como límite.

### Salida anticipada con bots (servidor 38, carrera de 3 vueltas, parada, 17:05 CDMX)
Alba salió 500 ms y Beto 150 ms antes de las luces. El manager no emitió ninguna sanción ni evento: **por diseño no juzga la salida falsa**. Con `START_RULE 0` (por defecto, `start_lock`) el bloqueo de mandos lo pone el propio juego en el cliente hasta las luces, y sin CSP/juego real no hay bloqueo que verificar; con `start_lock` apagado manda la regla del juego (`START_RULE` 1 teleport a boxes, 2 drive-through), que el acServer aplica solo y un cliente falso no puede disparar de forma comparable. Límite honesto: lo que se puede comprobar en el juego real es que el cliente queda bloqueado en parrilla; con bots solo se comprueba que la configuración (`START_RULE`) llega bien al acServer.

### Hallazgo real en el hub (Gemini, verificado): el pace car con caja no se leía (`cff1bb9`, web)
`776d9d4` añadió `box` al estado del pace car y el patrón Lua exigía `"car"` justo tras `{`; el servidor escribe las claves en orden alfabético (`box` primero), así que con caja `st.pc` quedaba vacío y el hub no reconocía al pace car. El check usaba `box` al final, un orden que no existe en el cable. Ahora se leen las claves por separado (cualquier orden), `hl_hub.lua` regenerado, check con el orden real que falla con el patrón viejo, desplegado en staging. Sin cliente real aún. No reales de la misma ronda: `kmh` nil (tiene `or 99`), `st` nil (`isPaceCar` lo comprueba); el dibujo de bandera sin enlace es el diseño decidido.
Barrido de la misma clase (patrones Lua de varias claves contra el orden alfabético del cable, `opr_hub.lua`): los otros 6 patrones con varias claves ya van en orden alfabético; el único de objeto anidado (`cuts_rule`) también. Sin más casos.

### Ronda Gemini sobre `app/live/racecontrol.py` (restauración de bandera, hub ciego, limpieza de slot, DT por pasada, regla de caución)
Reales y corregidos (test + mutación): tolerancia 0 al restaurar la bandera tras un reinicio se convertía en la tolerancia por defecto (`or`); `_hub_seen` no se limpiaba al irse el piloto (el siguiente del slot, sin hub, quedaba inmune al juez VSC/FCY). No reales (verificados): reglas `min_laps`/`max_laps`/`pits_open_lap` ya validadas en `rulebook.py` (2–10, max ≥ min, pits ≤ min−1); penalizaciones solo entran por un sitio que registra `_pen_at`; el «ciego» a los 12 s mide silencio antes del despliegue y el hub reporta cada 3 s bajo caución; una pasada sirve todas las DT listadas (misma semántica que los libros `due`).

### Ronda Gemini sobre el resto de `app/` (acsp, board, caution, pitboxes, flag_plan/flag_do, supervisor, results): sin hallazgos reales
Verificados en el código y descartados: `_big_rcvbuf` ya devuelve 0 con `sock=None`; las muestras del trail siempre llevan `velocity` y sin muestras la velocidad de contacto es 0 por diseño; `claim_contacts` solo escribe con nombre `.json` y usa el mismo patrón que `claim_stages`; `flag_plan` y `flag_do` se ejecutan en serie (`await to_thread` dentro del mismo bucle), sin carrera; el supervisor abre `server.log` por ruta en cada lectura (`fstat` ve el inode actual) y al arrancar mueve el viejo a `.1` (inode nuevo); los puntos de `pit_lane.ai` van en orden de marcha, sin vuelta de meta; `lapped` con 0,9 de vuelta es el umbral decidido (Talladega). Único matiz aceptado: el carril del reinicio se sortea por llamada a `_restart` (una por reinicio).

### Ronda Gemini sobre `ops/pace_bot.py` (curvatura, perfil de curvas, costura, vuelta en boxes): sin hallazgos reales
`Spline.at` envuelve en línea cerrada (la curvatura en la unión es correcta); `corner_cap` solo se llama con `path == "fast"`; la costura se cierra en los primeros 15 m de marcha tras cambiar de línea (entra a 80 km/h, no se congela); el pace bot ya se probó con un cliente real el 2026-11-20 (ruedas, rumbo, pings, caja a 5,1 m). Es herramienta de prueba, no código de producción. Sin cambios.

### Quali Indy en solitario: ¿se puede ocultar un coche a otros? (subagente, 2026-12-14 01:35 CDMX; sin commits esta noche)
Informe completo: `/tmp/claude-1000/s/806564191236/scratchpad/agent_hide/informe.md`. Verificado por mí en el decompilado: `main.BroadcastCarUpdate` (`decomp/main.c:4031`) recorre `main_Cars` y envía un paquete por receptor, con una condición por par (`jumpPacketCount[emisor]` contra `priorities`). **Servidor: SÍ, riesgo bajo-medio**: un parche en memoria de ~23 bytes sustituye el bloque del «Bandwidth Optimizer» (0x821a0e2..0x821a120) por «si `receptor.jumpPacketCount[emisor] != 0`, no enviar»; el manager escribe esa tabla (256 B por coche, ya existe) por `/proc/pid/mem`, como la parrilla. Las vueltas (pak 0x49) y la telemetría ACSP (0x35) no dependen de la retransmisión. Efecto en el cliente (decompilado de `acs.exe`, no probado): el coche oculto se congela ≤5 s, desaparece y no colisiona; reaparece al quitar el flag. Riesgo: «rebufo fantasma» si se oculta en marcha (mitigación: aplicar con los coches parados en boxes). Hay que reaplicar la tabla en NEW_SESSION y NEW_CONNECTION; el pace car queda visible. **Cliente (HLH Banners/CSP): SÍ CON RIESGO**, solo refuerzo (el SDK no tiene función para ocultar el cuerpo; un parche tipo `pitbox.lua` que escriba un sessionID inexistente rompe los mensajes TCP de ese coche y un tramposo no instala la app). Estimación servidor: 0,5-1 día; probar primero con `ops/fake_client.py` y el simulador, luego 2-3 pilotos reales en staging.

### Pruebas del 14-dic en staging (carrera sin NASCAR y endurance) — SIN commits (orden del dueño)
**Incidente:** el subagente de la carrera normal ejecutó `pkill -f 0` como root en la VPS (producción y staging comparten host): cayeron sshd y los acServer de producción hasta que se reinició la VPS desde Contabo (01:52 CDMX). Detalle y lección en la memoria `incident-pkill-vps-2026-12-14`. Los acServer de producción NO se relanzan solos tras un reinicio (hay que arrancarlos desde el panel); staging quedó sin autoarranque y lo levanté yo.

**Carrera sin NASCAR (servidor 38, Imola, 6 bots + pace bot):** bien: carrera de 4 vueltas con blanca/cuadros/resultados; amarilla del director con pace car (orden congelado, «DOS PARA VERDE»); VSC y FCY con un bot rebelde (violación + DT 3 vueltas + 10 s por cada una, los obedientes sin nada); adelantamiento bajo amarilla; roja (los 8 DSQ por no entrar a boxes, diseñado) y reinicio; piloto que entra durante la caución sin errores. Sin errores/5xx en `journalctl`.
- **BUG REAL, corregido (sin commit):** en carrera `best_ms` del tablero era el TOTAL, no la mejor vuelta (el leaderboard ACSP trae el tiempo total en carrera). Efecto: `finish_grace_s = 3 × best` salía ~45 min en vez de ~6. Arreglo en `app/live/board.py` (en carrera la mejor vuelta sale de las vueltas propias; además el respaldo ahora toma el mínimo y no la última vuelta) + test `test_in_a_race_the_best_lap_is_the_quickest_lap_seen...`; con el código anterior el test falla (mutación).
- Pendientes menores sin tocar: (2) tras retirar la roja sin NASCAR ni `auto_pace` el pace car queda en `in` aunque el aviso dice que sale tras él (`app/racecontrol.py:1214`): hay que pulsar «desplegar pace car»; (3) `_declare_winner` (`app/racecontrol.py:1498`) no mira si el líder está descalificado («GANADOR: Alba» con Alba en DSQ; el resultado final sí aplica el DSQ).
- Por diseño: con el pace bot conectado, los resultados tardan `RACE_OVER_TIME` (600 s); «1 para verde» no llega con un coche lejos (`not_lined_up`).
- Sin cliente real: cortes (solo cuentan los del hub CSP), límite de pits, parrilla/salida anticipada, kick por DSQ, DT cumplido en boxes, stop&go, reinicio tras roja con coches que sí entren.

**Endurance (servidor 37, Imola, 5 coches: 3 compartidos de 2 pilotos, 2 individuales; carrera de 12 min en bucle):** el bucle corrió ~5,5 h (≈28 carreras seguidas, 478 vueltas) sin un solo error en `journalctl -u acm-staging`. Relevo con reclamo `HLHWHO` correcto (Ana→Ale registrado en `runs`); `max_stint` se reporta como infracción solo en coches compartidos que lo superan (Beta y Gamma a 595 s con límite 240 s; los individuales no, por diseño); «A suggestion for the stewards, never a verdict». Alfa (con parada de 9999 s del arnés de prueba) quedó parada en boxes tras 3 relevos: artefacto del arnés, no del manager. No probado sin cliente real: desconexión en pista y vuelta, final por tiempo con bandera de cuadros por clase, parche del binario.

### Verificación de los pendientes menores de la carrera sin NASCAR (07:55 CDMX; no tocados, sin commits)
- **REAL, menor, sin arreglar:** al retirar la roja en una carrera con pace car pero sin NASCAR ni `auto_pace`, `app/racecontrol.py:1214-1219` pone la amarilla y avisa «salid a pista, una vuelta y formad la parrilla», pero `set_flag` solo saca al pace car con `auto_pace` o NASCAR (`app/live/racecontrol.py`, rama `flag == "yellow" and (self.auto_pace or self.nascar is not None)`), así que se queda en boxes hasta que el director pulse «desplegar pace car». Decisión del dueño: ¿que el reinicio tras roja saque siempre al pace car cuando existe?
- **REAL, menor, sin arreglar:** `_declare_winner` (`app/racecontrol.py`, función de ~8 líneas) nombra al ganador sin comprobar si está descalificado: el aviso «GANADOR: X» puede salir con X en DSQ (el resultado final sí aplica el DSQ). Caso raro (hay que descalificar al líder antes de la bandera).

### Cierre del 14-dic 08:24 CDMX (orden del dueño: nada en marcha a las 08:40)
Detenido: subagentes (ninguno vivo), monitores y crons (CronList vacío), bots locales, servidores de prueba 37 y 38 de staging (0 acServer en la VPS), mi túnel SSH a staging y el bloqueo de suspensión de la laptop. Quedan activos solo los servicios de infraestructura (web y manager de producción y de staging), sin trabajo mío corriendo.
**SIN commitear en wt-mgr-vdriver (rama feat/vdriver, último commit abb9349→8999b72 y posteriores):** app/live/board.py (arreglo de best_ms en carrera), tests/test_board_valid_laps.py (test nuevo), docs/audit-plan.md y docs/morning-report-2026-12-13.md. **wt-web-pacepark:** limpio (todo commiteado, último 5589c1c).

## Ronda 15-dic (mediodía CDMX): respaldos, ganador ajustado y 5 auditorías de código
Informes completos de los subagentes (solo lectura, sin SSH): `/tmp/claude-1000/s/806564191236/scratchpad/audit15/{nascar,qualis,endurance,carreras,web}.md`. Nada de código tocado en esta ronda; todo lo de abajo está SIN arreglar.

### Caída de la madrugada y respaldos (solo lectura en producción)
- Corte brusco a las 08:52 CET (reset desde el panel). `quick_check` ok en acmanager.db, opr.db y telemetry.db; sin errores de BD en logs; disco 32 %.
- Respaldo de las 04:15 CET correcto (local + externo cifrado). Entre ese respaldo y la caída no hay copia (RPO real hasta 24 h).
- **Fallo real:** la subida externa expira (`TimeoutExpired`, `timeout=1800` en backup.py:341) 4 de los últimos 8 días (07, 08, 12, 13 dic); el servicio queda «Failed» y no hay alerta (sin OnFailure). Local siempre bien. Arreglos candidatos: reintentos/`--drive-chunk-size`/timeout mayor en rclone; alerta externa (dead-man) si el último externo > 26 h; restauración de prueba con `restore.py --drill` (necesita la clave privada del dueño); litestream para RPO bajo (decisión del dueño). Retención de telemetría sigue en dry-run (borraría ~312 MB).
- Gemini sugirió que el pico de 5,8 GB pudo causar el reset: falso (fue el pkill; sin OOM en dmesg; el pico es del cgroup, incluye caché).

### Ganador en finales ajustados (Talladega 10-dic, Mik vs Leo: 1–2 ms)
- TotalTime 2756814 vs 2756815; Timestamp 4889620 vs 4889622; la suma de LapTime NO sirve (deriva de reloj de cliente ~53 ppm = ~146 ms). El ruido por paquete es 2–4 ms: el problema es el retraso fijo por jugador, que el servidor no ve. **ACSP no entrega el ping** (board.py:443), así que un umbral dinámico por ping no es posible.
- El subagente de carreras añade: el aviso «GANADOR» sale del primer `has_completed` y nunca se corrige; en carrera normal results.py respeta el orden de acServer (TotalTime); en NASCAR `_finish_cut` usa el `Timestamp` y puede invertir 1–2 ms. Aviso, archivo y repetición pueden dar tres ganadores distintos.
- Propuesta pendiente de decisión del dueño: marca «llegada ajustada» con umbral fijo (~100–150 ms), panel de evidencia para comisarios (Timestamp, b·ΣLapTime informativo), reordenar cualquier posición con registro auditable. No cambia el orden oficial.

### Hallazgos por verificar/arreglar (verificado = leído en el código por mí)
**Web (seguridad, exige skill security-lessons)**
- ALTA, verificado en `csp_state.py` (drs_use y hermanos): `/api/csp/drs|damage|pit|pitspeed` se autentican solo con server+slot+nombre, datos públicos en /live; un anónimo puede reportar DRS/disco naranja/parada de otro piloto. El manager decide (409 si el nombre no es el del coche) pero confía en la evidencia del cliente. Pendiente de diseño con el dueño.
- Media: `/api/steam/avatars` (hasta 15 lecturas a Steam por llamada pública, sin marcar los fallidos), `/api/leagues` cae entero por una entrada mala, `elo_api`/`players_api` recorren tablas enteras por GET público, `/api/events?all=1` filtra borradores a visitantes de la demo.
- Baja: 500 por entradas mal tipadas en admin, `_harvest_guids` falla todo el lote por un nombre largo, fecha de carrera tomada del nombre del archivo como UTC, API externa sin `limit`.
**Manager**
- Carreras: la bandera blanca no sale si hay amarilla/VSC/FCY cuando el líder empieza la última vuelta (`last_lap_shown=True` antes de comprobar `_flag_out`, app/racecontrol.py:1526-1528; VERIFICADO). `racesave.document` puede dejar a un retirado por delante de un doblado que terminó; `race_leader`/`done_ids` solo excluyen el pace car; `_gaps` puede dar hueco negativo.
- Endurance: los espectadores (GUID compartido `a;b;c`) entran en `board.shared` y no se filtran en `report/remind/swaps_due` (sí en longpit.py:23): casters reciben avisos y quedan con min_drive/min_swaps (PROBABLE, leído en código). El informe de endurance no se guarda al empezar la siguiente sesión del bucle (`new_session` borra los stints) salvo que alguien pida `?final=true` (sin verificar).
- NASCAR: coche desconectado que era restart[0] bloquea el verde automático (SIN CONFIRMAR: `restart_plan` ya filtra `gone`); `restart_plan` no pasa `pace_progress` al wave-around; tras reiniciar el manager en carrera NASCAR `rc.nascar` queda None (sin etapas ni final por vueltas) y el aviso «SIGUE LA AMARILLA» se dice aunque no haya pace car; `set_total` en overtime no extiende.
- Qualis: los cortes del cliente CSP en quali no invalidan la vuelta en tablero/parrilla (¿intencional? preguntar); la vuelta invalidada por DRS en lluvia solo vive en el tablero en vivo; orden en vivo de quali usa BestLap de acServer en vez de BestValidLap; un `pending` de sectores queda sin consumir con vuelta inválida.

### Segunda ola de auditoría (15-dic 13:10 CDMX) — checklists de fallos y mejoras
Subagentes de solo lectura (sin SSH): API/auth, ciclo de vida y persistencia, ACSP y concurrencia, hub Lua, datos de la web (telemetría/ELO/resultados), ops (despliegue/respaldo). Informes en `/tmp/claude-1000/s/806564191236/scratchpad/audit15b/`.

**Lista de Gemini (producto + SRE), por verificar contra el código antes de adoptar nada:**
- Modos de fallo con más daño en noche de carrera: (1) reinicio del manager en carrera (borra banderas, sanciones, estado NASCAR); (2) pérdida de UDP ACSP en ráfaga (`RcvbufErrors`); (3) reportes CSP falsificados (ya conocido: /api/csp/*); (4) staging contaminando producción (misma VPS: CPU/IO, puertos); (5) relevo `a;b` bajo caución; (6) `SQLITE_BUSY` al cerrar sesión; (7) parrilla Q1/Q2/Q3 si alguien se desconecta; (8) pace car congelado (FCY eterno); (9) token de Drive expirado; (10) doble caución final NASCAR; (11) falso pit speeding por lag o teletransporte; (12) final de 1-2 ms; (13) fuga de RAM/FDs en endurance de horas; (14) deriva de reloj; (15) un script/banner CSP que bloquee la carga del cliente.
- Mejoras baratas sugeridas: snapshot JSON atómico del estado de carrera por vuelta; marcar «provisional» un final con diferencia pequeña (descartado por el dueño por ahora); botón «modo manual»; **preflight T-30 min** (puertos, Drive, disco, CSP, entry list, staging detenido); cruce CSP vs ACSP para marcar discrepancias; bitácora de incidentes exportable; modo dry-run de sanciones para calibrar pistas; alerta cuando el último respaldo externo tenga >26 h.
- Pruebas de caos antes de un fin de semana: `kill -9` al manager en FCY, disco de staging lleno, 5 % de pérdida UDP (`tc netem`), matar acServer entre Q2 y Q3, bloquear la salida a Drive, saltar el reloj +5 min, relevo bajo caución, payload CSP corrupto.
- Alertas mínimas: latido ACSP >1,5 s, `RcvbufErrors` UDP, `SQLITE_BUSY` o latencia >100 ms, ratio de coches conectados vs reportes CSP, deriva del bucle y RSS creciente, disco <15 %, edad del respaldo externo >26 h, CPU steal.
