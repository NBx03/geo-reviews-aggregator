# Geo Reviews Aggregator

Сервис агрегации и аналитики отзывов, рейтингов и профильных метаданных организаций с картографических площадок (**2ГИС**, **Google Карты**, **Яндекс Карты**).

## Архитектура

Проект построен по слоистой архитектуре с чётким разделением ответственности, готовой к подключению REST API (FastAPI) поверх сервисного слоя без переписывания бизнес-логики:

- **`db/`** — async SQLAlchemy 2.0 модели, фабрика сессий и миграции Alembic для PostgreSQL 16.
- **`schemas/`** — строгие Pydantic v2 DTO для нормализованных отзывов, сводок, отчётов синхронизации (`LocationSyncReport`) и аналитических срезов (`LocationInsights`, `OrganizationSummary`).
- **`providers/`** — резолвер коротких и канонических URL (`url_resolver.py`), контракт `BaseReviewProvider` со стриминговым `iter_pages` (`base.py`), провайдер 2ГИС с `tenacity`-ретраями и сбором расширенных метаданных (`twogis.py`), провайдер Google Карт на Playwright + перехват `listugcposts` (`google.py`) и заглушка Яндекса (`yandex.py`).
- **`repositories/`** — слой доступа к PostgreSQL 16 (`asyncpg`): организации/филиалы/источники (`locations.py`), батчевый идемпотентный upsert, версионирование, мягкое удаление и аналитические выборки отзывов (`reviews.py`), append-only снимки (`snapshots.py`) и журнал запусков (`sync_runs.py`).
- **`services/`** — оркестратор синхронизации `SyncService` (`sync_service.py`), аналитический сервис `AnalyticsService` (`analytics_service.py`), расчёт взвешенного рейтинга (`rating.py`) и геовалидация координат между площадками (`geo.py`).
- **`cli.py`** — CLI-интерфейс на базе `typer` и `rich` для диагностики среды, регистрации точек, поиска филиалов, синхронизации, бизнес-аналитики и JSON-экспорта.

## Модель данных

Схема БД включает 7 таблиц (`alembic`):

1. `organizations` — организации (сети и отдельные компании).
2. `locations` — физические филиалы со сводным взвешенным рейтингом (`weighted_rating`), общим числом оценок/отзывов и `validation_warnings` (JSONB).
3. `location_sources` — привязка филиала к площадке (`2gis`, `google`, `yandex`), внешнему ID, координатам, гистограмме оценок (`rating_breakdown`), расширенным метаданным (`source_metadata`), статусу и чекпоинтам постраничной выгрузки (`backfill_offset`, `backfill_completed`).
4. `reviews` — отзывы пользователей с `author_meta`, `photos`, `official_reply`, `raw_payload` (JSONB), флагами мягкого удаления (`is_deleted_at_source`, `deleted_at_source_at`) и уникальным ключом `(location_source_id, external_review_id)`. Повторная синхронизация использует PostgreSQL `ON CONFLICT DO UPDATE ... WHERE ... IS DISTINCT FROM` и возвращает точные счётчики `inserted` / `updated`.
5. `sync_runs` — аудит-лог каждого запуска синхронизации по источнику (`pages_processed`, `deleted_count`, `stop_reason`, длительность и ошибки).
6. `source_snapshots` — append-only снимки состояния источника (рейтинг, число оценок/отзывов, гистограмма, средний чек, число тем) для отслеживания динамики.
7. `review_history` — аудит изменений текстов/оценок/официальных ответов, а также фактов удаления и восстановления отзывов на площадке (`UPDATED`, `DELETED_AT_SOURCE`, `RESTORED_AT_SOURCE`).

## Возможности 2ГИС и надёжность синхронизации

- **Публичные эндпоинты 2ГИС:** сбор отзывов, оценок без текста, гистограммы 1–5★, тем отзывов (`facts`), реакций (`emojis`) и AI-сводки.
- **Опциональный Places API 3.0 (`TWOGIS_CATALOG_API_KEY`):** получение среднего чека, графика работы, рубрик, числа филиалов в сети и автопоиск других филиалов организации (`discover-branches`).
- **Постраничная выгрузка с чекпоинтами и лимитом времени:** для стриминговых провайдеров каждая страница коммитится отдельно; при обрыве связи или срабатывании `--time-budget` синхронизация завершается со статусом `partial`, а следующий запуск продолжает с сохранённого `backfill_offset`.
- **Ретраи и мягкое удаление:** транзиентные сетевые ошибки и ответы `429`/`5xx` обрабатываются через `tenacity`; при полностью завершённом проходе `--mode full` исчезнувшие на площадке отзывы помечаются `is_deleted_at_source=True` без потери истории.

Геовалидация вычисляет попарное расстояние по формуле Хаверсина между координатами разных площадок и формирует предупреждение `GEO_MISMATCH` при превышении порога `GEO_MISMATCH_THRESHOLD_METERS`. Взвешенный рейтинг вычисляется с точностью `Decimal` (`ROUND_HALF_UP`) пропорционально числу оценок (`ratings_count`).

## Быстрый старт

```bash
uv sync
cp .env.example .env
docker compose up -d
uv run alembic upgrade head
```

## Использование CLI (`reviews-agg`)

Проверка окружения, подключения к БД, ревизии Alembic, конфигурации и доступности API 2ГИС:

```bash
uv run reviews-agg doctor
```

Добавить филиал по ссылкам с карт:

```bash
uv run reviews-agg add-location \
  --org "All week" \
  --name "Столовая" \
  --url "https://2gis.ru/novosibirsk/firm/70000001097251498/82.942606%2C55.010652/tab/reviews"
```

Поиск других филиалов той же сети в 2ГИС (и опциональное добавление в БД):

```bash
uv run reviews-agg discover-branches <location_id_or_2gis_url> --limit 20
uv run reviews-agg discover-branches <location_id_or_2gis_url> --limit 20 --add
```

Список локаций:

```bash
uv run reviews-agg list-locations
```

Запуск синхронизации (`--mode delta|full`, опционально `--provider`, `--max-reviews` и `--time-budget`):

```bash
uv run reviews-agg sync <location_id>
uv run reviews-agg sync <location_id> --mode full --provider 2gis --max-reviews 100 --time-budget 30
```

Бизнес-аналитика по филиалу (профиль, дельта к прошлому снимку, гистограмма 1–5★, темы, неотвеченный негатив 1–3★, статус чекпоинтов и история правок):

```bash
uv run reviews-agg insights <location_id>
uv run reviews-agg insights <location_id> --attention-limit 5 --history-limit 10 --json
```

Сводное сравнение всех филиалов сети (по имени организации или UUID):

```bash
uv run reviews-agg org-summary "Суши Восток"
uv run reviews-agg org-summary "Суши Восток" --json
```

Просмотр сводки и отзывов:

```bash
uv run reviews-agg show <location_id> --limit 10
uv run reviews-agg show <location_id> --provider 2gis --min-rating 4 --has-reply
```

История запусков синхронизации:

```bash
uv run reviews-agg history <location_id> --limit 10
```

Экспорт нормализованных данных в JSON:

```bash
uv run reviews-agg export <location_id> --limit 100
uv run reviews-agg export <location_id> --output export.json
```

## Тесты и линтер

```bash
uv run ruff check .
uv run pytest -v
```
