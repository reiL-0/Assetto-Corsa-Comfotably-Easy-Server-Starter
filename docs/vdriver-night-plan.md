# Piloto virtual (vdriver) — plan de la noche 2026-12-12 → 10:00 CDMX 2026-12-13

Rama `feat/vdriver` (worktree `wt-mgr-vdriver`, desde `staging`). Nada a producción. Pruebas solo contra el sim local (puerto 19600) y staging (permiso total, ver memoria `staging-full-test-permission`).
Venv de pruebas: `../Assetto Corsa Comfotably Easy Server Starter/.venv/bin/python -m pytest`.

## Método (tokens + calidad)
- **Gemini escribe, Claude verifica.** Gemini no ve el repo: se le pega solo el código/contrato necesario. Su salida llega con entidades HTML (`&gt;`): se desescapa al guardar. Nada se acepta sin leer el diff y correr los checks.
- **QA lo hace Gemini** (Codex cancelado): tras cada fase, `ask_gemini` recibe el diff y busca fallos; Claude verifica CADA hallazgo en el código. Máx. 2 pasadas.
- Un commit por fase en `feat/vdriver`. Este archivo lleva el registro: al final de cada fase se anota el resultado y el siguiente paso, para retomar tras compactar contexto.
- Salidas de comandos siempre recortadas (`| tail`, `| head`). Nada de leer archivos enteros sin necesidad.
- Despertares: ScheduleWakeup cada ~25-30 min mientras corre algo largo; si no, se encadena trabajo.

## Fases (hora CDMX aproximada)
| # | Fase | Criterio de aceptación | Hora |
|---|------|------------------------|------|
| 1 | `ops/kinematics.py` (hecho) + integrarlo en `fake_client.update()` (4 ruedas, steer, rpm, marcha, roll) | tests verdes; paquete de 0x46 sigue de 64 bytes y el servidor lo acepta | 19:00-20:30 |
| 2 | Geometría: curvatura/pendiente de la línea, offset lateral, boxes continuos (sin saltos), altura calibrada | sin saltos > 1,5 m/tick en 10 ciclos entrada-caja-salida | 20:30-23:00 |
| 3 | Decisión: banderas, VSC/FCY, pace car, azul, adelantar con desvío, ceder, pit y relevo | carrera de 8 bots en el sim: ≥5 adelantamientos, 0 contactos, 0 trenes bloqueados | 23:00-02:30 |
| 4 | Banco de carreras reales: sim + manager + web en staging, pilotos falsos con el hub | carrera completa (parrilla, formación tras pace car, amarilla, VSC, pit, bandera) sin que el manager vea anomalías | 02:30-06:00 |
| 5 | Romper cosas: caídas del servidor, reinicios, desconexión, pista sin ai/, 2 bots misma plaza, banderas encadenadas, banners (check_banner_i18n, lane-assign) | lista de fallos con causa raíz y arreglo o nota | 06:00-09:00 |
| 6 | QA final de Gemini sobre todo el diff + informe + memoria + changelog | informe en `docs/vdriver-report.md` | 09:00-10:00 |

## Pistas añadidas por el dueño (2026-12-12 noche)
- **Dirección de producto** (`docs/product-direction.md`): qué quiere lograr, UX de un tercero que quiere resolver penalizaciones y órdenes de carrera; preguntas abiertas para la mañana (NO bloquean: se avanza con la hipótesis escrita).
- **Caza de bugs** en lo que ya hay: banners (pace car, stop and go, carriles), penalizaciones, race control. Fuentes: logs de staging, `check_*`, decompilados (cliente `acs.exe`, `acServer`), CSP local del dueño. Cada bug: causa raíz + arreglo en rama o nota.
- Permiso: el dueño autoriza todo salvo producción; todo en staging o local; verificación final juntos al terminar.

