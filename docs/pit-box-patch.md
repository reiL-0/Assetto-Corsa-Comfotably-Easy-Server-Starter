# Parche de caja de pit (HLH Banners) — diseño y estado, 2026-12-13

## Qué resuelve
Que la caja de cada piloto siga la parrilla (P1 = la más cercana a la salida del pit lane) **sin reiniciar el servidor ni reconectar**. AC fija la caja al conectar (`AC_PIT_<sessionID>`); el servidor no la maneja y ningún mensaje la cambia.

## Cómo (verificado en el exe, no probado en juego)
- Offsets y vtables salen de `acs.exe` (MD5 55ec9cc371b92087165652676fcd5803, TimeDateStamp 0x5a55e7a8, SizeOfImage 0x15e1000, **ASLR activo**: base en ejecución) con su `acs.pdb`. Reproducible: `docs/ghidra/Export*.java` + sus salidas `*.txt`.
- Cada cliente ya tiene la matriz de caja de **todos** los coches (`CarAvatar+0x1078`). «Darme la caja del slot K» = copiar esa matriz sobre la mía en tres sitios: `CarAvatar+0x1078`, `Car+0x3a90`, `PitStop+0xe0` (vec3 = bytes 48..59). Nunca se mandan coordenadas, solo un número de slot.
- El `Sim` no tiene puntero global (es un objeto de montón): se busca su vtable (`base+0x4d8010`) en memoria privada RW y se exige **exactamente una** coincidencia; luego `Sim.cars` (+0x208) y comprobaciones de vtable en cada puntero. Cualquier discrepancia = no escribe nada (`clients/hlh_pitbox/pitbox.lua`, test con memoria falsa: `luajit clients/hlh_pitbox/test_pitbox.lua`; probado con 7 mutaciones de offsets/vtables, todas detectadas).
- Es Lua con LuaJIT `ffi` (HLH Banners ya es app Lua de CSP; el Python es historia, ver su CONTRACT.md).

## Lo que falta (en este orden)
1. **Prueba en juego** (cliente real, staging, 2 pilotos): ¿mueve de verdad la parada, el teletransporte a boxes y el marcador de pit? Dudas abiertas: el indicador gráfico (`PitStop.pitIndicator`) no se mueve; los otros clientes siguen viendo mi caja original (cosmético); `CarRaceInfo.spawnPositionIndex` (map «PIT»→id) sigue con el valor viejo y alguna recarga podría releerlo.
2. **Contrato**: HLH Banners dice «no escribe nada por orden del script». Esto lo enmienda: el script manda **un número** (slot) y la app, tras validar build y punteros, copia memoria propia. Decisión del dueño; ver riesgo abajo.
3. **Estado del hub**: `/api/csp/state` debe llevar `pitbox: {slot_del_piloto: slot_de_la_caja}` (calculado con `app/pitboxes.py` al terminar la qualy / al formar la parrilla); el hub lo reenvía por evento compartido (`HLH.Pit.box` = número) a la app.
4. **Los jueces del manager** (piloto «en su caja», retención en boxes, relevos de endurance) deben usar la caja **asignada**, no `AC_PIT_<slot>`.
5. Marcha atrás: `M.restore` devuelve la caja original; con otra build del exe o cualquier puntero raro, no se parchea.

## Riesgo (security-lessons)
Un script de servidor ajeno no manda direcciones ni datos: solo un entero 0..N que se valida contra los coches conocidos. Aun así es escritura en memoria del juego por orden de red: por eso solo con build exacta, punteros comprobados y sin tocar nada si algo no cuadra. Falta pasar el diseño por `debate` (CLAUDE.md: estado compartido/llamadas remotas) antes de integrarlo en la app.
