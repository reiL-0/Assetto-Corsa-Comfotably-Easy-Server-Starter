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
