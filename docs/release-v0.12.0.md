# ZergsTraidingView — v0.12.0

Менеджер исторических данных (12.1–12.7). Владелец согласовал закрепление
v0.12.0 2027-01-01. Код соответствует проверенному коммиту 918c647;
изменения при закреплении ограничены документацией.

## Результаты автоматической проверки

- Backend: 458 тестов в полном повторном прогоне + 1 отдельный интеграционный тест, 11 пропущено, 138 подтестов.
- Frontend: 46 тестов, сборка успешна.
- Replay: 731 день, 1 052 640 синтетических минутных свечей; 48,19 МиБ упакованной истории.
- ZIP: перенос 731 дневного блока; повторное открытие; закрепление; совпадение хешей на тестовых каталогах.
- Replay/Backtest parity на синтетических данных MOEX/Bybit: PASS.

Результаты финальной локальной проверки реальных источников, PostgreSQL/Docker,
браузера и Windows отдельно не предоставлены. Эти проверки не отмечаются как PASS;
приведённый ниже чек-лист остаётся доступным для выполнения.

## Что входит в версию

- Постоянный Parquet-архив 1m для MOEX и Bybit, версионирование по SHA-256,
  PostgreSQL-каталог отдельно от временного кеша.
- Дозагрузка, явное обновление, возобновление и отмена фоновых заданий.
- Контроль качества и подтверждённые оператором версии календарей;
  неизвестные интервалы не считаются закрытыми и не заполняются свечами.
- Менеджер архива, просмотр качества, удаление незакреплённых версий,
  неизменяемые наборы Offline для графика, автоматического/ручного Replay,
  Backtest и оптимизации; до 24 календарных месяцев с прогревом.
- ZIP экспорт и импорт набора с манифестом, календарями, оригинальными
  файлами и проверкой физической и логической целостности, без перезаписи.
- Финальные тесты 731 дневного блока, переносимости, повторного открытия,
  месячной агрегации, закрепления, границ периода и PostgreSQL.

[Архитектура и ограничения 12.1–12.7](architecture/market-data-v0.12.0.md).

## 1. Автоматическая регрессия

Из корня репозитория в Linux/WSL2 (Docker Desktop должен использовать Linux
containers на Windows). Не запускать одновременно с действующими Replay
или долгими Backtest. Backend-тесты используют Linux-файловые блокировки,
поэтому для них на Windows нужен WSL2 либо Linux CI, не нативный Python.

```bash
git switch develop/v0.12.0
git pull --ff-only origin develop/v0.12.0
git status
(cd backend && uv run --locked --with backtesting==0.6.6 pytest -q)
(cd frontend && npm ci && npm test && npm run build)
(cd backend && uv run --locked python -m benchmarks.replay_long_history)
(cd backend && uv run --locked python -m benchmarks.replay_strategy_parity)
```

Двухлетний тест архива использует 731 небольшой уникальный Parquet-блок
(1462 наблюдения) в отдельном временном каталоге; фактическое количество
минут непрерывного потока проверяется отдельным Replay benchmark (731 день,
1 052 640 минут, без сети). Это не измерение длительности скачивания
реальной истории за два года. Архивный тест также проверяет 24 месячных
свечи, полный ZIP, повторное открытие и запрет удаления закреплённого блока.
Тест PostgreSQL запускается в CI с WORKBENCH_TEST_POSTGRES=1 и отдельной
мигрированной тестовой БД, не используйте production/рабочую БД для CI.

## 2. Docker и обе биржи

Проверьте существующий .env (при первом запуске — скопировать .env.example),
при необходимости доверенные CA для бирж. Не отключать TLS. Не выполнять
`docker compose down -v`: это удалит постоянные данные.

```bash
docker compose up -d --build
docker compose ps
docker compose exec -T backend uv run --no-sync alembic current
docker compose exec -T backend uv run --no-sync python -m app.market_data.archive_smoke
docker compose exec -T backend uv run --no-sync python -m app.market_data.release_acceptance prepare --exchange both --date 2025-12-01
```

Ожидаем миграцию 0006_archive_datasets (head). Prepare обновляет один
реальный день MOEX/SBER и Bybit/BTCUSDT, проверяет повторную дозагрузку,
качество, выбранный Offline dataset, график, повторный Backtest, оптимизацию,
Replay parity и ZIP round-trip. Оставляет архивные блоки, наборы,
диагностику, стратегии и отчёты, удаляет временные Replay. После всех
проверок сохраняет /tmp/zergs-v012-receipt.json внутри backend.
Не удаляет существующие пользовательские наборы.

Если сеть недоступна, `--archived-only` позволяет проверить ранее
загруженную историю, но не заменяет проверку реального refresh обеих бирж.
При повторе prepare после успеха укажите новый абсолютный путь
`--receipt /tmp/zergs-v012-receipt-2.json` и тот же путь в verify.
Не удаляйте рабочие данные. При сбое отдельного сервиса диагностируйте
и повторите, не игнорируя ошибку.

## 3. Сохранность при перезапуске

