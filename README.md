# Geo Reviews Aggregator

Сервис агрегации, поиска, бизнес-аналитики и экспорта отзывов, рейтингов и профильных метаданных организаций с картографических площадок (**2ГИС**, **Google Карты**, **Яндекс Карты**).

## Архитектура

Проект построен по слоистой архитектуре с чётким разделением ответственности между HTTP-транспортом, бизнес-логикой и доступом к БД:

- **`db/`** — async SQLAlchemy 2.0 модели, фабрика сессий (`async_sessionmaker`) и миграции Alembic для PostgreSQL 16 (включая `pg_trgm` GIN и составные B-tree индексы).
- **`schemas/`** — Pydantic v2 DTO: доменные модели (`domain.py`) и API-контракты с OpenAPI-примерами (`api.py`).
- **`providers/`** — резолвер коротких и канонических URL (`url_resolver.py`), контракт `BaseReviewProvider` со стриминговым `iter_pages` и курсорами (`base.py`), провайдер 2ГИС с `tenacity`-ретраями (`twogis.py`), провайдер Google Карт (`google.py`) и провайдер Яндекс Карт (`yandex.py`).
- **`repositories/`** — слой доступа к PostgreSQL (`asyncpg`): организации/филиалы/источники (`locations.py`), батчевый идемпотентный upsert, версионирование и мягкое удаление (`reviews.py`), append-only снимки (`snapshots.py`) и журнал запусков (`sync_runs.py`).
- **`services/`** — оркестратор синхронизации (`sync_service.py`), универсальный движок фильтрации, булева DSL и потокового экспорта (`query_service.py`), бизнес-аналитика и конструктор сводных таблиц (`analytics_service.py`), расчёт взвешенного рейтинга (`rating.py`) и геовалидация (`geo.py`).
- **`api/`** — продакшн FastAPI-приложение (`app.py`, `dependencies.py`, `sync_guard.py`) и модульные роутеры (`health.py`, `reviews.py`, `locations.py`, `sync.py`, `analytics.py`) без бизнес-логики внутри роутеров.
- **`cli.py`** — Typer CLI (`reviews-agg`) с Rich-выводом и командой запуска HTTP-сервера `serve`.

## Модель данных

Схема БД включает 7 таблиц (`alembic`):

1. `organizations` — организации (сети и отдельные компании).
2. `locations` — физические филиалы со сводным взвешенным рейтингом (`weighted_rating`), числом оценок/отзывов и `validation_warnings` (JSONB).
3. `location_sources` — привязка филиала к площадке (`2gis`, `google`, `yandex`), внешнему ID, координатам, гистограмме оценок (`rating_breakdown`), метаданным (`source_metadata`) и чекпоинтам пагинации (`backfill_offset`, `backfill_cursor`, `backfill_completed`).
4. `reviews` — отзывы пользователей с `author_meta`, `photos`, `official_reply`, `raw_payload` (JSONB), флагами мягкого удаления (`is_deleted_at_source`, `deleted_at_source_at`), уникальным ключом `(location_source_id, external_review_id)` и индексами `pg_trgm` GIN (`ix_reviews_text_trgm`) + составными B-tree (`ix_reviews_source_deleted_rating_pub`, `ix_reviews_deleted_pub`) для быстрого поиска.
5. `sync_runs` — аудит-лог каждого запуска синхронизации (`pages_processed`, `deleted_count`, `stop_reason`, длительность и ошибки).
6. `source_snapshots` — append-only снимки состояния источника для отслеживания динамики рейтинга и среднего чека.
7. `review_history` — аудит изменений оценок, текстов, официальных ответов и удалений (`UPDATED`, `DELETED_AT_SOURCE`, `RESTORED_AT_SOURCE`).

## Провайдеры площадок

### 2ГИС (`twogis.py`)
- Публичные эндпоинты 2ГИС: сбор отзывов (`sort_by=date_edited`), оценок без текста, гистограммы 1–5★, тем отзывов (`facts`), реакций (`emojis`) и AI-сводки.
- Опциональный Places API 3.0 (`TWOGIS_CATALOG_API_KEY`): средний чек, график работы, рубрики, число филиалов и автопоиск филиалов сети (`discover-branches`).
- Постраничный стриминг с чекпоинтами `backfill_offset`, ретраями `tenacity` (`429`/`5xx`) и мягким удалением только при полном успешном проходе.

