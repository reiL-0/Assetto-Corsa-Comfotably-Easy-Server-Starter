# Vuelta perdida en el relevo: abono automático

## Causa (decompilado)
- Cliente (`TimeTransponder`): una vuelta solo se envía si ESE cliente cruzó todos los sectores. El que entra y aparece en un cajón ANTES de la meta no envía su primer cruce.
- Servidor: no calcula vueltas; `SessionResult.LapCounter[slot]` (offset 24), `TotalTime[slot]` (36), `main.LeaderLapCount`. Orden de carrera: LapCounter, luego TotalTime; se reordena en la siguiente vuelta de cualquiera.

## Regla (solo carrera, solo coche compartido)
1. **Al irse A:** vuelta pendiente si desde su último cruce avanzó >= 0.85 de vuelta SIN saltos (un teletransporte reinicia el avance), estaba parado (< 5 km/h) y en la segunda mitad del trazado (spline > 0.5, antes de la meta).
2. **Al entrar B:** B tiene que aparecer parado a <= 8 m de donde quedó A (= mismo cajón).
3. **B cruza la meta:** se esperan 5 s. Si llega `lap_completed`, nada. Si no, se abona 1.
4. **Abono:** memoria de acServer (LapCounter+1, TotalTime += tiempo desde la última vuelta, LeaderLapCount = max), tablero del manager, y un archivo junto al resultado para que web y sanciones cuenten la vuelta.
5. No se abona (solo se anota en el log) si la carrera ya tiene bandera a cuadros o si el abono completaría la última vuelta de una carrera por vueltas.

## Escenarios (gravedad 1-5 = daño si se resuelve mal)
| # | Situación | Resultado esperado | G |
|---|---|---|---|
| 1 | Cajón antes de la meta, A para, sale, entra B, cruza | abona 1 | 5 |
| 2 | Cajón después de la meta (A ya cruzó) | nada (spline < 0.5) | 5 |
| 3 | Parada en boxes sin desconectar | nada | 5 |
| 4 | A se cae en pista antes de la meta; B nace en boxes | nada (parado lejos del cajón) | 5 |
| 5 | A choca y queda parado en pista, sale | nada (B no aparece ahí) | 4 |
| 6 | A pulsa «volver a boxes» a media vuelta y sale | nada (el salto reinicia el avance) | 5 |
| 7 | A hace casi toda la vuelta, teletransporte a boxes, sale | nada (salto) | 4 |
| 8 | A se desconecta rodando por el pit lane | nada (no estaba parado) | 3 |
| 9 | A vuelve él mismo (caída de internet en el cajón) | abona 1 (misma pérdida) | 3 |
| 10 | A→B, B sale sin cruzar, entra C, cruza | abona 1, una sola vez | 3 |
| 11 | B cruza y su juego SÍ envía la vuelta | nada | 5 |
| 12 | Oscilación o doble paquete en la meta | un solo abono | 4 |
| 13 | Nadie entra / B entra tras cambiar de sesión | pendiente borrado | 4 |
| 14 | Práctica o qualy | nada | 4 |
| 15 | Coche no compartido que reconecta | nada | 3 |
| 16 | Bandera a cuadros ya ondeada | nada, log para comisarios | 4 |
| 17 | La vuelta perdida es la última (carrera por vueltas) | nada, log | 4 |
| 18 | Primera vuelta (relevo antes de la primera vuelta contada) | abona 1 | 2 |
| 19 | Paquetes UDP perdidos unos segundos (avance < 0.1) | sigue contando | 3 |
| 20 | Reinicio del manager entre A y B | sin abono (estado en RAM), aceptado | 2 |
| 21 | acServer de otra versión / memoria inesperada | no escribe, log | 5 |
| 22 | La sesión cambia entre decidir y escribir | no escribe | 5 |
| 23 | Penalización en segundos sobre ese coche | el resultado cuenta la vuelta abonada | 4 |
| 24 | Dos relevos de coches distintos a la vez | independientes | 3 |
| 25 | A hace marcha atrás antes de salir | el avance resta; sigue válido si >= 0.85 | 1 |

## Soluciones comparadas (1-5)
| Opción | Correcta en juego | Riesgo | Coste | Veredicto |
|---|---|---|---|---|
| Escribir en memoria de acServer + archivo de resultado | 5 | 3 | 3 | elegida |
| Solo web/resultados | 2 | 1 | 2 | el juego y la bandera quedan mal |
| Cajones después de la meta | 4 | 1 | 4 | depende de cada pista |
| Regla «cruza antes de relevar» | 1 | 1 | 1 | impracticable |
| Parchear el binario | 5 | 5 | 5 | descartada |
