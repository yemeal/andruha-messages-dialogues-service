# Kafka в Messages

Сервис использует два отдельных процесса рядом с HTTP-ролью. Consumer принимает отправки и квитанции из Kafka. Publisher публикует события, которые Messages сохранил в Cassandra в очереди outbox.

## Подготовка брокера и Cassandra

До запуска примените миграции через V008 включительно. Устанавливайте актуальную схему при создании нового локального стенда. Подключение Cassandra и запуск CLI описаны в [руководстве по миграциям](database-interactions.md#миграции).

Создайте топики заранее и выдайте учётным записям необходимые права.

| Топик | Доступ |
| --- | --- |
| `messaging.commands.v1` | WebSocket Gateway пишет. Consumer Messages читает топик и работает в своей consumer group. |
| `messaging.events.v1` | Publisher Messages пишет. WebSocket Dispatcher читает. Consumer Messages получает право записи при включении немедленной публикации. |
| `messaging.commands.v1.dlq` | Consumer Messages пишет. Чтение ограничено операторами, поскольку запись может содержать исходное тело команды. |

При лимите команд 1 МиБ предусмотрите для DLQ 2 МиБ. Исходная запись может быть сохранена внутри конверта в Base64.

Для общего брокера используйте `KAFKA_BOOTSTRAP_SERVERS`, `KAFKA_SASL_USERNAME` и `KAFKA_SASL_PASSWORD`. Оба процесса подключаются по `SASL_SSL`. `KAFKA_SASL_MECHANISM` по умолчанию использует `SCRAM-SHA-512`. Для частного CA передайте его файл в `KAFKA_SSL_CA_FILE`. Consumer использует группу `andruha-messages-commands-v1`, имя которой задаётся через `KAFKA_COMMAND_GROUP_ID`.

## Локальный запуск

В общем стеке профиль `messaging-realtime` запускает `messages-outbox-publisher`, `messages-kafka-consumer` и отдельную роль WebSocket Dispatcher. Имена переменных брокера для Compose и настройки сквозного стенда приведены в [руководстве по E2E](https://github.com/yemeal/andruha-messenger/blob/main/scripts/e2e/README.md).

Для запуска процессов на хосте выполните из корня сервиса. В примере брокер слушает `127.0.0.1:29092`, Cassandra и keyspace настроены в `cqltrack.yml`. Путь к другому конфигу задаётся через `MESSAGING_CASSANDRA_CONFIG`. Для адресов Kafka без TLS код принимает только числовые loopback-адреса.

```powershell
uv sync --frozen
$env:PYTHONPATH = "src"
$env:KAFKA_BOOTSTRAP_SERVERS = "127.0.0.1:29092"
$env:KAFKA_ALLOW_LOCAL_PLAINTEXT = "1"
uv run --frozen python -m app.entrypoints.messaging.publisher
```

Во втором терминале задайте тот же набор переменных и выполните следующую команду.

```powershell
uv run --frozen python -m app.entrypoints.messaging.consumer
```

Для проверки готовности локальных процессов выполните из корня сервиса в терминале с `PYTHONPATH=src`. В контейнере используйте те же Python-модули напрямую.

```powershell
uv run --frozen python -m app.entrypoints.messaging.health publisher
uv run --frozen python -m app.entrypoints.messaging.health consumer
```

Проверка успешна, пока роль подтверждает готовность Cassandra и доступность своих топиков Kafka. Для нескольких реплик одной роли на одном хосте задайте каждой свой `MESSAGING_WORKER_HEALTH_FILE`. Для пробы используйте то же значение.

## Включение возможностей

- `MESSAGING_RECEIPT_WRITES_ENABLED=true` разрешает запись квитанций в HTTP и consumer. Сначала обновите процессы, которые читают сохранённые квитанции. [Порядок включения и отката ACK](database-interactions.md#включение-ack-и-откат-приложения)
- `MESSAGING_SEND_REJECTION_SYNC_ENABLED=true` позволяет consumer сохранить отказ отправки в пользовательском sync до публикации события. Вид `groups-v1` возвращает идентификаторы попытки и код отказа. Старый HTTP-вид пропускает запись и продвигает курсор. Сохраняйте совместимых читателей, пока записи доступны через sync.
- `MESSAGING_GROUP_LIFECYCLE_EVENTS_ENABLED=true` включает адресные уведомления `group.lifecycle.v1` в HTTP-роли. Обновите WebSocket Dispatcher до поддержки события. Соответствующая HTTP-роль Compose включает флаг по умолчанию. Получатель уведомления читает изменения через свой sync-курсор.
- `MESSAGING_COMMAND_RESULT_PUBLISH_ENABLED=true` разрешает consumer публиковать свои результаты сразу после сохранения в Cassandra. Дайте его аккаунту право записи в `messaging.events.v1`. Сохраняйте фоновый publisher для HTTP-событий и восстановления. По умолчанию флаг выключен.

## Повторы и карантин

Consumer подтверждает следующий offset после сохранения результата и подтверждения публикации связанных событий Kafka. Окончательный отказ отправки публикуется как `message.rejected.v1`. Для некорректной записи offset продвигается после подтверждения её записи в DLQ. После трёх временных сбоев процесс завершается с неподтверждённым offset. При повторной обработке подтверждённая отправка или квитанция использует исходные `eventId`. [Журнал команд и событий](database-interactions.md#команды-и-события-kafka-в-m4)

Publisher берёт до восьми записей на 60 секунд и публикует исходные конверты с сохранёнными ключами и `acks=all`. После подтверждения брокера publisher фиксирует `SUCCESS`, пока действует аренда записи. Потеря подтверждения может привести к повторной публикации с тем же `eventId`. Интервал повтора растёт до 60 секунд. Неисправимая ошибка публикации или неуспех на восьмой и последующих попытках переводит запись в `QUARANTINED`.

После устранения причины поставьте событие из карантина в очередь по его `eventId`. Запускайте из корня сервиса с `PYTHONPATH=src` и настройками Cassandra этой записи.

```powershell
uv run --frozen python -m app.entrypoints.messaging.redrive "01900000-0000-7000-8000-000000000001"
```

При следующем захвате издатель начнёт новый цикл попыток для прежнего конверта и ключа. Повторный запрос с тем же `eventId` до запуска этого цикла использует ту же операцию.
