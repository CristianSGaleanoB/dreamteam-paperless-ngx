# Búsqueda integrada en local

Levanta en tu máquina el camino completo, en las dos direcciones:

- **Buscar:** Paperless → Search ACL → Search Service → Elasticsearch.
- **Indexar:** Paperless (PostgreSQL) → publicador por Celery → Valkey (TLS) →
  Search Service → Elasticsearch.

Es solo para desarrollo local; no lo uses en un servidor.

## Antes de empezar

- Docker Desktop en marcha.
- Windows: usa **Git Bash** (en PowerShell, `bash` puede abrir WSL).
- Tres carpetas hermanas: `paperless-ngx`, `search-service` y `ocr-service`
  (la ACL necesita un archivo de este último para compilar).
- `paperless-ngx` y `search-service` en ramas que incluyan US-047.
- Si ya tenías el stack de una versión anterior, ejecuta `bash stack.sh down`
  antes de `up`: cambió la base de datos y el broker.
- La primera vez necesita internet y descarga unos 8 GB de imágenes.
- Unos 4 GB de RAM libres para Docker.

## Arrancar, probar y parar

Desde `paperless-ngx/docker/search-local`:

| Paso        | Comando                 | Qué esperar                                                                                    |
| ----------- | ----------------------- | ---------------------------------------------------------------------------------------------- |
| Arrancar    | `bash stack.sh up`      | Termina mostrando la URL de Paperless                                                          |
| Probar      | `bash stack.sh smoke`   | Solo líneas `PASS`; un `FAIL` detiene la prueba                                                |
| Ranking     | `bash stack.sh ranking` | Comprueba frecuencia autorizada y top-1 tras revocar permisos; crea cinco documentos de prueba |
| Reconstruir | `bash stack.sh rebuild` | Crea un índice nuevo desde Paperless y lo activa                                               |
| Calificar   | `bash stack.sh qualify` | Carga de documentos antiguos, reconstrucción con cambios en curso y caída del broker           |
| Parar       | `bash stack.sh down`    | Borra contenedores **y datos** (documentos incluidos)                                          |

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
3. Busca. En unos segundos aparecen: el publicador los envía solo.

Estado de la cola de publicación:

```bash
docker compose -f compose.yaml exec -u paperless webserver \
  python3 /usr/src/paperless/src/manage.py search_publication_status
```

## Qué hace `rebuild`

1. Pausa la publicación. Paperless sigue aceptando cambios.
2. Registra los documentos que aún no tenían evento y exporta un snapshot
   firmado.
3. Search construye un índice nuevo, lo valida y lo activa en modo
   autoritativo.
4. Reanuda la publicación: los cambios retenidos llegan al índice nuevo.

Si algo falla antes de activar, la publicación se reanuda sola y sigue el índice
anterior. Si falla la activación, queda pausada: revisa
`--activation-status` antes de continuar. Mientras haya una pausa, `rebuild` se
niega a empezar para no liberar la de otra operación; para quitarla a mano usa
`search_publication_barrier release`.

## Qué funciona

Todo pasa por el Search Service, y Paperless aplica los permisos actuales sobre
lo que recibe:

- Los cambios se publican solos: crear, editar, compartir, enviar a la papelera
  y restaurar.
- Búsqueda por texto, por título y avanzada (`query`).
- Resaltados (highlights) en la búsqueda por texto y avanzada. La búsqueda por
  título no resalta el contenido.
- Búsqueda global.
- Autocompletado: solo sugiere términos de documentos que el usuario puede ver.
- Documentos similares (`more_like_id`). Con un documento de partida que el
  usuario no puede ver responde **403**.
- Selección masiva sobre cualquiera de esas búsquedas, `more_like_id` incluido.
- Cada usuario ve solo lo suyo y lo compartido con él. Quitar el permiso quita
  los resultados al instante.
- Fechas relativas, por ejemplo `created:today`.
- Con el broker caído, los cambios se guardan y se envían al volver.
- Si Search Service está caído, las búsquedas responden **503**, nunca un
  resultado vacío con 200.

