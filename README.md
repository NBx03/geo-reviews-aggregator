# Geo Reviews Aggregator

Сервис агрегации отзывов и рейтингов организаций с картографических площадок (**2ГИС**, **Google Карты**, **Яндекс Карты**).

## Архитектура

Проект построен по слоистой архитектуре с чётким разделением ответственности, готовой к подключению REST API (FastAPI) поверх сервисного слоя без переписывания бизнес-логики:

- **`providers/`** — резолвер коротких и канонических URL (`url_resolver.py`), контракт `BaseReviewProvider` (`base.py`), реализация 2ГИС (`twogis.py`) и заглушки для будущих провайдеров (`google.py`, `yandex.py`).
- **`repositories/`** — слой доступа к PostgreSQL 16 (async SQLAlchemy 2.0 + `asyncpg`): управление организациями/филиалами/источниками (`locations.py`), идемпотентный батчевый upsert отзывов (`reviews.py`) и журнал запусков (`sync_runs.py`).
- **`services/`** — оркестратор синхронизации `SyncService` (`sync_service.py`), расчёт взвешенного рейтинга (`rating.py`) и геовалидация расхождений координат между площадками (`geo.py`).
- **`cli.py`** — CLI-интерфейс на базе `typer` и `rich` для регистрации точек, запуска синхронизации, просмотра отзывов, истории и JSON-экспорта.

## Модель данных

Схема БД включает 5 таблиц (`alembic`):

1. `organizations` — организации.
2. `locations` — физические филиалы со сводным взвешенным рейтингом (`weighted_rating`), общим числом оценок/отзывов и `validation_warnings` (JSONB).
3. `location_sources` — привязка филиала к площадке (`2gis`, `google`, `yandex`), внешнему ID, координатам и статусу последнего синка.
4. `reviews` — отзывы пользователей с `author_meta`, `photos`, `official_reply`, `raw_payload` (JSONB) и уникальным ключом `(location_source_id, external_review_id)`. Повторная синхронизация использует PostgreSQL `ON CONFLICT DO UPDATE ... WHERE ... IS DISTINCT FROM` и возвращает точные счётчики `inserted` / `updated`, не перезаписывая неизменившиеся строки.
5. `sync_runs` — аудит-лог каждого запуска синхронизации по источнику.

Геовалидация вычисляет попарное расстояние по формуле Хаверсина между координатами разных площадок и формирует предупреждение `GEO_MISMATCH` при превышении порога `GEO_MISMATCH_THRESHOLD_METERS`. Взвешенный рейтинг вычисляется с точностью `Decimal` (`ROUND_HALF_UP`) пропорционально числу оценок (`ratings_count`).

## Быстрый старт

```bash
uv sync
cp .env.example .env
docker compose up -d
uv run alembic upgrade head
```

## Использование CLI (`reviews-agg`)

Добавить филиал по ссылкам с карт:

```bash
uv run reviews-agg add-location \
  --org "All week" \
  --name "Столовая" \
  --url "https://2gis.ru/novosibirsk/firm/70000001097251498/82.942606%2C55.010652/tab/reviews"
```

Список локаций:

```bash
uv run reviews-agg list-locations
```

Запуск синхронизации (`--mode delta|full`, опционально `--provider` и `--max-reviews`):

```bash
uv run reviews-agg sync <location_id>
uv run reviews-agg sync <location_id> --mode full --provider 2gis --max-reviews 100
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