## Registro
(se añade debajo, una línea por hito)
- 18:50 Rama creada; `kinematics.py` de Gemini revisado y con 4 tests verdes.
- 19:20 Fase 1 hecha: Frame integrado en fake_client.update(), Spline.curvature, PaceBot.frame; bots (pace y race) lo usan; tests pace_bot/race_bot/kinematics/fake_client verdes.
- 19:50 Fase 3a: RaceBot adelanta (desvío lateral 2,6 m), obedece amarilla/VSC/FCY (RaceState); QA de Gemini pedido (task kbf6v4oij).
- 20:10 Caza de bugs (logs solo lectura): OPR producción 36 tracebacks en 48 h = `anticheat_warn/kick` guardaban `value='ai'` en columna float (se perdían los avisos y expulsiones en métricas). Arreglo + test en rama `fix/anticheat-metrics-value` (worktree wt-mgr-acmetrics, desde staging), SIN desplegar. Grid y oprweb: sin errores en 48 h.
- 20:40 QA Gemini pasada 1 (12 hallazgos): 9 reales corregidos con tests (carril ocupado, `_passing` atascado, salto al entrar a boxes, VSC sin pace, checkered); falsos: signo lateral (medido con cliente real), `return` mal puesto, bandera roja (no existe en `flag`); aplazados: lectura atómica de RaceState, gap==0. Commit hecho.
- 21:35 `ops/race_sim.py` (carrera en tiempo simulado sobre líneas reales; Imola de staging copiada a scratchpad): 8/12/20 coches 3-4 vueltas, sin saltos (>0,15 m), mín. 2,07 m entre centros, adelantamientos solo en rectas y abortados antes de una curva. Test `HLH_REAL_LINES=<carpeta ai>`. Siguiente: Fase 2 (boxes continuos / pit stop con límite) y carrera contra el servidor real (Fase 4).
- 22:20 Idea del dueño: reasignar los cajones de cada piloto. Hecho de base: el cajón = `AC_PIT_<slot>` (índice del coche en la entry list; `kn5map`/`pitentry` ya extraen las posiciones a `pace_pits/<pista>/<layout>.json`). Reasignar = cambiar qué GUID ocupa cada slot (aplica al reiniciar el servidor; pickup no conserva slot; coche compartido `a;b` = un cajón). Propuesta: vista «Cajones» en el panel (slots con su posición y vecinos, arrastrar para reordenar GUIDs, equipos juntos) + comprobación en el manager. Por decidir con el dueño (ver preguntas de la mañana). Mientras: bots de la carrera simulada ya usan su caja real por slot.
- 23:10 **Salida en falso (dueño: «es en el servidor, que se pueda configurar»; con las luces puestas no se puede meter marcha).** Hallazgo: `OptionsIn.start_rule` (0 bloqueado, 1 a boxes, 2 drive-through) YA existe y llega a `START_RULE` del cfg, pero con el hub activo `ini_generator.GAME_PENALTIES_OFF` lo FUERZA a 0 (test `test_the_games_own_penalties_are_off_whenever_the_hub_is_on`), así que hoy no se puede configurar. Con 0 el cliente bloquea la caja hasta el verde: salida en falso física imposible. Diseño de Gemini (juez del manager: ventana 12 s, umbral 0,35 m, 2 ticks, sanción aviso/+N s/stop&go/drive-through/boxes, herencia liga→sesión) guardado abajo. Riesgos: el default de AC en cfg importados puede ser START_RULE=1 (no reactivarlo en servidores existentes: necesita una marca explícita aparte, p. ej. en `Server.session`), doble sanción (juego + manager), `Car::stepJumpStart` y los «envíos a boxes sin explicar» de 2026-11-18. PENDIENTE de decisión del dueño: ¿regla nativa del juego (1/2) o juez del manager? No construido; los bots de carrera ya esperan las luces (`start_race`) y pueden «arrancar antes» (`jump_s`) para probar cualquiera de las dos.
- 2026-12-13 ~20:40 CST: banco 61/64; QA Gemini pasada 2; informe en docs/vdriver-report.md
- 2026-12-13 ~22:00 CST: START_RULE por servidor (token startlock en csp_off, campo start_lock; test), app/pitboxes.py (cajas por cercanía a la salida, Imola: caja 0 la más cercana), script Ghidra ExportPitOffsets.java compilado (en acclient-decomp/scripts)
- 2026-12-13 ~22:45 CST: docs/product-direction.md escrito (preguntas para la mañana); bug hunt del pace car lanzado a Gemini
- 2026-12-13 ~23:10 CST: QA Gemini del pace car (Lua): 6 hallazgos, 1 real confirmado con datos (PARK_AFTER 30 s aparca en pit roads largos: 21/42 layouts, Talladega 93 s); arreglado en rama web feat/pacepark (wt-web-pacepark, 1437546, desde staging, check_hub falla con lo viejo y pasa con lo nuevo; sin desplegar, el deploy web sigue bloqueado por check_i18n). Descartados: 6 (diseño: enlace perdido = entra a boxes), 5 (rampa lenta a propósito). Pendientes de decisión: 1 (wait tras aparcado suelta el freno), 3 y 4 (parada por tráfico y tirón de FPS: raros, sin prueba).
- 2026-12-13 ~23:35 CST: PDB recibido: offsets/vtables de acs.exe sacados (docs/ghidra); clients/hlh_pitbox/pitbox.lua + test LuaJIT (7 mutaciones detectadas); docs/pit-box-patch.md. Carrera e2e con 3 bots en acServer local relanzada.
- 2026-12-13 ~23:50 CST: docs/patch-roadmap.md (apaños → parche: NextGrid directo, tipo de sesión, caja, anti-cheat por ffi, reglas para no chocar con CSP 0.3.1)
- 2026-12-13 ~00:05 CST: debate Gemini (arquitecto) sobre el roadmap: punto de inyección de NextGrid corregido (dentro de broadcastSession antes de sendSessionToClient, verificado en main.c 2614-3066), anti-cheat por ffi y espectadores fuera de esta fase, pitbox.verify (circuit breaker) hecho
- 2026-12-13 ~23:55 CST: carrera e2e en acServer real local (3 bots, 2 vueltas, líneas de Imola sobre sim magione, 6,5 min): 0 vueltas descartadas, 0 expulsiones, los 3 terminan 2 vueltas (1:47 / 1:55 / 2:05 según ritmo), orden de llegada = orden de ritmo. La salida en falso no se observa en el servidor con START_RULE=0 (la juzga el cliente).
- 2026-12-13 ~00:20 CST: pitbox.lua pasa a ReadProcessMemory/WriteProcessMemory (una página liberada = fallo, no cierre del juego), búfer del escaneo anclado contra el GC, test con puntero basura; 7/7 mutaciones
- 2026-12-13 ~00:35 CST: pitbox: Sim cacheado (un solo escaneo), escritura a medias deshecha; tests y mutaciones
- 2026-12-13 ~00:50 CST: penalizaciones: DT sin cumplir (verificado en cliente: el nativo escala a negra; el MandatoryPits del hub nunca se midió) documentado en docs/patch-roadmap.md, con sonda y opciones
- 2026-12-13 ~01:10 CST: pitbox: hallazgos de Gemini aplicados (matriz válida, clave de sesión, verify en los 3 sitios, caché del Sim se olvida); decisión: sin penalizaciones nativas, DT no cumplido = tiempo al final (docs/patch-roadmap.md)
- 2026-12-13 ~01:30 CST: plan de cierre 1.0 / Banners 2.0 en docs/v1-closure-plan.md (velocidad de contacto falsa localizada en detectors.py)
- 2026-12-13 ~01:50 CST: hub (feat/pacepark) sin penalización nativa de drive-through; check_hub verde; pendiente: DT no cumplido = tiempo en sesión manual, startlock fuera del panel
- 2026-12-13 ~02:10 CST: velocidad de contacto = cierre relativo desde las trayectorias (sin trayectoria, sin número); tests verdes
- 2026-12-13 ~02:40 CST: hub sin enlace: bandera en memoria con marca, reportes retenidos, pace car a 45 s (feat/pacepark, check_hub verde); falta manager: no sancionar neutralización a hub sin informar
- 2026-12-13 ~03:20 CST: manager: el juez de VSC/FCY no castiga a un coche cuyo hub se calló antes del despliegue (hub_blind, audit pace_hub_blind); tests verdes incl. mutación
