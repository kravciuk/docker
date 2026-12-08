# postgis

PostgreSQL 18 + PostGIS 3.6 + TimescaleDB 2.x (Community Edition).

Образ собирается локально (`Dockerfile`) из `postgis/postgis:18-3.6` с пакетом
`timescaledb-2-postgresql-18` из репозитория Timescale. TimescaleDB загружается
через `shared_preload_libraries` (см. `command` в `docker-compose.yml`), но в базе
работает только после `CREATE EXTENSION`.

## Запуск / обновление образа

```bash
cd /www/docker/postgis
docker compose build --pull     # подтянуть свежий базовый образ и пакеты
docker compose up -d            # пересоздать контейнер (~10 сек простоя)
```

`docker compose pull` этот образ не обновляет — только `build --pull`.

## TimescaleDB

Включить в нужной базе:

```sql
CREATE EXTENSION IF NOT EXISTS timescaledb;
```

После обновления образа — обновить расширение в базах, где оно включено
(команда должна быть первой в сессии, поэтому `-X`):

```bash
docker exec postgis psql -U postgres -X -d <db> -c "ALTER EXTENSION timescaledb UPDATE;"
```

Дамп / восстановление базы с TimescaleDB:

```sql
-- в целевой базе до pg_restore:
CREATE EXTENSION IF NOT EXISTS timescaledb;
SELECT timescaledb_pre_restore();
-- ... pg_restore ...
SELECT timescaledb_post_restore();
```

## Обновление PostGIS в существующих базах

Обновление пакета в образе не меняет версию расширения в уже созданных базах —
её нужно поднять вручную в каждой базе.

1. Посмотреть, где версия отстаёт:

```bash
for db in $(docker exec postgis psql -U postgres -Atc \
  "select datname from pg_database where datallowconn"); do
  printf '%-20s ' "$db"
  docker exec postgis psql -U postgres -d "$db" -Atc \
    "select coalesce(string_agg(e.extname||' '||e.extversion||' -> '||a.default_version, ', '), '-')
       from pg_extension e join pg_available_extensions a on a.name = e.extname
      where e.extname like 'postgis%'"
done
```

2. Обновить одну базу (обновляет postgis, postgis_raster, postgis_topology,
   postgis_tiger_geocoder — всё, что в ней установлено):

```bash
docker exec postgis psql -U postgres -d <db> -c "SELECT postgis_extensions_upgrade();"
docker exec postgis psql -U postgres -d <db> -c "SELECT postgis_full_version();"
```

3. Обновить все базы с PostGIS разом (включая `template_postgis`, чтобы новые
   базы создавались с актуальной версией):

```bash
for db in $(docker exec postgis psql -U postgres -Atc \
  "select datname from pg_database where datallowconn"); do
  if [ "$(docker exec postgis psql -U postgres -d "$db" -Atc \
      "select 1 from pg_extension where extname='postgis'")" = "1" ]; then
    echo "== $db"
    docker exec postgis psql -U postgres -d "$db" -Atc "SELECT postgis_extensions_upgrade();"
  fi
done
```

Минорное обновление (3.6.3 → 3.6.4) быстрое и данные не трогает. Перед мажорным
(например, 3.x → 4.x) — сделать бэкап.

## Откат

Перед переходом на образ с TimescaleDB (2026-12-07) сделана копия данных
в volume `postgis_data_backup_20261207`. Откат:

```bash
cd /www/docker/postgis
docker compose down
docker run --rm -v postgis_data_backup_20261207:/from:ro -v postgis_postgis_data:/to \
  postgis/postgis:18-3.6 sh -c 'rm -rf /to/* && cp -a /from/. /to/'
# вернуть в docker-compose.yml image: postgis/postgis:18-3.6, убрать build/command
docker compose up -d
```

Когда откат больше не нужен: `docker volume rm postgis_data_backup_20261207` (~15 ГБ).
