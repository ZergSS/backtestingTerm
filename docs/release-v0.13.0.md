# ZergsTraidingView — v0.13.0

Кандидат на закрепление: расширенные исследования (13.1–13.8).
**Merge в main и тег v0.13.0 — только после подтверждения владельцем.**

## Что входит в релиз

- Явный расширенный бюджет (до 10 000 испытаний Python, лимит свечей ×
  испытаний и времени), прогресс, checkpoint, pause/resume/cancel.
- Ограниченный параллелизм независимых sandbox (1–8; по умолчанию 2;
  каждый контейнер с установленными лимитами). TPE Optuna 4.6.0,
  фиксированный seed и ширина wave; результаты не зависят от порядка
  завершения контейнеров. Смена **запрошенной** ширины TPE может изменить
  последовательность поиска.
- Типизированные оси Python, TF, исполнения; Pareto, IS/OOS,
  Walk-Forward, независимый OOS, полные CSV/XLSX отчёты.
- Сохранение из старой ревизии без перезаписи, история TF/параметров,
  статические подсказки, текущие спецификации и ручной override,
  оценка прогрева, повторные попытки загрузки архива.
- Совместимость с предыдущими стратегиями, сохранёнными отчётами,
  проектами uv и Offline dataset.

[Архитектура и ограничения 13.1–13.8](architecture/strategy-research-v0.13.0.md).

## 1. Автоматическая регрессия

Из корня репозитория в Linux/WSL2:

```bash
git switch develop/v0.13.0
git pull --ff-only origin develop/v0.13.0
git status
(cd backend && uv run --locked --with backtesting==0.6.6 pytest -q)
(cd frontend && npm ci && npm test && npm run build)
```

В CI PostgreSQL-тесты запускаются в отдельной мигрированной тестовой БД.
Не включать WORKBENCH_TEST_POSTGRES для рабочей БД. Frontend-тесты и сборка
проверяются на Linux/Windows, отдельный Docker smoke — на Linux.
Тест новой приёмки использует синтетические свечи, реальный API/SQLite и
подмену Docker-исполнителя; не засчитывать его за реальный Docker load test.

## 2. Docker и обе биржи

