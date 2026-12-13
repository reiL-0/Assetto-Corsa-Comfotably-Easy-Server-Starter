# Qué apaños del manager/hub pasan a ser parche del juego (borrador, 2026-12-13 madrugada)

Petición del dueño: cambiar tipo de sesión (Carrera 1, Carrera 2…), reorganizar parrillas sin «práctica en medio» que a veces funciona y a veces no, qualy estilo F1 sin sesión intermedia y con parrilla automática, y que el anti-cheat también se beneficie; todo como parche **que no choque con CSP 0.3.1**.

## Dos sitios donde parchear (no confundirlos)
- **Servidor (acServer, binario Go con símbolos; ya lo parcheamos en memoria por ptrace):** decide sesiones y parrilla. Es donde está el grueso de los apaños.
- **Cliente (acs.exe, con PDB; parche por `ffi` en la app Lua de HLH Banners):** solo lo que el cliente decide solo (caja de pit, ventana de marcha, textos de pantalla, lectura de física para anti-cheat).

## Inventario: apaño de hoy → parche
| Hoy (apaño) | Dónde | Por qué es apaño | Parche propuesto | Estado |
|---|---|---|---|---|
| Parrilla = `BestLaps` de la sesión anterior puestos a 1 ms, 2 ms… (`app/gridtimes.py`, `/proc/pid/mem`) | servidor | acServer recalcula `main.NextGrid` en CADA `broadcastSession` desde `bestLapRank`; solo hay entrada «real» si antes hubo práctica/qualy → de ahí la «práctica en medio» (Ajuste) | **Escribir `main.NextGrid` directo DENTRO de `broadcastSession`**, tras el recálculo (decomp `main.c` 2614-2960) y **antes del bucle que llama a `main_sendSessionToClient`** (línea ~3066): ahí es donde se serializa el NEW_SESSION de cada cliente. **Corrección del debate (2026-12-13):** la nota del 2026-11-17 decía «al retorno»; el decompilado muestra que a esa altura los clientes conectados ya recibieron la lista, así que hay que parar en la llamada, no al volver. Quien entra tarde recibe `sendSessionToClient` en su handshake y lee `NextGrid` en ese momento (sin copia). Vale para Q→Carrera sin práctica, **Carrera 1→Carrera 2**, y reordenar cuando se quiera | probado en sim; falta integrarlo y probar con clientes (fake_client ya cubre el servidor) |
| Más de 3 sesiones: slice de `main.Sessions` agrandado a mano (`app/sessionpatch.py`) | servidor | ya es parche (bien); pero el **tipo** de una sesión no cambia con SET_SESSION_INFO | Permitir cambiar `Type` en el slot en memoria (Carrera 1 / Carrera 2 son dos slots tipo Race con nombre distinto) | por estudiar (la estructura de 15 palabras ya está descrita en `acserver-re/patches/grow_sessions.py`) |
| Qualy F1 Q1/Q2/Q3 + sesión «Ajuste» para entregar la parrilla (`knockout*.py`) | manager | la parrilla final solo podía pasar por una sesión intermedia | Con `NextGrid` directo, Q3→Carrera sin «Ajuste»; el manager calcula la parrilla (ya lo hace: `grid_now`) y la inyecta; puede alargarse Q3 sin penalizar | depende de la fila 1 |
| Q1/Q2/Q3 comparten índice en el cliente (cosmético) | cliente | el cliente busca la sesión por TIPO | Opcional: parche de datos del cliente; hoy solo estético | bajo |
| Caja de pit por slot (reordenar entry_list = reiniciar) | cliente | la caja se fija al conectar | `clients/hlh_pitbox` (hecho a nivel código, ver `docs/pit-box-patch.md`) | hecho, sin probar en juego |
| Ventana de marcha/salida en falso: `START_RULE=0` forzado por el hub | manager/hub | con 1 o 2 el cliente desbloquea marcha 12 s antes (`lockGearboxAtStartTimeMS = 12000` fijo en `initOnline`) | Interruptor por servidor (**hecho**, `startlock`); opcional: leer ese valor del servidor | hecho en manager |
| Espectador sin plaza | servidor | una entrada `SPECTATOR_MODE=1` sigue ocupando `sessionID` y `MAX_CLIENTS` | Parche del apretón de manos (acceso sin plaza) o entradas espectador generadas por el manager | por estudiar; el parche toca quién puede conectarse (riesgo alto) |

