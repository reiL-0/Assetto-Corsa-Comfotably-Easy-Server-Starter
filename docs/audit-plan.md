# Auditoría adversaria del manager y el hub (2026-12-13)

**Objetivo del dueño:** con lo ya construido, encontrar fallos, bugs y huecos de diseño (no «qué debería hacer cada módulo», sino **dónde falla**); calificar cada categoría; tener el mejor sistema de penalizaciones, con todos los iconos y funciones internas presentes; y lo que mejore con un parche, hacerlo. Cada categoría debe quedar sin fallas.
**Límites:** hasta ~10:00 CDMX, solo local y staging, nada de producción/push/main. Gemini como segundo juez; cada hallazgo se verifica en el código antes de actuar.

## Método por categoría
1. Inventario real (qué existe en código, iconos, i18n, tests).
2. Ataque: escenarios adversarios (reconexión, reinicio del manager, orden de eventos, sesión que cambia, doble envío, datos faltantes, corte de red) como tests que **fallan** si hay bug.
3. Gemini juzga el diseño y el diff con preguntas concretas (máx. 2 pasadas).
4. Arreglo mínimo + test (con mutación cuando es barato) + commit.
5. Calificación 0-5 y qué falta.

## Categorías y calificación (se actualiza)
| # | Categoría | Nota | Hallazgos abiertos |
|---|---|---|---|
| 1 | Libro de penalizaciones (cortes, DT, stop&go, tiempo, negra/DSQ, meatball): detectar → mostrar → aplicar → cobrar al resultado → retirar | ? | DT sin cumplir en sesión manual no llega al resultado |
| 2 | Neutralizaciones: VSC, FCY, amarilla, roja, bandera verde temporizada, caución NASCAR | ? | hub ciego (hecho) |
| 3 | Salidas: parrilla, falsa salida, formación F1, pace car (arranque, aparcado, rampa) | ? | aparcado por coordenadas |
| 4 | Incidentes y contactos (velocidad, culpa, contador por piloto) | ? | velocidad relativa (hecho); culpa y contador |
| 5 | Live timing y banners: todos los iconos tienen disparador, texto i18n, sin números falsos | ? | |
| 6 | Resistencia (relevos, stints, cajas) | ? | Fase 0 en juego |
| 7 | Bots (carrera, pace car) y adversarios | ? | 3 layouts sin limpiar |
| 8 | Robustez: reinicio del manager, corte de red, estado persistido, planes de respaldo, kill-switches | ? | |
| 9 | Parches nativos (cajas, NextGrid, sesión) y coexistencia con CSP 0.3.1 | ? | sin cliente real |
| 10 | Despliegue/ops: migraciones, rollback, monitores | ? | |

## Registro de ronda
(se añade una línea por bloque con hora CDMX)