## Límites

- El índice va unos segundos por detrás de Paperless; más durante `rebuild`.
- La similitud es léxica (por palabras), no semántica. La búsqueda vectorial de
  IA, si la configuras, no pasa por el Search Service.
- El snapshot admite hasta 100 000 documentos y 256 MiB.
- Search no puede ver la pausa de publicación: la confirma quien opera.

## Qué no comprueban estas pruebas

- Un fallo solo de los resaltados: al parar Search falla antes la búsqueda.
- Resaltados de notas, versiones de documentos y la interfaz web.
- La composición del host ACL con OCR habilitado simultáneamente
  con Search. Este entorno es exclusivamente Search-only.
- OpenSearch: este entorno usa Elasticsearch.
- La calificación operativa completa (US-039): carga, volumen y despliegue.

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

| Pieza          | De dónde sale                                                                  |
| -------------- | ------------------------------------------------------------------------------ |
| Paperless      | Imagen oficial 3.2.1 con el `src/` de tu rama copiado encima, sobre PostgreSQL |
| ACL            | `PaperlessAcl/Dockerfile`, solo búsqueda (`Acl:Historical:Enabled=false`)      |
| Search Service | `Dockerfile` de `search-service`                                               |
| Valkey         | Solo TLS; el publicador puede únicamente `XADD` en el stream de indexación     |
| Keycloak       | Modo desarrollo; los dos clientes se crean con `search_iam_provision.py`       |

Tras cambiar código, `bash stack.sh up` vuelve a compilar lo necesario.

## Para infraestructura: scripts de arranque

El proyecto de compose se llama `paperless-search` (contenedores
`paperless-search-*`). No depende del usuario, la máquina ni la ruta donde se
clone.

| Script                                   | Qué hace                                                                                                                   |
| ---------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `docker/search-local/stack.sh`           | **Punto de entrada.** `up`, `smoke`, `ranking`, `routing PREFIX`, `rebuild`, `qualify`, `down`                             |
| `docker/search-local/generate-secrets.sh` | Genera CA, certificados, secretos y usuarios de Valkey. Lo ejecuta `stack.sh up` dentro de un contenedor; no se llama a mano |

Para integrarlo en un arranque único:

```bash
bash paperless-ngx/docker/search-local/stack.sh up
```

- Se puede llamar desde cualquier carpeta: el script entra en la suya.
- No pide datos, y devuelve un código distinto de 0 si algo falla.
- Repetirlo es seguro: conserva datos, secretos e índice.
- Requiere Docker con Compose v2, `bash`, `tar` y las carpetas hermanas
  `paperless-ngx`, `search-service` y `ocr-service`.
- Comprobado con clones limpios en Linux (Ubuntu en WSL con Docker Desktop) y en
  Windows con Git Bash. Falta probarlo en un servidor Linux real.
- En Linux, parte de `.local/` queda a nombre de `root`.

**No es un despliegue de producción.** Los secretos son legibles por cualquier
usuario de la máquina, Keycloak corre en modo desarrollo, Elasticsearch no tiene
seguridad y Paperless solo escucha en `127.0.0.1`. Para un servidor compartido
hay que resolver eso antes.

Otros scripts de arranque del equipo, que este stack no usa:

| Script                                                     | Para qué                                                         |
| ---------------------------------------------------------- | ---------------------------------------------------------------- |
| `paperless-ngx/scripts/docker/*.sh`                        | Stack principal de Paperless; ver `paperless-ngx/docker/README.md` |
| `ocr-service/docker/local-compose.sh`                      | Stack local de OCR (`sd6-ocr-local`); necesita sus archivos `.env` |
| `search-service/tools/start-search-dev.sh`                 | Solo motores de búsqueda: `elasticsearch`, `opensearch` o `both`  |

## Si algo falla

```bash
docker compose -f compose.yaml ps -a
docker compose -f compose.yaml logs search-api acl webserver search-broker
```
