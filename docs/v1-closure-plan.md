# Plan de cierre: manager 1.0 y HLH Banners 2.0 (2026-12-13)

Pedido del dueño: cerrar lo ya construido, que funcione al 100 %, pruebas intensivas, sin bugs en penalizaciones, juicios, neutralizaciones (VSC/FCY), incidentes y live timing; analizar el proyecto completo y atar cabos; bots (y quizá bots como relleno de carrera); el parche vive en HLH Banners 2.0 (puede ser público).

Reglas que ya mandan: nada a producción sin promover; **ninguna penalización nativa del juego** (solo cortes que invalidan la vuelta); drive-through no cumplido = tiempo sumado al final.

## 1. Estado honesto de las pruebas (lo que sí y lo que no)
| Qué | Evidencia | Hueco |
|---|---|---|
| Bots (race_bot/pace_bot) | 61/64 layouts limpios en sim; e2e en acServer real local: 3 bots, 2 vueltas, 0 vueltas descartadas, orden = ritmo | 3 layouts sin limpiar; 22 sin cajas en datos; nunca con jugadores humanos reales a la vez |
| Parche de cajas | test con memoria falsa + 7 mutaciones; QA Gemini aplicada | **cero pruebas en cliente real**; offsets solo de Ghidra |
| Tests unitarios manager | 156 ficheros; la batería del vdriver pasa | `test_schedule` inestable; no hay suite de regresión de penalizaciones de extremo a extremo |
| VSC/FCY, jueces, banderas | probados en staging por partes (notas 2026-11/12) | sin carrera larga con 10+ pilotos humanos medida de punta a punta |
| Staging con clientes falsos | solo sim local hecho esta noche | **falta** la pasada contra staging |

## 2. Bugs/cabos sueltos ya conocidos (a cerrar para 1.0)
1. **Velocidad de contacto falsa** («tocó a X a 21 km/h»): sale del evento de colisión del servidor (`app/stewards/detectors.py`); su unidad está marcada «no verificada» y es la velocidad del coche que informa, no la relativa. Arreglo: calcular la velocidad **relativa** con las posiciones/velocidades de ambos coches (`car_update`) en el instante del contacto; mostrar «velocidad relativa» y, si no hay datos, no mostrar número.
2. **Drive-through sin cumplir** desaparece; el hub usa el nativo (`MandatoryPits`). Quitar lo nativo (hub propio) y sumar tiempo; en sesión manual la deuda no llega al resultado.
3. **START_RULE nativo** (interruptor `startlock`): apagado y sin botón; salida en falso propia.
4. Carrera perdida 2026-11-22 (`restart_session` borró resultados), horarios desfasados, `KeyError`: comprobar que están cerrados con test.
5. `fix/anticheat-metrics-value` y `feat/pacepark` (hub, parada de pace car) sin desplegar a staging; bloqueo de despliegue web por traducciones ajenas (`check_i18n`).
6. Pace car: hallazgos #1/#3/#4 de Gemini pendientes de decisión del dueño.
7. Endurance: falta Fase 0 en juego, candado de boxes, panel.
8. 22 layouts sin cajas en datos (resubir pistas).

## 3. Incidentes mejorados (pedido nuevo)
Para que el admin y el piloto vean **quién tuvo la culpa**:
- Registrar por contacto, durante ±2 s alrededor: posición, rumbo, velocidad, **ángulo de volante**, freno/acelerador de ambos (el hub ya ve su coche; el manager ve `car_update` a ~10 Hz).
- Calcular: velocidad relativa, ángulo de aproximación (trasero/lateral/frontal), quién iba delante (offset longitudinal), si uno cambió de línea (derivada lateral) → **sugerencia de culpa** con porcentaje y explicación («B venía por detrás a +18 km/h y no frenó»).
- UI: en Incidentes, mini-mapa con las dos trayectorias 2 s antes y después + datos; sugerencia editable por el comisario. Nunca decide solo (queda como propuesta).
- Límite: 10 Hz del `car_update` es poco para un roce; el hub (cliente) puede enviar una muestra fina por contacto (CSP `ac.onCarCollision` si existe; verificar en SDK 0.3.1 antes de prometerlo).