## Anti-cheat
Con la lectura por `ffi` el cliente puede dar **más datos reales** que la API de CSP: combustible y daño verdaderos, `finalRatio` (hoy «sin API CSP verificada»), si el coche está bajo IA, ayudas realmente activas, lista de módulos cargados y su hash (¿hay herramientas ajenas? ¿`dwrite.dll` de CSP 0.3.1 sin tocar?). 
**Límite que no cambia:** el cliente lo controla quien juega; un parche en su PC eleva el listón pero no prueba honestidad («firmado ≠ verdadero», ya en la memoria del anti-cheat). Lo defendible: cruzar con lo que ve el servidor (CAR_UPDATE, tiempos) y actuar solo con regla exacta y datos persistentes; nunca expulsar por falta de datos.

## No chocar con CSP 0.3.1 (reglas del parche)
1. **Solo datos, nunca código:** escribir campos que CSP no posee (matrices de caja, un entero); no parchear funciones (CSP ya engancha el exe vía `dwrite.dll`).
2. **Identificar la build de acs.exe y la de CSP** antes de escribir (TimeDateStamp/SizeOfImage ya; añadir hash/tamaño de `dwrite.dll` de CSP 0.3.1 y negarse con otra versión hasta validarla).
3. **Comprobar vtables y punteros; ante la duda, no escribir** (diseño de `pitbox.lua`, probado con mutaciones).
4. **Marcha atrás** (`restore`) y sin estado oculto: al salir del servidor, todo vuelve.
5. **Probar con CSP real**: ¿reescribe CSP `pitPosition` en `teleportCarTo`? ¿mueve algo en `onSessionStart`? Es la primera prueba en staging.

## Orden propuesto
1. `NextGrid` directo en el servidor (más valor, menos riesgo: lo conocemos y está probado en sim) → quita «Ajuste», habilita Carrera 1→2.
2. Tipo de sesión editable en el slot.
3. Caja de pit en cliente (código hecho): prueba con 2 clientes reales.
4. Anti-cheat por lectura de física: primero en **modo sombra** (solo registrar).
5. Espectadores: decidir tras ver 1-2.
Antes de construir 1, 2 y 4: `debate` (CLAUDE.md: estado compartido y escritura de memoria de procesos ajenos).

## Debate con Gemini (arquitecto), 2026-12-13: qué se aceptó
- **Aceptado y verificado en código:** el punto de inyección (arriba). **Aceptado:** cambiar `Type` solo en slots FUTUROS y antes de entrar en ellos (resultados, penalizaciones, `IsOpen` y ACSP lo derivan al empezar la sesión). **Aceptado:** `NextGrid` debe llevar a TODOS los coches conectados (los que el director no nombra, al final, en orden fijo) y no pasar de `cap`; mutar dentro de la capacidad existente.
- **Aceptado, pendiente de hacer:** el proceso que parchea por ptrace debe tener recuperación (si muere con el servidor parado o un breakpoint puesto, el servidor no puede quedar congelado), y un **kill-switch** por servidor que vuelva al método del «Ajuste» si la validación de memoria falla; telemetría mínima (hash de `acs.exe`, de `dwrite.dll`, parches activos, circuit breaker).
- **Aceptado:** parche de caja con **circuit breaker** (`pitbox.verify`: leer tras escribir y tras cambio de sesión; si el valor no es ni el original ni el escrito, parar de escribir y NO restaurar encima de lo que haya puesto CSP). Hecho en `clients/hlh_pitbox`.
- **Anti-cheat por ffi: SACADO de esta fase.** Leer la lista de módulos/rutas del PC del jugador es indistinguible de spyware (rutas con el usuario de Windows, RGPD), choca con overlays legítimos y es evadible. Se queda solo: invariantes internos de física de `acs.exe`, sin rutas ni PII, con aviso/consentimiento y script auditable; y el peso de la detección en el servidor (tiempos/telemetría). 
- **Espectadores sin plaza: aplazado** hasta consolidar parrilla, tipo de sesión y caja.
- **Pruebas exigidas antes de staging con clientes reales:** ≥100 transiciones automáticas P→Q→R1→R2→R3 con reconexiones durante `broadcastSession` (cero panics), matriz de bordes de parrilla (llena, parcial, más coches que plazas, desconexión/reconexión, entrada tarde antes/durante/después de NEW_SESSION), integridad de `.json`/`bestLapRank`/ACSP entre R1 y R2, parche de caja con CSP en varias configuraciones y un no-op limpio con `dwrite.dll` no soportada.