Перед началом завершить пользовательские Replay и фоновые задания.
Проверить существующий .env. При первом запуске скопировать .env.example
в .env, настроить CA при необходимости. Проверку TLS не отключать.
Не выполнять `docker compose down -v`: это уничтожит сохранённые данные.

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps
docker compose exec -T backend uv run --no-sync alembic current
curl -fsS http://localhost:8005/api/ready
curl -fsS http://localhost:8005/api/strategies/capabilities
```

Ожидаем `0007_research_checkpoints (head)`, ready, python_enabled=true,
python_parallel_limit >= 2. Если выбран другой порт, заменить 8005.
Не повышать STRATEGY_MAX_PARALLEL без проверки RAM/CPU.

Полная функциональная проверка платформы (SDK, Backtesting.py, visual,
uv/pytest/ZIP, последовательный/параллельный Grid, TPE, IS/OOS/WF,
CSV/XLSX, версии и Replay). Может занять много времени из-за сборки
изолированных образов и запуска большого количества sandbox:

```bash
docker compose exec -T backend uv run --no-sync python -m app.strategies.acceptance --exchange moex --date 2025-12-01 --repeat --parallel-workers 2 --native-optimize --tpe-optimize --research-optimize --save-candidate --replay
docker compose exec -T backend uv run --no-sync python -m app.strategies.acceptance --exchange bybit --date 2025-12-01 --repeat --parallel-workers 2 --native-optimize --tpe-optimize --research-optimize --save-candidate --replay
```

Для каждого напечатанного имени acceptance-проекта проверить восстановление ZIP:

```bash
docker compose exec -T python-projects python /opt/project-manager/project_archive_acceptance.py ИМЯ_ПРОЕКТА
```

Проверить изоляцию и корректное освобождение ресурсов:

```bash
docker compose exec -T python-controller python -m benchmarks.isolated_strategy_smoke --broker
docker ps -a --filter label=zergs.strategy.sandbox=1
```

Ожидается пустой список контейнеров после завершения всех sandbox.
Существующие стратегии и результаты не удаляются.

## 3. Нагрузочный тест с восстановлением

40 испытаний (старый лимит 32 превышен) на каждую серию, 2 workers,
TPE + Pareto, 256 возможных комбинаций, фиксированный seed, SBER/BTCUSDT
на историческом дне, один день прогрева. Два задания на биржу:
контрольное и прерываемое. Для 2 бирж — 160 завершённых испытаний плюс
точные Backtest победителей. Увеличить `--trials 130` для более длинного
теста (до 256; не менее четырёх waves на выбранное число workers), или проверить сначала `--exchange bybit --trials 16`.
Не запускать параллельно с пользовательскими исследованиями.
Предел времени по умолчанию 1800 секунд на операцию; `--timeout 3600`
для медленной машины.

```bash
docker compose exec -T backend uv run --no-sync python -m app.strategies.release_acceptance prepare --exchange both --date 2025-12-01 --trials 40 --workers 2
```

Ожидаем завершённые контрольные серии, паузу второй серии каждого рынка
после непустого checkpoint и `PASS: prepare`. Если история поменялась
между попытками, сравнение отклоняется. Для строгого Offline сценария
передайте `--moex-dataset SHA256` и `--bybit-dataset SHA256`, каждый набор
должен включать соответствующий тикер, прогрев и торговый день.

Сохранить receipt на хосте, затем **явно** перезапустить сервисы:

```bash
docker compose cp backend:/tmp/zergs-v013-research-receipt.json ./v013-research-receipt.json
docker compose restart postgres backend
docker compose exec -T backend uv run --no-sync python -m app.strategies.release_acceptance verify
docker ps -a --filter label=zergs.strategy.sandbox=1
```

Restart прервёт другие активные задания — убедитесь, что они завершены.
Verify ждёт готовности API, сверяет сохранённый input SHA-256, контрольный
report SHA-256 и непустой checkpoint, делает resume, проверяет итог
40/40, уникальность и исходный порядок TPE, полный отчёт, Pareto,
CSV/XLSX, точный Backtest кандидата. Сравнение включает финансовые метрики.
Печатает active/wall time; скорость зависит от компьютера и Docker.
Проверка фактического restart является действием оператора, не
утверждением CLI. При сбое verify можно повторить с тем же receipt
(уже завершённая серия проверяется повторно, создаётся новый Backtest).
При новом prepare выбирайте другой абсолютный `--receipt` и тот же
путь для verify. Receipt и тестовые задания храните локально,
не коммитьте пользовательские данные. Не удалять рабочие тома.

## 4. Ручная приёмка интерфейса

В браузере открыть http://localhost:5173, выбрать свою EMA-RSI стратегию
или созданную приёмочную SDK-стратегию. Проверить:

- [ ] Выбор параметров Python, TF и сценарных осей; подсказки прогрева,
      возможность изменить вручную. История показывает фактические версии и TF.
- [ ] Optuna TPE, 2 workers, расширенный бюджет >32; прогресс, ETA,
      пауза, отображение checkpoint, возобновление без дублей, отмена.
- [ ] Pareto, тепловая карта (две оси), сравнение, CSV/XLSX, IS/OOS
      и Walk-Forward. OOS не влияет на отбор IS.
- [ ] Кандидат из v1 сохраняется поверх v2 как v3 с источником v1.
      v1/v2 не меняются; точный Backtest совпадает с кандидатом.
- [ ] Bybit ENAUSDT и MOEX SBER: получить текущую спецификацию, проверить
      шаг количества/цены и лот, применить явно, изменить вручную,
      увидеть отметку override. Смена тикера сбрасывает спецификацию.
      Текущие параметры не подтверждают исторические условия.
- [ ] Архив: временный сбой загрузки, возобновление с незавершённого дня,
      Offline dataset, отсутствие пропусков, подменённых искусственными свечами.
- [ ] SDK-проект uv: пакет, проверка, тест, подключение, Backtest,
      экспорт/импорт ZIP. Replay и торговый симулятор без регрессий.

Текущая спецификация также доступна по API:
```bash
curl -fsS 'http://localhost:8005/api/market/instrument-specification?exchange=bybit&market=linear&symbol=ENAUSDT'
curl -fsS 'http://localhost:8005/api/market/instrument-specification?exchange=moex&market=shares&symbol=SBER'
```

## 5. Windows

Docker Desktop с WSL2 в режиме Linux containers, Docker Compose v2.
Проверить `docker info --format '{{.OSType}}'` (ожидается linux).
На хосте Windows устанавливать Python, uv, Node или отдельный брокер
для запуска Compose не нужно. Нативный backend-тест выполняется
в WSL2/Linux, не в Windows Python (Linux файловые блокировки и Unix sockets).

PowerShell из корня репозитория (существующий .env не перезаписывать):

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose config --quiet
docker compose up -d --build
docker compose ps
curl.exe -fsS http://localhost:8005/api/ready
docker compose exec -T backend uv run --no-sync python -m app.strategies.release_acceptance prepare --exchange bybit --trials 16 --workers 2
docker compose cp backend:/tmp/zergs-v013-research-receipt.json ./v013-research-receipt.json
docker compose restart postgres backend
docker compose exec -T backend uv run --no-sync python -m app.strategies.release_acceptance verify
docker ps -a --filter label=zergs.strategy.sandbox=1
```

