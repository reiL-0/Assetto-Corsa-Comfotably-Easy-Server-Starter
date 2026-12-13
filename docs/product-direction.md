# Dirección de producto: penalizaciones, banderas y órdenes de carrera (borrador para hablar contigo)

Escrito de noche a partir de lo que ya construiste (memorias, plan, código) y de lo que dijiste. **Es una lectura mía: corrígela.**

## Lo que entiendo que quieres lograr
Un servidor de Assetto Corsa que **se dirige solo como una carrera real**: el director es automático (banderas, VSC/FCY, pace car, salidas, boxes, sanciones), el piloto lo ve en pantalla (HLH Banners/CSP) y un dueño de liga que no sabe de ini ni de scripts lo configura con unas pocas decisiones. El cliente de fuera compra "una liga que funciona", no un manager.

## Cómo lo vería alguien de fuera (dueño de liga nuevo)
1. Crea servidor → elige un **preset** (sprint, resistencia, NASCAR, F1) → ya tiene reglas coherentes.
2. Sus pilotos entran con HLH Banners (obligatorio, con versión): ven lo que se les pide (banderas, sanciones, quién es el pace car) en su idioma y unidades.
3. Algo pasa en pista → el sistema decide y **explica en una línea** al piloto y al director por qué.
4. Al final, resultados y sanciones **auditables**: qué se aplicó, por qué, y cómo se apeló/anuló.
Lo que más rompe esa promesa: sanciones sin explicación, comportamientos distintos entre servidores, y todo lo que "funciona solo en mi servidor".

## Lo que hay hoy (resumen honesto)
- Fuerte: cortes con escalera, VSC/FCY con delta, NASCAR/caución, juez de salida y de "listo", jueces v2, stop&go diseñado, endurance (clases, relevos), retos automáticos, anti-cheat por fases, ELO.
- Frágil/sin probar en juego: stop&go en vivo, caja/relevo endurance, pace car en NASCAR, parrilla por tiempos con cliente real, apps requeridas (no expulsar sin prueba).
- Hueco principal: **la salida en falso no era configurable** (esta noche: interruptor por servidor, regla del juego 1/2) y **las cajas no siguen la clasificación** (esta noche: orden por salida de boxes + parche de cliente pendiente de offsets).

## Principios que propongo (para decidir contigo)
1. **Un solo orden de verdad**: el manager decide y el hub ejecuta; el piloto nunca ve dos autoridades (juego vs script).
2. **Todo sanción tiene motivo visible** (banner + línea en el log del director) y un botón de anular para el director.
3. **Valores por defecto por categoría** (presets) y solo 5-6 perillas por servidor; lo demás, en "avanzado".
4. **Nada nuevo sin sonda/prueba con cliente real**; los bots (esta noche) sirven para regresión, no para decidir reglas.
5. **Mismo comportamiento en OPR, Grid y clientes**: lo que no esté en el instalador de Grid no existe.

## Preguntas para la mañana (cada una cambia lo que construyo)
1. **Salida en falso**: ¿qué sanción por defecto? (a) regla nativa 1 = teletransporte a boxes, (b) nativa 2 = drive-through, (c) juez propio con +N s. ¿Distinta en resistencia?
2. **Cajones**: ¿P1 en la caja más cercana a la salida solo en carrera, o también en práctica/qualy? ¿Qué pasa con pilotos que se reconectan (conservan su caja o se reasigna)? ¿Equipos/compartidos (`a;b`) = una caja?
3. **Pace car**: ¿lo quieres siempre automático (bot) o también controlable a mano por el director en la ventana de Race Control? ¿Alguna liga querrá salida lanzada (como en la guía de WSS: 100/125 km/h)?
4. **Apps requeridas**: ¿qué hace el servidor con quien no tiene HLH Banners en la versión pedida: avisar, mandar a boxes, expulsar tras N s? (hoy: no expulsar sin prueba.)
5. **Cliente externo**: ¿el primer comprador es una liga con servidor propio (instalador de Grid) o hosting tuyo? Decide si priorizo el instalador/actualizaciones o el panel.
6. **Apelaciones**: ¿el piloto puede reclamar una sanción desde el juego/web, o solo el director revisa en el panel?
7. **Métrica de calidad**: ¿qué te dolería más que viera un cliente: sanción injusta, bandera que no sale, bot que choca, o menú confuso?

## Qué haría después (sin tu decisión no empiezo)
Orden propuesto: (1) salida en falso y cajones terminados y probados en staging con 2 clientes; (2) log del director visible para el piloto ("por qué"); (3) presets por categoría; (4) pace car manual en Race Control; (5) apelaciones. 
