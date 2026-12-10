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

## Diagnostico y pruebas

```bash
nvidia-smi
docker context show
docker ps -a
ip -br link
.venv/bin/python dashboard.py --once
.venv/bin/python -m unittest -v
```

Se recomienda 120 columnas x 35 filas. En terminales pequenas (minimo 80 x 24) algunos detalles y servicios se condensan. La opcion --ascii reemplaza bordes y barras Unicode; los colores reales dependen de la consola. No se necesita NVIDIA Container Toolkit para consultar la GPU del host con nvidia-smi. Si no hay GPU o Docker disponible, la interfaz muestra un estado de indisponibilidad sin inventar valores.

Validado con pruebas unitarias de parsing, estados, renderizado y una captura real del entorno de ejecucion sin GPU/Docker. No se ha probado en el hardware especifico del usuario.