Проверить UI и VS Code Attach to Running Container (python-projects),
папку проекта из подсказки терминала, сохранность после restart.
Если реального Windows-компьютера нет, отметка Windows Desktop
остаётся «не проверено», а не «PASS».

## 6. Закрепление

Только после положительной локальной приёмки и зелёного CI:
проверить чистый рабочий каталог, итоговые логи/receipt, merge
develop/v0.13.0 в main, тег v0.13.0 на принятом коммите. Проверить,
что ветка и тег опубликованы. До этого v0.13.0 — release candidate.

Известные ограничения: текущая спецификация не является исторической
истиной, прогрев — оценка, TPE оптимизирует прошлую историю, OOS
не доказывает будущую устойчивость. Checkpoint применяется к
независимым платформенным Python In-Sample trials, но не на уровне
окон WF/IS-OOS или native Backtest.optimize. Реальные заявки не
отправляются; изоляция должна оставаться включённой.

## 7. Устойчивость Docker-брокера при пересборке

При нагрузочной приёмке владельца после пересборки наблюдалась ошибка
`Docker operation failed or timed out: image`. После пересборки SDK и
рестарта контроллера smoke прошёл. Точный первопричинный Docker exit/stderr
в первоначальном сообщении отсутствовал, поэтому причина не доказана.

Контроллер теперь закрепляет один immutable SDK image ID для обоих
брокеров и каждые 5 секунд проверяет тег и доступность этого ID.
Свежий атомарный статус на приватном томе учитывается в healthcheck,
capabilities и допуске к Python Backtest/оптимизации/Replay; при
отсутствии статуса или ошибке доступность отключается. Проверка не
занимает worker, не создаёт sandbox и не передаёт Docker socket backend.
Docker ошибки различают timeout, exit и отсутствующую команду;
сырой stderr не передаётся в API.

Если тег изменился при пересборке, контроллер не переключает image
в работающем исследовании. Завершите активные задания, затем при
необходимости пересоберите SDK и перезапустите контроллер:

```bash
docker compose build strategy-runner-image
docker compose restart python-controller
docker compose ps
curl -fsS http://localhost:8005/api/strategies/capabilities
docker compose exec -T python-controller python -m benchmarks.isolated_strategy_smoke --broker
```

Дождитесь `python_enabled: true`, `python_error: null`.
Если paused checkpoint был создан с другим SDK image ID, его нельзя
смешивать с новым образом: проверка identity отклоняет несовместимое
возобновление. Не удалять старые образы и тома, нужные для сохранённых
исследований. Старый standalone broker без настроенного
STRATEGY_BROKER_HEALTH_FILE сохраняет прежний режим совместимости.