## 4. Pruebas intensivas (cómo)
1. **Matriz E2E en acServer real local** (bots, sin humanos): práctica→quali→carrera, salida con 0/1/2 reglas, safety car/VSC/FCY, banderas amarilla/roja, DT, stop&go, reinicio tras roja, 8 y 24 coches, 5 pistas distintas, 200 vueltas acumuladas. Criterio: 0 errores del servidor, 0 vueltas descartadas indebidas, orden y tiempos coherentes, penalizaciones del manager = las esperadas por script.
2. **Bots como adversarios (`rompe el juego`)**: bot que ignora la bandera, bot que corta, bot que frena mal, bot que choca; el manager debe juzgarlo igual que a un humano.
3. **Repetibilidad**: 10 repeticiones de cada escenario con semilla; cualquier resultado distinto es un bug de juicio no determinista.
4. **Staging con clientes falsos** (`ops/fake_client.py`) y luego **una sesión con pilotos reales** (acordar fecha con el dueño; sábado nunca para producción, staging sí).
5. **Fin de carrera**: verificar que el resultado final incluye tiempos sumados (DT no cumplido, cortes, stop&go) con un test que falle si no.

## 5. Bots en las carreras (a conversar, no construir aún)
Idea del dueño: bots que rellenan la parrilla de un servidor real. Ya existe la base (los bots son clientes que entran como pilotos). Preguntas: ¿cuentan para el campeonato/ELO (propuesta: no)? ¿ocupan plaza de pago del cliente (sí, MAX_CLIENTS)? ¿nivel de ritmo ajustable y se retiran cuando entra un humano (propuesta: sí, ceden la plaza)? ¿se marcan visiblemente («BOT») en live y resultados (propuesta: sí)? Riesgos: anti-cheat/ELO falsos, confusión de banderas, carga de CPU del servidor.

## 6. HLH Banners 2.0: el parche
- El módulo `clients/hlh_pitbox/pitbox.lua` entra en la app (puede ser público: el código solo escribe memoria de su propio coche tras validar build y punteros). Enmendar `CONTRACT.md` («la app es un renderizador» → «salvo el parche de caja, bajo kill-switch y validación de build»).
- Condiciones: kill-switch del manager (`pitbox: off`), circuito de corte `verify`, no llamar dentro de boxes, comprobación del hash de `dwrite.dll` (CSP 0.3.1), telemetría mínima de fallos, y prueba con 2 clientes reales antes de publicar.
- Resto de parches (orden de la hoja de ruta): inyección de `NextGrid` (quita el «Ajuste»), tipo de sesión editable, anti-cheat solo con invariantes físicas (sin enumerar módulos), espectadores aparte.

## 7. Orden propuesto
1. (hoy) Ajustes de penalizaciones: hub sin nativo, DT = tiempo (también manual), startlock apagado.
2. Velocidad relativa de contacto + test; luego datos de culpa en incidentes.
3. Matriz E2E local + bots adversarios; arreglar lo que salga.
4. Staging: desplegar `feat/vdriver`, `feat/pacepark`, métricas; pasada con clientes falsos.
5. Prueba con pilotos reales en staging (cajas, VSC/FCY, DT, contactos) → lista de fallos.
6. Congelar 1.0: changelog, CHANGELOG de banners 2.0, promover en ventana (lun-jue ~13:00 CET).

## 8. Decisiones que necesito del dueño
1. ¿Culpa de incidentes: solo sugerencia o también sanción automática por contacto? (propuesta: solo sugerencia)
2. Bots en carreras reales: ¿sí/no y con qué reglas de §5?
3. ¿Quién cuenta como «piloto real» para la prueba de staging y cuándo?
4. Pace car #1/#3/#4 (ver `patch-roadmap.md`).