### Google Карты (`google.py`)
- Точная 64-битная канонизация `ftid` (`0x...:0x...`) в `cid` через `int(part2, 16)` и извлечение координат пина `!3d!4d`.
- Гибридный парсинг: метаданные карточки и гистограмма 1–5★ из `GET /maps/preview/place`, отзывы и Guided Dining (`Еда`/`Сервис`/`Атмосфера`, вилка чека, тип посещения, автопереводы, фото `grass-cs`) из `POST /maps/_/MapsWizUi/data/batchexecute?rpcids=qv9Egd` при DOM-скролле с чекпоинтом `backfill_cursor`.
- Защита истории при Limited View: провайдер детектирует анонимный лимит выдачи, не вызывает `mark_missing_reviews_deleted` и фиксирует статус `partial`. Для полной выгрузки используется системный Chrome/Edge через `reviews-agg auth google`.

### Яндекс Карты (`yandex.py`)
- Поддержка доменов `yandex.ru/com/kz/by`, `maps.yandex.*`, путей `/org/<slug>/<oid>/`, query-параметров `poi[uri]=ymapsbm1://org?oid=...`, инверсии `?ll=lon,lat` и раскрытия коротких ссылок `yandex.ru/maps/-/...` / `ya.cc/...` с Playwright-fallback при `403`.
- Persistent-профиль `.playwright_profile/yandex` с `DEFAULT_USER_AGENT`, парсинг `<script class="state-view">` (`aspects` → `facts`, `average_bill2`, `chain`), перехват `fetchReviews` и replay страниц с DJB2-XOR подписью `s=` (`quote_via=quote`), автоматической ротацией `csrfToken` и командой прогрева/капчи `reviews-agg auth yandex`.
- Защита `delta`-режима от закреплённых отзывов (`pinned`) и мульти-сортировка (`by_time` + `by_rating_asc` + `by_rating_desc`) в `--mode full` при потолке 600 отзывов на сортировку (`SOURCE_OFFSET_LIMIT` без ложного мягкого удаления).

Геовалидация вычисляет расстояние по формуле Хаверсина между координатами площадок и фиксирует `GEO_MISMATCH` при превышении `GEO_MISMATCH_THRESHOLD_METERS`. Взвешенный рейтинг вычисляется с точностью `Decimal` (`ROUND_HALF_UP`).

## Быстрый старт

```bash
uv sync
cp .env.example .env
docker compose up -d
uv run alembic upgrade head
```

## REST API (FastAPI)

Запуск сервера (по умолчанию `127.0.0.1:8000`):

```bash
uv run reviews-agg serve --host 127.0.0.1 --port 8000
uv run reviews-agg serve --reload
```

Интерактивная документация:
- Swagger UI: `http://127.0.0.1:8000/docs`
- ReDoc: `http://127.0.0.1:8000/redoc`
- OpenAPI Schema: `http://127.0.0.1:8000/openapi.json`

### Группы эндпоинтов (26 операций)

| Тег | Эндпоинты | Назначение |
|---|---|---|
| **Health** | `GET /health`, `GET /api/v1/health/doctor` | Проверка БД, ревизии Alembic и диагностика провайдеров без утечки секретов |
| **Reviews** | `GET /api/v1/reviews`, `POST /api/v1/reviews/search`, `GET /api/v1/reviews/export`, `GET /api/v1/reviews/{review_id}` | Универсальная фильтрация + срез-агрегации, рекурсивный булев DSL (`AND`/`OR`/`NOT`), потоковый экспорт (`csv`/`jsonl`/`xlsx`/`json`), карточка с историей |
| **Analytics** | `GET /api/v1/locations/{id}/insights`, `GET /api/v1/analytics/trends`, `GET /api/v1/analytics/benchmark`, `GET /api/v1/analytics/rating-changes`, `GET /api/v1/analytics/attention`, `GET /api/v1/analytics/keywords`, `POST /api/v1/analytics/pivot` | Полный инсайт локации, тренды по дням/неделям/месяцам, бенчмарк площадок и филиалов, аудит смены оценок, очередь негатива, тональность ключевых слов, конструктор сводных таблиц |
| **Organizations & Locations** | `GET /api/v1/organizations`, `GET /api/v1/organizations/{id}/summary`, `POST /api/v1/organizations/discover-branches`, `GET/POST /api/v1/locations`, `GET/DELETE /api/v1/locations/{id}`, `POST /api/v1/locations/{id}/sources` | Управление сетями и филиалами, автопоиск филиалов в 2ГИС, привязка источников с пересчётом `GEO_MISMATCH` |
| **Sync** | `POST /api/v1/locations/{id}/sync`, `POST /api/v1/organizations/{id}/sync`, `GET /api/v1/sync-tasks/{task_id}`, `GET /api/v1/sync-runs`, `GET /api/v1/sync-runs/{run_id}` | Синхронный и фоновый запуск (`202 Accepted`), защита от гонок (`409 Conflict`), журнал запусков |

### Примеры `curl`

Универсальный фильтр отзывов (2ГИС оценка 3 или Google с подоценкой за Сервис <= 3 и ответом дольше 48 часов):

