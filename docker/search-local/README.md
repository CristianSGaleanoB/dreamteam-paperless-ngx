# Búsqueda integrada en local

Levanta en tu máquina el camino completo
**Paperless → Search ACL → Search Service → Elasticsearch**, con Keycloak.
Es solo para desarrollo local; no lo uses en un servidor.

## Antes de empezar

- Docker Desktop en marcha.
- Windows: usa **Git Bash** (en PowerShell, `bash` puede abrir WSL).
- Tres carpetas hermanas: `paperless-ngx`, `search-service` y `ocr-service`
  (la ACL necesita un archivo de este último para compilar).
- `paperless-ngx` y `search-service` en la rama
  `feature/us038-search-integration`.
- La primera vez necesita internet y descarga unos 8 GB de imágenes.
- Unos 4 GB de RAM libres para Docker.

## Arrancar, probar y parar

Desde `paperless-ngx/docker/search-local`:

| Paso     | Comando               | Qué esperar                                           |
| -------- | --------------------- | ----------------------------------------------------- |
| Arrancar | `bash stack.sh up`    | Termina mostrando la URL de Paperless                 |
| Probar   | `bash stack.sh smoke` | Solo líneas `PASS`; un `FAIL` detiene la prueba       |
| Parar    | `bash stack.sh down`  | Borra contenedores **y datos** (documentos incluidos) |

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

- Búsqueda por texto, por título y avanzada (`query`) a través del Search Service.
- Paperless aplica los permisos: en la lista y en la selección masiva cada
  usuario ve solo lo suyo.
- Fechas relativas, por ejemplo `created:today`.
- Un evento de borrado quita el resultado.
- Si Search Service está caído, la búsqueda responde **503**, nunca una lista
  vacía con 200.

## Qué no funciona todavía

- **No hay publicador automático** (US-047). `seed` es un sustituto manual solo
  para desarrollo: si cambias un documento, vuelve a ejecutarlo. No maneja
  versiones de documentos.
- El autocompletado, la búsqueda global y la similitud con IA siguen en el índice
  local de Paperless.
- Los resaltados (highlights) salen del índice local.
- "Documentos similares" (MORE_LIKE) usa el camino anterior (legacy).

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