Сначала завершите все активные пользовательские задания. Restart
backend/PostgreSQL прерывает активные Replay и может прервать расчёты.
Скачайте receipt на хост для сохранения результатов (необязательно,
но полезно для протокола). Не пересоздавайте контейнер backend между
prepare и verify: штатный restart сохраняет его временный файл.

```bash
docker compose cp backend:/tmp/zergs-v012-receipt.json ./v012-acceptance-receipt.json
docker compose restart postgres backend
docker compose exec -T backend uv run --no-sync python -m app.market_data.release_acceptance verify
```

Verify ждёт готовности API, читает точные ID из receipt, пересчитывает
SHA-256 манифеста набора, свечей, ZIP-манифеста, сохранённых Backtest
и оптимизации. Ни loading jobs, ни стратегии не создаются; провайдеры
для чтения Offline не нужны. При ошибке идентичности приёмка не пройдена.
Сохранённый receipt — локальный протокол, не коммитить в Git.
При смене контейнера receipt можно вернуть через docker compose cp.

## 4. Регрессия SDK/Replay

Хостовые smoke-модули из backend/benchmarks (они не копируются в backend
Docker image). Используйте фактический BACKEND_PORT; по умолчанию 8005.
Последовательно, не параллельно с другим Python Replay.

```bash
(cd backend && uv run --locked python -m benchmarks.replay_visual_api_smoke --kind both --exchange both --date 2025-12-01)
(cd backend && uv run --locked python -m benchmarks.replay_visual_api_smoke --kind both --exchange both --date 2025-12-01 --offline)
docker compose exec -T python-controller python -m benchmarks.isolated_strategy_smoke --broker
docker ps -a --filter label=zergs.strategy.sandbox=1
```

Ожидаем четыре комбинации Visual/Python × MOEX/Bybit для обычного режима
и те же четыре для Offline; одинаковую экономику Replay и Backtest,
смену TF, диагностику и reset. Offline использует один архивный день,
поэтому прогрев равен 0; обычный smoke сохраняет 1 день прогрева.
После изолированного smoke список sandbox-контейнеров должен быть пустым.

Полная расширенная регрессия проектов uv и оптимизации (при необходимости
для release/после обновления среды):

```bash
docker compose exec -T backend uv run --no-sync python -m app.strategies.acceptance --exchange moex --date 2025-12-01 --replay --repeat
docker compose exec -T backend uv run --no-sync python -m app.strategies.acceptance --exchange bybit --date 2025-12-01 --replay --repeat
```

## 5. Windows/Docker Desktop

Проверка на отдельной установке остаётся ручной: Docker Desktop, WSL2,
Linux containers, свободные порты 5173/8005. Для новой установки в
PowerShell из клона репозитория:

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
docker compose config --quiet
docker compose up -d --build
docker compose ps
docker compose exec -T backend uv run --no-sync alembic current
docker compose exec -T backend uv run --no-sync python -m app.market_data.archive_smoke
```

Открыть http://localhost:5173. Если нужен smoke prepare/verify, команды
docker compose из разделов 2–3 также работают в PowerShell.
Для хостового API smoke можно выполнить из backend команду uv run без
bash-скобок. Для полной backend-регрессии использовать WSL2 с Linux
инструментами, не запускать фреймворк из нативного Windows без Docker.
При ошибке подключения брокера проверьте, что Docker Desktop работает в
режиме Linux containers и стандартный unix socket доступен контейнерам.

## 6. Ручная приёмка

- MOEX и Bybit: скачать день через «Исторические данные», повторить
  дозагрузку, проверить отчёт качества, календарь и объём архива.
- «Наборы Offline»: создать набор, экспорт ZIP, импорт на второй
  установке, сверить полный ID. Повторный импорт не создаёт дубликатов.
- В Offline запустить Replay, Play/Pause/Step, сменить 1m/5m/1h/1d и
  добавить Ichimoku; движение времени и обновление свечей синхронны.
  Торговые паузы не генерируют свечи. Сменить TF без сброса стратегии.
- В ручном Replay проверить Long/Short, SL/TP, ордера/сделки.
  Ввести сценарную биржевую спецификацию вручную в Offline.
- Запустить Backtest/оптимизацию на том же наборе; выбрать период
  и прогрев внутри границ. За границей — явная ошибка, не сеть.
- Проверить выход из Offline и обычное поведение приложения.
- Проверить календарь, двойной клик, закрытие календаря и выбор года,
  границу 24 месяцев, сохранность пользовательских проектов.
- По возможности сравнить ZIP перенос Linux → Windows и обратно.

## 7. Ограничения, критерий закрепления

30s не строится из 1m; архив не восстанавливает тики/стакан, Funding,
историческую спецификацию биржи. Частичная свечная сетка не означает
полное покрытие; закрытые дни MOEX требуют подтверждённого расписания.
ZIP до 512 МиБ, только доверенные источники; SHA-256 не подпись.
Нет автоматической очистки закреплённых наборов и осиротевших файлов.
Стратегии не размещают реальные ордера. Публичный многопользовательский
доступ не является целью релиза.

Решение владельца о закреплении версии получено. Локальная приёмка и проверка
Windows могут быть выполнены отдельно; отсутствие их протокола не означает PASS.