### Зафиксированные результаты оператора (13.8)

Нагрузочный сценарий на реальном Docker с одинаковой историей 2025-12-01,
40 испытаний × 2 серии × 2 рынка, два workers. Рестарт PostgreSQL и backend
между prepare и verify, протокол сохранён как v013-research-receipt-3.json
на машине владельца. Результаты до доработки readiness:

| Рынок | Эталон, wall seconds | Активное время эталона | Активное время после resume | Checkpoints | Итог |
|---|---:|---:|---:|---:|---|
| MOEX/SBER | 12.081 | 11.613 | 12.173 | 10 не изменились | 40/40 PASS |
| Bybit/BTCUSDT | 14.139 | 13.904 | 14.516 | 10 не изменились | 40/40 PASS |

Отчёты, CSV/XLSX и точный Backtest совпали; sandbox-контейнеров не
осталось. Это не benchmark двухлетней истории. После доработки
readiness повторить проверку готовности и smoke; окончательная
ручная браузерная/Windows-приёмка и merge/tag остаются за владельцем.

## Дополнение: Replay и фактическая Delta

Replay: скорости 120× и 180× доступны в диалоге запуска и активном
симуляторе.

Delta — Ask − Bid по реальным сделкам с направлением агрессора.
Исторический источник — публичные ежедневные CSV.gz архивы Bybit
USDT Linear. Для каждой закрытой свечи рассчитываются объёмы Buy/Sell,
нулевое открытие, экстремумы внутрисвечной накопленной дельты и
закрытие = Buy − Sell. Свечи разных таймфреймов объединяются с переносом
экстремумов относительно накопления внутри целевой свечи.

В меню графика **Индикаторы → Delta**: колонки/свечи, отдельные цвета
положительного и отрицательного значений, компактный режим, диапазон
шкалы, цветовой фильтр по абсолютной величине, сигнал при новом
закрытом баре Replay, название/значения/маркеры, размещение в отдельной
панели или на графике с независимой шкалой. CVD и оценочная Delta
больше не предлагаются для создания. Старые неизменяемые стратегии с
`delta_estimate` / `cvd_estimate` читаются и воспроизводятся без изменения
их результатов, но не используются для нового индикатора.

Границы поддержки: до 7 завершённых UTC-дней за запрос; кеш 32 дня в
памяти процесса. Текущий день и рынки без поддерживаемого архива сделок
(MOEX, Bybit spot/inverse) не подменяются оценкой OHLCV. При несовпадении
объёма архивных сделок с объёмом рыночной свечи отображается пропуск;
отсутствие архива и ошибки загрузки показываются в интерфейсе. Длинные
свечи, выходящие за покрытый интервал, не рисуются частично. Поставщик
архива не гарантирует доступность каждого дня. Приближённые значения
никогда не используются в фактической Delta.

Это графический индикатор, включая Replay на покрытой истории; новый
источник сделок ещё не включён в неизменяемые наборы Backtest, стратегии
и оптимизацию. Для установки: `docker compose up -d --build`.

Replay Delta: закрытые интервалы запрашиваются порциями, начиная с
последнего доступного дня, с сохранением подтверждённых значений при
появлении новых свечей. Кеширование не блокируется загрузкой других
дней. Для пропуска выводится причина (ошибка архива или расхождение
объёмов); текущая незакрытая свеча не отображается.

Большие архивы Delta: параллельно до двух разных UTC-дней (повторные
запросы одного дня объединяются), отображение фаз подключения,
скачивания и разбора. Сохраняются точные 30-секундные агрегаты в
отдельном каталоге `HISTORY_CACHE_DIR/delta-v1` (до 256 дней, контрольная
сумма, атомарное обновление). После перезапуска Docker архивы повторно
не скачиваются при наличии корректного кеша. Лимиты одного файла:
1 GiB сжатых данных, 30 млн записей, 250 тыс. записей на 30-секундный
интервал; превышение сообщает ошибку, а не заменяется оценкой.