```bash
curl "http://127.0.0.1:8000/api/v1/reviews?provider=2gis&rating=3"
curl "http://127.0.0.1:8000/api/v1/reviews?provider=google&sub_rating_aspect=%D0%A1%D0%B5%D1%80%D0%B2%D0%B8%D1%81&max_sub_rating=3&days_of_week=6,7"
```

Сложный булев DSL (`AND/OR/NOT`):

```bash
curl -X POST "http://127.0.0.1:8000/api/v1/reviews/search" \
  -H "Content-Type: application/json" \
  -d '{
    "filter": {
      "operator": "or",
      "groups": [
        {
          "operator": "and",
          "conditions": [
            {"field": "provider", "op": "eq", "value": "2gis"},
            {"field": "rating", "op": "lte", "value": 2},
            {"field": "has_reply", "op": "eq", "value": false}
          ]
        },
        {
          "operator": "and",
          "conditions": [
            {"field": "provider", "op": "eq", "value": "yandex"},
            {"field": "has_photos", "op": "eq", "value": true},
            {"field": "text", "op": "contains", "value": "доставк"}
          ]
        }
      ]
    },
    "limit": 20
  }'
```

Универсальный конструктор сводных таблиц (`pivot`):

```bash
curl -X POST "http://127.0.0.1:8000/api/v1/analytics/pivot" \
  -H "Content-Type: application/json" \
  -d '{
    "group_by": ["provider", "has_photos"],
    "sort_by": "reviews_count",
    "sort_order": "desc"
  }'
```

Потоковый экспорт (`csv` с UTF-8 BOM и formula-injection guard, `jsonl` NDJSON или `xlsx`):

```bash
curl -OJ "http://127.0.0.1:8000/api/v1/reviews/export?provider=yandex&format=jsonl&limit=500"
curl -OJ "http://127.0.0.1:8000/api/v1/reviews/export?provider=2gis&format=csv"
curl -OJ "http://127.0.0.1:8000/api/v1/reviews/export?format=xlsx"
```

### Производительность, безопасность и защита от гонок
- **Индексы `pg_trgm` и B-tree:** миграция `add_review_search_indexes` включает расширение `pg_trgm` и индекс `ix_reviews_text_trgm` для быстрого `ILIKE '%...%'` на больших таблицах, а также составные индексы по `(location_source_id, is_deleted_at_source, rating, published_at DESC)` и `(is_deleted_at_source, published_at DESC)`.
- **Защита от конкурентных `/sync` (`409 Conflict`):** `SyncConcurrencyGuard` блокирует одновременный запуск синхронизации для одной локации или одного persistent-профиля Playwright (`google`/`yandex`) и возвращает `409 Conflict` с `error_code: "SYNC_IN_PROGRESS"` и `active_task_id`.
- **Опциональная защита `X-API-Key` и CORS:** при задании `API_KEY` в `.env` все маршруты `/api/v1/*` проверяют заголовок `X-API-Key` через `secrets.compare_digest` (при несовпадении возвращается `401 Unauthorized`), оставляя `/health`, `/docs`, `/redoc` и `/openapi.json` открытыми. Список разрешённых origin задаётся через `API_CORS_ORIGINS`.
- **Безопасность выгрузок:** CSV/XLSX экспорты экранируют ячейки, начинающиеся с `=`, `+`, `-`, `@` (formula injection guard), а потоковые `csv` и `jsonl` читают БД батчами по `500` строк в `O(1)` по памяти через `StreamingResponse`.

## Использование CLI (`reviews-agg`)

```bash
uv run reviews-agg doctor
uv run reviews-agg auth google
uv run reviews-agg auth yandex

uv run reviews-agg add-location \
  --org "All week" \
  --name "Столовая" \
  --url "https://2gis.ru/novosibirsk/firm/70000001097251498/82.942606%2C55.010652/tab/reviews"

uv run reviews-agg add-source <location_id> --url "https://yandex.ru/maps/org/1234567890/"
uv run reviews-agg discover-branches <location_id_or_2gis_url> --limit 20 --add
uv run reviews-agg list-locations

uv run reviews-agg sync <location_id> --mode delta
uv run reviews-agg sync-org "Суши Восток" --only-unsynced --max-reviews 50
uv run reviews-agg insights <location_id>
uv run reviews-agg org-summary "Суши Восток"
uv run reviews-agg show <location_id> --provider 2gis --min-rating 4 --has-reply
uv run reviews-agg history <location_id> --limit 10
uv run reviews-agg export <location_id> --output export.json
uv run reviews-agg serve --host 127.0.0.1 --port 8000
```

## Тесты и линтер

```bash
uv run ruff check .
uv run pytest -v
```
