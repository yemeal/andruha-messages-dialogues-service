<div align="center">

# Andruha Messages and Dialogues Service

**Диалоги, история переписки и статусы сообщений в Andruha Messenger.**

![Python 3.14](https://img.shields.io/badge/Python_3.14-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![Cassandra](https://img.shields.io/badge/Cassandra-1287B1?logo=apachecassandra&logoColor=white)
![Apache Kafka](https://img.shields.io/badge/Apache_Kafka-231F20?logo=apachekafka&logoColor=white)

</div>

---

## Назначение

- Ведёт личные и групповые диалоги, «Избранное» и состав групп.
- Принимает сообщения и изменения, хранит историю в Cassandra и отдаёт изменения для синхронизации клиентов.
- Учитывает доставку и прочтение. Отдельные процессы принимают команды из Kafka и публикуют сохранённые события.

## Локальная разработка

Для HTTP-проверки нужны Python 3.14 и `uv`. Выполните из корня сервиса.

```powershell
uv sync --frozen
$env:MESSAGING_ENABLED = "false"
uv run --frozen uvicorn --factory app.entrypoints.http.main:create_app --app-dir src --host 127.0.0.1 --port 8003 --reload
```

Проверьте `GET http://127.0.0.1:8003/health/live` и `GET http://127.0.0.1:8003/health/ready`. В этом режиме можно проверять запуск HTTP без Cassandra. Спецификация API доступна по `/openapi.json`.

Для работы с диалогами через Gateway запустите стек из корня Andruha. Compose создаёт keyspace, применяет миграции и запускает Messages на внутреннем порту `8003`. Подготовка ключей и запуск описаны в [руководстве по локальной разработке](https://github.com/yemeal/andruha-messenger/blob/main/docs/local-development.md).

При запуске бизнес-режима вручную создайте keyspace и примените [миграции Cassandra](docs/database-interactions.md#миграции). Задайте `$env:MESSAGING_ENABLED = "true"` перед командой `uv run ... uvicorn`. Параметры подключений и ключей укажите в окружении или `.env` сервиса.

| Настройки | Значение |
| --- | --- |
| `MESSAGING_CASSANDRA_CONFIG`, `CQLTRACK_CONTACT_POINTS`, `CQLTRACK_PORT`, `CQLTRACK_KEYSPACE` | Путь к конфигу Cassandra (по умолчанию `cqltrack.yml`), адрес, порт и keyspace. Для `CQLTRACK_*` используйте переменные процесса. |
| `MESSAGING_IDENTITY_URL`, `MESSAGING_IDENTITY_SERVICE_TOKEN`, `MESSAGING_PROFILE_URL` | Адреса Identity и User Profile, доступные с хоста, и токен внутреннего API Identity. |
| `JWT_PUBLIC_KEYS`, `JWT_ISSUER`, `JWT_AUDIENCE`, `MESSAGING_CURSOR_KEY_FILE` | JSON-карта `kid` → путь к публичному PEM Identity, параметры JWT и файл постоянного ключа курсоров размером от 32 байт. |

Квитанции и удаление для всех включаются по процедурам в [руководстве по Cassandra](docs/database-interactions.md#проверки-и-границы-этапа). Параметры и запуск отдельных Kafka-процессов описаны в [руководстве по Kafka](docs/kafka-runbook.md).

## Карточка группы

Чтение через `GET /api/v1/dialogues/?view=groups-v1` и `GET /api/v1/dialogues/{id}?view=groups-v1` возвращает актуальные поля в `group`. Изменения публикуются участникам через существующее уведомление `group.renamed`. После него клиент обновляет список диалогов.

Для изменения используйте `PATCH /api/v1/dialogues/{id}/group` с новым UUIDv7 в `Idempotency-Key`. При повторе запроса ключ оставляют прежним. Пропущенные поля сохраняются. Ответ содержит текущую карточку с учётом прав на момент чтения.

- Любой участник может передать `title`. Менять `description` и оформление вправе только владелец, в том числе через прежние `PUT` и `DELETE` для `/avatar`. В описании допускается до 500 символов с переносами строк. Значение `null` удаляет описание, аватар или баннер.
- Для аватара передают `avatarObjectId`, а для повторного кадрирования также `avatarSourceId` и `avatarCrop`. Оба объекта проверяются через Storage от имени владельца.
- Баннеры используют формат профиля. Поддерживаются `color`, `gradient`, `collection` и `file`. У `file` обязательны `object_id`, `poster_id` и отдельное поле запроса `bannerSourceId`. Геометрию `bannerCrop` подтверждает Storage, проверяя принадлежность всех трёх объектов одной обработке.
- Участник получает билет на текущий баннер или его постер через `GET /api/v1/dialogues/{id}/banner/download?objectId=…`. Путь к исходнику — `GET /api/v1/dialogues/{id}/{avatar|banner}/source/download`. Исходник и координаты кадра видит только загрузивший их владелец. При передаче группы остаётся опубликованное изображение, приватные данные кадрирования отсоединяются.

В Cassandra строка `group:profile` хранится рядом со `state` в той же партиции `canonical_rows`. Обновление записывается вместе с ревизией и подтверждением команды в одном условном batch. Предыдущий формат `state` сохранён. Группы без дополнительной строки не требуют переноса данных.

## Удаление вложений

Для личных чатов, групп и «Избранного» проверка вложений передаёт в Object Storage клиентский идентификатор отправки. Повтор с тем же ключом сохраняет одну ссылку на каждый объект. Сначала разверните Object Storage с миграцией `0006_attachment_references`.

После подтверждённого удаления для всех проекция сообщения помещает задание в очередь Cassandra `attachment-releases` до архивирования команды. Обработчик восстановления передаёт исходного автора, клиентский идентификатор отправки и идентификаторы вложений в `/internal/v1/objects/release-use`. При недоступности Storage задача остаётся в очереди. Решение об удалении оригинала и копий принимает Storage после снятия последней ссылки. Скрытие чата и локальная очистка кэша не запускают этот процесс.

## Сборка контейнера

Из корня Andruha образ собирается командой `docker compose build messages-dialogues-service`.
В отдельном checkout сервиса выполните следующие команды.

```powershell
docker buildx bake -f compose.build.yml --load --set "messages-dialogues-service.tags=andruha/messages-dialogues-service:local" messages-dialogues-service
docker run --rm --env PORT=8803 --publish 127.0.0.1:8803:8803 andruha/messages-dialogues-service:local
```

[compose.build.yml](compose.build.yml) задаёт образы Python и `uv`, UID и GID.
Перед сборкой их можно переопределить через `MESSAGES_PYTHON_IMAGE`, `MESSAGES_UV_IMAGE`,
`MESSAGES_APP_UID` и `MESSAGES_APP_GID`. Адрес HTTP-сервера задаётся через `HOST` и `PORT` при запуске.

Для `MESSAGES_PYTHON_IMAGE` используйте образ Python на Debian.
Сборка обновляет системные пакеты из подписанных репозиториев базового образа.
Bake проверяет наличие обновлений при каждой сборке. Для принудительного
обновления через корневой Compose используйте `docker compose build --no-cache messages-dialogues-service`.

Образ `runtime` содержит Python, его рабочие библиотеки и файлы сервиса.
Сборочные инструменты и shell доступны на промежуточных стадиях. Для диагностики работающего контейнера используйте `docker exec <контейнер> python`.

## Проверки

Из корня сервиса выполните быструю проверку HTTP и unit-тесты.

```powershell
uv run --frozen pytest tests/unit -q
uv run --frozen pytest tests/integration/test_http_bootstrap.py -q
uv run --frozen prek run --all-files
```

Для проверок с настоящей Cassandra запустите из корня Andruha временный стенд. С `--kafka` раннер добавит изолированный брокер.

```powershell
python scripts/verification/run_messages_checks.py
python scripts/verification/run_messages_checks.py --kafka
```

В отдельном checkout для тестов `tests/integration/cassandra` укажите `MESSAGES_TEST_CASSANDRA_HOST`, `MESSAGES_TEST_CASSANDRA_PORT` и, для тестов с брокером, `MESSAGES_TEST_KAFKA_BOOTSTRAP`. Сквозные сценарии и требования к ним описаны в [руководстве по E2E](https://github.com/yemeal/andruha-messenger/blob/main/scripts/e2e/README.md).

## Документация

- [Документация Andruha](https://github.com/yemeal/andruha-messenger/tree/main/docs)
- [HTTP-контракт диалогов](https://github.com/yemeal/andruha-messenger/blob/main/docs/contracts/messages-http-v1.md)
- [Словарь предметной области](CONTEXT.md)
- [Доменный слой и правила изменения состояния](src/app/domain/README.md)
- [Прикладные сценарии и архитектурные решения](src/app/application/README.md)
- [Cassandra, лимиты хранения, миграции и восстановление](docs/database-interactions.md)
- [Kafka, конфигурация и повтор публикации](docs/kafka-runbook.md)
