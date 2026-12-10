# ISAI // DevOps Command Center

TUI de solo lectura para Ubuntu Server (sin entorno grafico, sin navegador y sin puertos de red propios). Python + Rich + psutil. Las graficas acumulan muestras reales en memoria; no se generan datos artificiales.

## Instalar

```bash
sudo apt update
sudo apt install -y python3 python3-venv
cd devops-command-center
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python dashboard.py
```

Salir con Ctrl+C. Para una consola Linux con fuentes limitadas:

```bash
.venv/bin/python dashboard.py --ascii
```

## Personalizar

```bash
.venv/bin/python dashboard.py --title ISAI --interface enp3s0 --gpu 0 --interval 1 --external-interval 5
```

La interfaz de red se detecta por la ruta IPv4 predeterminada; para otra interfaz, usa `--interface`. `--disk /` controla el punto de montaje monitorizado. `--gpu 0` selecciona el indice NVIDIA. La grafica de red representa RX+TX, con escala automatica, y los valores separados aparecen debajo. La grafica GPU tiene escala fija 0-100%. Ambas conservan hasta 120 muestras.

El panel NVIDIA solo aparece cuando se detecta una GPU NVIDIA. La temperatura del CPU se muestra en la telemetria del sistema con los sensores que Linux expone a `psutil`. En el panel NVIDIA se muestra la temperatura de la GPU seleccionada con `--gpu`. Las GPU AMD e Intel con un sensor de temperatura compatible se muestran en la telemetria del sistema. `N/A` indica una lectura no disponible.

### Alertas e historial de temperatura

La terminal marca `DISK ALERT` cuando el disco alcanza el 85 % de uso y `HOT` cuando un sensor de CPU o GPU alcanza los 85 °C. Los avisos se actualizan con cada lectura. Para cambiar los umbrales:

```bash
.venv/bin/python dashboard.py --disk-warn 90 --cpu-warn 80 --gpu-warn 82
```

Cada sensor guarda sus ultimas 120 muestras en memoria. `MAX` muestra el pico de esa ventana. La grafica se ajusta al rango observado y deja un hueco cuando falta una lectura. CPU, AMD e Intel usan `--interval` (120 s de historial con el valor inicial). NVIDIA usa `--external-interval` (10 min con el valor inicial). El historial empieza desde cero al abrir el panel.

### Servicios

Por defecto se vigilan Dokploy, PostgreSQL, Redis, Gitea, MinIO y Qdrant. Para reemplazar la lista:

```bash
.venv/bin/python dashboard.py \
  --service 'Dokploy=dokploy' \
  --service 'PostgreSQL=postgres,postgresql' \
  --service 'Redis=redis' \
  --service 'Gitea=gitea' \
  --service 'MinIO=minio,rustfs' \
  --service 'Qdrant=qdrant' \
  --service 'Ollama=ollama'
```

Cada alias se compara con tokens en nombres e imagenes de contenedores. Es una heuristica: ajusta los alias a tu despliegue. Un mismo contenedor puede coincidir con varios servicios. Se incluyen contenedores detenidos y los estados health cuando Docker los informa. UP significa que todos los contenedores coincidentes estan en ejecucion y no declaran un healthcheck fallido o iniciandose; no garantiza disponibilidad HTTP o de la aplicacion. NOT FOUND indica que no hubo coincidencias; UNKNOWN significa que no se pudo consultar Docker. La app usa el contexto Docker activo del usuario y no modifica permisos ni contenedores. El acceso al socket Docker es privilegiado; no se recomienda abrirlo ni cambiar sus permisos indiscriminadamente.

Agrega `--http-check 'NOMBRE=URL'` por cada servicio HTTP que quieras comprobar. Sustituye los dominios de ejemplo por los de tu despliegue:

```bash
.venv/bin/python dashboard.py \
  --http-check 'Dokploy=https://dokploy.example.com/' \
  --http-check 'Gitea=https://gitea.example.com/api/healthz'
```

`/api/healthz` es el endpoint de salud de Gitea. [Documentacion de Gitea](https://docs.gitea.com/1.23/installation/install-on-kubernetes/#health-check-endpoint)

`SERVICE STATUS` muestra las comprobaciones HTTP antes de las filas de Docker. Cada `GET` mide los milisegundos hasta recibir las cabeceras de respuesta. Los codigos `2xx` se muestran en verde, `3xx` en amarillo y otros codigos o errores en rojo. Se muestra el codigo original de las redirecciones. La conexion HTTPS valida el certificado y las operaciones del socket tienen un limite de 3 s. Los chequeos se ejecutan en segundo plano con `--external-interval`.

### Trafico de Traefik y contenedores

En el monitor o por SSH, pulsa `1` para el resumen, `2` para Traefik y `3` para contenedores. Usa `j` y `k` para cambiar de pagina, y `q` o Ctrl+C para salir. El resumen muestra las peticiones y respuestas `5xx` registradas en los ultimos 60 segundos, junto a la cantidad de contenedores y sus problemas.

La vista Traefik usa el registro JSON de **Requests** de Dokploy, en `/etc/dokploy/traefik/dynamic/access.log` por defecto. Si **Requests** esta desactivado, activalo desde Dokploy y recarga Traefik para aplicar la configuracion. El usuario del Command Center necesita acceso de lectura al archivo. La vista muestra hasta 200 peticiones recientes con hora local, dominio, metodo, ruta, codigo y duracion. Omite las cabeceras, las IP y los parametros de consulta. El resumen revisa hasta los ultimos 2 MiB del archivo y marca los conteos como minimos (`>=`) cuando ese limite corta la ventana de 60 segundos. [Dokploy 0.31.9](https://github.com/Dokploy/dokploy/blob/v0.31.9/apps/dokploy/server/api/routers/settings.ts#L1037-L1090)

La vista de contenedores recorre el contexto Docker activo, con los `unhealthy` y otros fallos al principio. Usa las etiquetas de Compose o Swarm para agruparlos. Muestra el estado, CPU, RAM y totales acumulados RX/TX de cada contenedor. Los valores de uso aparecen cuando Docker los informa. [Metricas en Docker Docs](https://docs.docker.com/reference/cli/docker/container/stats/)

```bash
.venv/bin/python dashboard.py --view traefik --traefik-log /ruta/access.log
.venv/bin/python dashboard.py --view containers --once
```

## Diagnostico y pruebas

```bash
nvidia-smi
docker context show
docker ps -a
ip -br link
.venv/bin/python dashboard.py --once
.venv/bin/python -m unittest -v
```

Se recomienda 120 columnas x 35 filas. En terminales pequenas (minimo 80 x 24) algunos detalles y servicios se condensan. La opcion --ascii reemplaza bordes y barras Unicode; los colores reales dependen de la consola. No se necesita NVIDIA Container Toolkit para consultar la GPU del host con nvidia-smi. Si se detecta una GPU NVIDIA pero falla la consulta, el panel muestra el error. Docker muestra un estado de indisponibilidad si no se puede consultar.

Las pruebas cubren parsing, estados, alertas, historial y renderizado, incluyendo las lecturas simuladas de GPU.
