# Búsqueda integrada en local

Levanta en tu máquina el camino completo
**Paperless → Search ACL → Search Service → Elasticsearch**, con Keycloak.
Es solo para desarrollo local; no lo uses en un servidor.

## Antes de empezar

- Docker Desktop en marcha.
- Windows: usa **Git Bash** (en PowerShell, `bash` puede abrir WSL).
- Tres carpetas hermanas: `paperless-ngx`, `search-service` y `ocr-service`
  (la ACL necesita un archivo de este último para compilar).
- `paperless-ngx` en una rama que incluya US-038 y
  `search-service` en `sprint-1`, incluyendo la corrección de ranking autorizado 
  de autocompletado.
- Si ya tenías el stack de una versión anterior, ejecuta `bash stack.sh down`
  antes de `up`: el autocompletado necesita un índice creado por esta versión.
- La primera vez necesita internet y descarga unos 8 GB de imágenes.
- Unos 4 GB de RAM libres para Docker.

## Arrancar, probar y parar

Desde `paperless-ngx/docker/search-local`:

| Paso     | Comando                 | Qué esperar                                                                                         |
| -------- | ----------------------- | --------------------------------------------------------------------------------------------------- |
| Arrancar | `bash stack.sh up`      | Termina mostrando la URL de Paperless                                                               |
| Probar   | `bash stack.sh smoke`   | Solo líneas `PASS`; un `FAIL` detiene la prueba                                                     |
| Ranking  | `bash stack.sh ranking` | Comprueba frecuencia autorizada y top-1 tras revocar permisos; crea cinco documentos de prueba     |
| Parar    | `bash stack.sh down`    | Borra contenedores **y datos** (documentos incluidos)                                               |

`ranking` imprime `RANKING_PREFIX` al terminar. Para volver a comprobar las
respuestas de esos documentos con la configuración activa, ejecuta
`bash stack.sh routing PREFIX` con ese valor.

`up` genera una CA local, certificados y secretos en `.local/` (ignorada por
git; no la subas). Para regenerarlos: `down`, borra `.local/` (en Linux puede
requerir `sudo`) y vuelve a `up`.

## Probarlo a mano

1. Abre <http://127.0.0.1:28000>. Usuario `admin`; la contraseña está en
   `.local/secrets/paperless-admin-password`.
2. Sube uno o más documentos y espera a que aparezcan en la lista.
3. Publícalos al Search Service: `bash stack.sh seed`
4. Busca. Sin el paso 3 la búsqueda no devuelve nada.

Para quitar un documento del índice de Search sin borrarlo de Paperless:
`bash stack.sh seed --delete ID`

## Qué funciona

Todo pasa por el Search Service, y Paperless aplica los permisos actuales sobre
lo que recibe:

- Búsqueda por texto, por título y avanzada (`query`).
- Resaltados (highlights) en la búsqueda por texto y avanzada. La búsqueda por
  título no resalta el contenido.
- Búsqueda global.
- Autocompletado: solo sugiere términos de documentos que el usuario puede ver.
  Un documento recién compartido (con un usuario o un grupo) aporta sus términos
  cuando se vuelve a publicar (`bash stack.sh seed`).
- Documentos similares (`more_like_id`). Con un documento de partida que el
  usuario no puede ver responde **403**.
- Selección masiva sobre cualquiera de esas búsquedas, `more_like_id` incluido.
- Cada usuario ve solo lo suyo y lo compartido con él. Quitar el permiso quita
  los resultados al instante, sin volver a publicar.
- Fechas relativas, por ejemplo `created:today`.
- Un evento de borrado quita el resultado.
- Si Search Service está caído, todo lo anterior responde **503**, nunca un
  resultado vacío con 200.

## Qué no funciona todavía

- **No hay publicador automático** (US-047). `seed` es un sustituto manual solo
  para desarrollo: si cambias un documento, vuelve a ejecutarlo. No maneja
  versiones de documentos.
- La similitud es léxica (por palabras), no semántica. La búsqueda vectorial de
  IA, si la configuras, no pasa por el Search Service.
- Un índice creado por una versión anterior no sirve para autocompletar
  (responde 503): hay que crearlo de nuevo y volver a publicar.

## Qué no comprueba `smoke`

- Un fallo solo de los resaltados: al parar Search falla antes la búsqueda.
- Resaltados de notas, versiones de documentos y la interfaz web.
- La composición del host ACL con OCR habilitado simultáneamente
  con Search. Este entorno es exclusivamente Search-only.
- La sincronización autoritativa y continua de documentos
  (US-047), ni la calificación operativa completa (US-039).

## Opciones

Se definen al ejecutar `up`:

| Variable              | Por defecto | Para qué                                                          |
| --------------------- | ----------- | ----------------------------------------------------------------- |
| `PAPERLESS_TIME_ZONE` | `UTC`       | Zona horaria de Paperless y de Search (siempre la misma en ambos) |
| `SEARCH_LOCAL_PORT`   | `28000`     | Puerto local de Paperless (solo `127.0.0.1`)                      |

```bash
PAPERLESS_TIME_ZONE=America/La_Paz bash stack.sh up
```

## Cómo está armado

| Pieza          | De dónde sale                                                             |
| -------------- | ------------------------------------------------------------------------- |
| Paperless      | Imagen oficial 3.2.1 con el `src/` de tu rama copiado encima (SQLite)     |
| ACL            | `PaperlessAcl/Dockerfile`, solo búsqueda (`Acl:Historical:Enabled=false`) |
| Search Service | `Dockerfile` de `search-service`; comparte red con su Valkey (loopback)   |
| Keycloak       | Modo desarrollo; los dos clientes se crean con `search_iam_provision.py`  |

Tras cambiar código, `bash stack.sh up` vuelve a compilar lo necesario.

## Si algo falla

```bash
docker compose -f compose.yaml ps -a
docker compose -f compose.yaml logs search-api acl webserver
```
