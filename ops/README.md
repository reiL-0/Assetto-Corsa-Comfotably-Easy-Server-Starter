# ops — instalar y vigilar el manager (fuera del manager)

**Purpose:** dejar el manager instalado de forma repetible en una máquina nueva y avisar al Discord de la liga cuando algo falla, desde un proceso aparte (un manager caído no puede avisar de sí mismo).

## Files
| Archivo | Qué es |
|---|---|
| `watchdog.py` | Script (solo stdlib) que corre cada 2 min. Comprueba `manager` (`/healthz`), `backup` (el `status.json` de `opr-backup`: último respaldo ok, subida a Drive ok, no más viejo de 36 h), `disk` (partición al ≥ 85 %) y las URLs extra de `WATCHDOG_URLS`. Un fallo se anuncia tras 2 corridas seguidas (sin ruido por reinicios), se repite cada 6 h mientras siga y se avisa «se recuperó». Estado en `/var/lib/acm-watchdog/state.json`. `python3 ops/watchdog.py --selftest`. |
| `acm-watchdog.service` / `.timer` | Unidades de systemd (root, `oneshot`). Leen `/etc/acm.env` (de ahí sale `ACM_DISCORD_STATUS_WEBHOOK`, el mismo webhook de «servidor encendido/apagado») y, si existe, `/etc/acm-watchdog.env` para ajustar las variables `WATCHDOG_*`. |

| `install.sh` | Instalador idempotente para una máquina limpia (Debian 13 / Ubuntu 24.04): paquetes, usuario `acm` con linger (los límites de CPU/RAM por servidor corren en su systemd de usuario), carpetas, `app/` + venv, `/etc/acm.env` (se crea vacío, **nunca se sobrescribe**), `acm.service` (con `KillMode=process` para que los acServer sobrevivan a un reinicio, `Nice=-5` y, si se pide, `CPUAffinity`), el vigilante y su temporizador; opcional `--ufw` (ssh + 9600-9699 tcp/udp, sin 80/443 porque la web va por túnel), `--db` (restaura la base del respaldo, se niega a pisar una existente) y `--no-start`. `DRY=1` solo imprime. Espera `/healthz` al final. **No trae** el binario `acServer` ni `content/` (los pones tú) ni los secretos. |
| `opr_prof.py` | Perfilador por función (solo stdlib, Python 3.12+) que lanza el manager o la web sin tocar su código y anota llamadas, tiempo de principio a fin y CPU por función, módulo y grupo de hilos. Se apaga solo (`--minutes`). Uso en su docstring; `report <carpeta>` resume. `deploy.sh` no copia `ops/`: va a mano a `/opt/opr-prof/`. No mide RAM por función (para RAM por proceso: `app/resourcelog.py`). |

## Máquina nueva (migración, reconstrucción)
1. `git clone` del manager y `sudo ops/install.sh --ufw --no-start` (antes, `DRY=1` para ver qué hará).
2. Llenar `/etc/acm.env` con los secretos de tu gestor de contraseñas (no van en el respaldo).
3. Poner `acServer` y `content/` en `/opt/acserver` (los mods salen del catálogo: nombre + enlace oficial).
4. Restaurar los datos: `restore.py` del respaldo cifrado (ver `OPR WP/ops`) y ejecutar `sudo ops/install.sh --no-start --db .../db/manager.db` antes del primer arranque; copiar los `results/` de cada instancia.
5. `sudo systemctl restart acm.service acm-watchdog.timer`. Las ligas, eventos, tokens y sanciones vuelven con la base.
- Lo que **no** automatiza: la web y su base, `cloudflared`/WireGuard y el DNS (van con la migración de CDMX).

## Variables del vigilante (todas opcionales)
`WATCHDOG_MANAGER` (`http://127.0.0.1:8080`), `WATCHDOG_BACKUP_STATUS`, `WATCHDOG_DISK_PATH` (`/`), `WATCHDOG_DISK_PCT` (`85`), `WATCHDOG_URLS` (`sitio=http://127.0.0.1:5100/,tunel=http://10.8.0.2:8080/healthz`; para vigilar el túnel de CDMX basta agregar su otro extremo), `WATCHDOG_STATE`.

## Instalar solo el vigilante (en una máquina que ya tiene el manager; `deploy.sh` no copia `ops/`)
    scp ops/watchdog.py root@VPS:/opt/acm/watchdog.py
    scp ops/acm-watchdog.service ops/acm-watchdog.timer root@VPS:/etc/systemd/system/
    ssh root@VPS 'systemctl daemon-reload && systemctl enable --now acm-watchdog.timer'

## Interactions
- **Lee:** `/healthz` del manager, `status.json` del respaldo (`OPR WP/ops/backup.py`), el disco. **Escribe:** su estado y un POST al webhook de estado de Discord.
- Los avisos pendientes se guardan atómicamente antes del POST. Si Discord falla, conserva las marcas anteriores y reintenta el aviso en la siguiente corrida. Un estado antiguo `{}` sigue siendo válido; un estado corrupto se reinicia. Si Discord acepta el POST pero falla el guardado posterior, el aviso puede repetirse (no hay transacción entre disco y Discord).

El unit generado por `ops/install.sh` fija `UMask=0077` en `[Service]`:
los archivos nuevos del manager y sus procesos hijos quedan privados al usuario del servicio.
Para el unit vivo del VPS, aplicar manualmente un drop-in con `systemctl edit acm`:

```ini
[Service]
UMask=0077
```

Después ejecutar `systemctl daemon-reload` y reiniciar el manager para aplicar la máscara.
No cambia los permisos de archivos existentes.

## Staging del manager (misma VPS)

`ops/staging_setup.sh` (una vez: `ssh root@<vps> 'STAGING_ALLOW_IP=<tu IP>' bash -s < ops/staging_setup.sh`, la IP es opcional) crea `/opt/acm-staging`: usuario `acm-staging`, servicio `acm-staging` en `127.0.0.1:8081`, su propia base de datos, una copia de `/opt/acserver` (sin `cfg` ni `logs`) y **puertos de juego 9800-9899** (HTTP interno 9900-9924). Producción usa 9600-9699 (9700-9724): no pueden coincidir (`tests/test_staging_ports.py`). Sin Discord, sin secreto de claim y sin scripts CSP: nada de lo que haga llega a los pilotos ni a la web de producción.

- `DEPLOY_ENV=staging ./deploy.sh` sube el código a staging. Producción **solo** acepta un árbol que staging ya levantó (`DEPLOYED.tree`), nunca uno sin commit y nunca con pilotos conectados (`DEPLOY_SKIP_STAGING=1` / `DEPLOY_FORCE_PLAYERS=1` para un hotfix).
- Reiniciar el manager de staging no mata sus `acServer` (mismo `KillMode=process` que producción): desplegar allí ensaya la re-adopción.
- La base de staging empieza vacía (no se copia la de producción: traería servidores con los puertos 9600). El primer `POST /users` crea el administrador; su contraseña y la de la web de staging están en `/opt/acm-staging/admin-password` y `/opt/oprweb-staging/password` (solo root).
- Para jugar contra staging: `ufw allow from <tu IP> to any port 9800:9899 proto tcp|udp` (lo hace `STAGING_ALLOW_IP`); quítalo con `ufw status numbered` + `ufw delete <n>`.

