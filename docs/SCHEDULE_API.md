# Публичный Schedule API v1

API отдаёт принятое расписание корпуса 1 для учебных групп. Канонический контракт зафиксирован в файле [OpenAPI 3.1](schedule-api.openapi.json). Работающий экземпляр отдаёт ту же спецификацию по `GET /api/v1/openapi.json` и использует JSON в UTF-8.

## Архитектура

FastAPI и Uvicorn запускаются отдельным процессом из того же пакета и образа, что и бот. Бот обновляет существующую SQLite, а API открывает её в режиме `mode=ro` и читает публикации в одной транзакции WAL на запрос. Сетевой опрос источника, чтение Excel, миграции и отправка сообщений при чтении через API не выполняются. Для выдачи используются существующая модель занятия, связи подгрупп и правила интерпретации времени учебного заведения. Маршруты и публичные модели отделены от слоя чтения расписания, чтобы преподавательскую выдачу можно было добавить отдельно.

В публичную схему включены учебные группы, дисциплины, время пар, имена преподавателей и аудитории из принятых публикаций. Принятые локальные импорты также становятся доступны через API. Используйте для публичного экземпляра базу с расписанием, разрешённым к распространению. Доступ открытый и не требует токена Telegram.

## Эндпоинты

| Метод и путь | Параметры | Результат |
| --- | --- | --- |
| `GET /api/v1/groups` | — | Группы из действующих публикаций, включая группы с подтверждённым охватом и без занятий |
| `GET /api/v1/schedule/today` | `group` | Расписание на текущий календарный день по `TIMEZONE` |
| `GET /api/v1/schedule/tomorrow` | `group` | Следующий календарный день по `TIMEZONE` |
| `GET /api/v1/schedule` | `group`, `date` | Расписание за дату `YYYY-MM-DD` |
| `GET /api/v1/schedule/week` | `group` | Семь дат текущей местной недели от понедельника `week_start` до воскресенья `week_end` включительно |
| `GET /api/v1/schedule/next` | `group` | Текущая и ближайшая будущая пара из опубликованного расписания |
| `GET /api/v1/openapi.json` | — | Спецификация OpenAPI |
| `GET /healthz` | — | HTTP-процесс отвечает, `{"status":"ok"}` |
| `GET /readyz` | — | SQLite доступна и её схема совместима, `{"status":"ready"}` |

Получайте `group` из поля `id` списка групп. Оно совпадает с каноническим отображаемым названием группы и чувствительно к регистру. В URL передавайте значение с percent-encoding. Длина значения до 128 символов. Указывайте каждый параметр один раз.

### Занятия и состояния

У дня есть собственный `status`. В ответе недели он хранится в каждом элементе `days`. В `/next` верхнеуровневые `date` и `status` относятся к местному сегодняшнему дню. Поля `current` и `next` содержат полные объекты занятия или `null`. Поиск идёт по принятым публикациям до `searched_through` включительно, на 60 календарных дней вперёд. Пропуски, выходные и даты без публикации могут лежать между найденными парами.

| Поле | Значение | Смысл |
| --- | --- | --- |
| `status` | `available` | На дату есть занятия группы |
| `status` | `no_lessons` | Для группы нет занятий в опубликованной сетке, у других групп есть занятия, либо источник явно подтвердил пустой день |
| `status` | `not_published` | В принятых публикациях нет подтверждённого расписания для этой группы и даты |
| `freshness.status` | `fresh`, `stale`, `unknown` | Давность последней принятой проверки или локального импорта. Ошибка проверки переводит известные данные в `stale` |
| `freshness.source_status` | `available`, `unavailable`, `unknown` | Доступность сайта по результатам работы фонового обновления. `unavailable` обозначает зафиксированный сбой HTTP или сети |
| `freshness.last_updated_at` | RFC 3339 UTC или `null` | Последняя успешная проверка, включая проверку без изменений, или принятие более нового локального импорта |

Устаревшие данные и сохранённые данные во время сбоя источника по-прежнему возвращаются с HTTP 200. Показывайте предупреждение при `stale` или `source_status=unavailable`. Для пустого хранилища `/groups` возвращает пустой список с `freshness.status=unknown`.

Времена занятий — полные даты и время RFC 3339 со смещением `TIMEZONE`. Граница начала включена, граница окончания исключена. Для текущей пары нужны обе известные границы, для будущей — известное время начала. При неопределимом времени поле равно `null`. Используйте `number` для номера пары и `label` для подписи слота, включая классный час с `number: null`. Поле `position` хранит порядок в публикации, включая промежутки и ненумерованные слоты.

`segments` связывает дисциплину, преподавателя, аудиторию и подгруппу. Сводные `discipline`, `teacher` и `room` годятся для краткого отображения. Для старых строк без структурированных сегментов передаётся один сегмент с сохранившимися сводными значениями. Источник хранит итоговое занятие после замены, а отдельного признака замены в принятом снимке нет, поэтому `replacement` в v1 равен `null`.

### Примеры JSON

`GET /api/v1/groups`

```json
{
  "groups": [{"id": "ИС-22", "name": "ИС-22"}],
  "timezone": "Europe/Moscow",
  "freshness": {
    "status": "fresh",
    "source_status": "available",
    "last_updated_at": "2026-12-01T05:30:00Z"
  }
}
```

`GET /api/v1/schedule?group=ИС-22&date=2026-12-01`

```json
{
  "group": {"id": "ИС-22", "name": "ИС-22"},
  "date": "2026-12-01",
  "timezone": "Europe/Moscow",
  "status": "available",
  "lessons": [{
    "date": "2026-12-01",
    "number": 2,
    "position": 2,
    "label": "2 пара",
    "discipline": "Информатика",
    "start_at": "2026-12-01T10:20:00+03:00",
    "end_at": "2026-12-01T11:50:00+03:00",
    "teacher": "Иванов И. И.",
    "room": "205 / 206",
    "segments": [
      {"discipline": "Информатика", "teacher": "Иванов И. И.", "room": "205", "subgroup": "1"},
      {"discipline": "Информатика", "teacher": "Иванов И. И.", "room": "206", "subgroup": "2"}
    ],
    "replacement": null
  }],
  "freshness": {
    "status": "fresh",
    "source_status": "available",
    "last_updated_at": "2026-12-01T05:30:00Z"
  }
}
```

### Ошибки

Ошибки приложения имеют поля `error.code` и `error.message`. Используйте `code` в клиентской логике. Формулировка `message` предназначена для диагностики. Ответы reverse proxy и HTTP-сервера на транспортные ошибки и перегрузку могут иметь другой формат.

| HTTP | `error.code` | Причина |
| --- | --- | --- |
| 404 | `group_not_found`, `not_found` | Неизвестная группа или маршрут |
| 405 | `method_not_allowed` | Метод не разрешён |
| 413 | `request_body_not_allowed` | Передано тело запроса |
| 414 | `request_target_too_long` | Строка запроса больше 1024 байт или URI больше 2048 байт |
| 422 | `invalid_request` | Пропущен, повторён или передан неизвестный параметр, значение группы или даты некорректно |
| 429 | `rate_limit_exceeded` | Превышен лимит. Ответ приложения содержит `Retry-After` в секундах |
| 431 | `request_headers_too_large` | Заголовки больше 8192 байт |
| 500 | `internal_error` | Ошибка обработки |
| 503 | `schedule_unavailable` | База недоступна, несовместима или чтение превысило лимит времени. Ответ приложения содержит `Retry-After` |

```json
{"error":{"code":"group_not_found","message":"The requested group does not exist."}}
```

### Кеширование

Все шесть эндпоинтов расписания возвращают `ETag` и `Cache-Control: public, no-cache`. Повторяйте `If-None-Match` с тегом последнего ответа для того же URL. HTTP 304 возвращает тег без тела. Ошибки приложения имеют `Cache-Control: no-store`. Сам API кеширует каталог групп и ограниченное число диапазонов в памяти по ревизии принятой публикации. Успешный импорт меняет ревизию, а успешная проверка без изменения занятий обновляет метаданные. Начало и окончание пары, переход на следующую календарную дату и изменение свежести проверяются при каждом запросе. [Условные HTTP-запросы](https://www.rfc-editor.org/rfc/rfc9110.html#name-if-none-match).

### Ручная проверка и Scriptable

Готовый скрипт, установка и настройки виджетов описаны в [инструкции для iPhone](../integrations/ios-scriptable/README.md).

```sh
curl -i http://127.0.0.1:8000/readyz
curl -i http://127.0.0.1:8000/api/v1/groups
curl -iG http://127.0.0.1:8000/api/v1/schedule \
  --data-urlencode 'group=ИС-22' --data-urlencode 'date=2026-12-01'
curl -iG http://127.0.0.1:8000/api/v1/schedule \
  -H 'If-None-Match: <ETag из предыдущего ответа>' \
  --data-urlencode 'group=ИС-22' --data-urlencode 'date=2026-12-01'
```

Пример чтения для Scriptable. При 304 берите данные из локального кеша. При 429 учитывайте `Retry-After`, если его передал сервер. Для сравнения времени используйте `Date.parse(start_at)`. [Scriptable Request](https://scriptable.app/docs/reference/request/).

```javascript
const base = "https://schedule.example.org";
const group = "ИС-22";

async function getNext(cached) {
  const url = `${base}/api/v1/schedule/next?group=${encodeURIComponent(group)}`;
  const request = new Request(url);
  request.timeoutInterval = 5;
  if (cached?.url === url && cached.etag) {
    request.headers = { "If-None-Match": cached.etag };
  }
  const body = await request.loadString();
  const { statusCode, headers } = request.response;
  if (statusCode === 304 && cached?.url === url) return cached;
  if (statusCode !== 200) throw new Error(`Schedule API HTTP ${statusCode}`);
  const etag = Object.entries(headers)
    .find(([name]) => name.toLowerCase() === "etag")?.[1];
  return { url, etag, data: JSON.parse(body) };
}
```

## Локальный запуск

Установите проект по общей инструкции. Подготовьте SQLite в текущей версии схемы через импорт локальной книги или используйте проверенную копию. Задайте переменные процесса и запустите API. [Установка проекта](setup.md).

```powershell
$env:DATABASE_PATH = ".cache/api/schedule.db"
$env:TIMEZONE = "Europe/Moscow"
.\.venv\Scripts\python.exe -m schedule_bot import-file "path/to/01.12.2026.xlsx"
.\.venv\Scripts\python.exe -m schedule_bot.schedule_api
```

Standalone API читает переменные процесса. Для Docker Compose параметры берутся из окружения Compose или `.env`. Профиль `api` включает HTTP-сервис, публикация порта ограничена loopback хоста. SQLite использует общий каталог данных для учёта WAL и SHM, поэтому каталог доступен на запись пользователю контейнера, а соединение к самой базе открывается в режиме чтения.

```sh
docker compose --profile api up -d --build bot api
curl -fsS http://127.0.0.1:8000/healthz
curl -fsS http://127.0.0.1:8000/readyz
```

Параметры `DATABASE_PATH`, `TIMEZONE` и `SCHEDULE_STALE_AFTER_MINUTES` согласуйте с ботом. `SCHEDULE_API_HOST` и `SCHEDULE_API_PORT` задают IP и порт локального процесса. Compose слушает внутри контейнера на порту 8000 и позволяет изменить порт хоста через `SCHEDULE_API_PUBLISHED_PORT`. `SCHEDULE_API_RATE_LIMIT` по умолчанию равен 120 запросам в минуту на IP непосредственного клиента.

## HTTPS и production

Разместите reverse proxy на том же сервере и выпускайте TLS-сертификат для своего домена. Пример Nginx для блока `http` ограничивает частоту по адресу клиента и закрывает административные проверки от внешнего доступа. Выберите лимит `SCHEDULE_API_RATE_LIMIT` по суммарной нагрузке прокси, поскольку API видит его непосредственный IP. Пример ниже задаёт внешний лимит 2 запроса в секунду на IP. [Настройка HTTPS](https://nginx.org/en/docs/http/configuring_https_servers.html), [ограничение частоты](https://nginx.org/en/docs/http/ngx_http_limit_req_module.html), [тайм-ауты прокси](https://nginx.org/en/docs/http/ngx_http_proxy_module.html).

```nginx
limit_req_zone $binary_remote_addr zone=schedule_clients:10m rate=2r/s;

server {
    listen 443 ssl;
    server_name schedule.example.org;
    ssl_certificate /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    client_header_timeout 5s;
    client_body_timeout 5s;
    client_max_body_size 1k;
    large_client_header_buffers 2 4k;

    location /api/v1/ {
        limit_req zone=schedule_clients burst=10 nodelay;
        limit_req_status 429;
        access_log off;
        proxy_connect_timeout 2s;
        proxy_send_timeout 5s;
        proxy_read_timeout 5s;
        proxy_pass http://127.0.0.1:8000;
    }

    location / {
        return 404;
    }
}
```

1. После утверждения выпуска задайте в серверном `.env` `COMPOSE_PROFILES=api` и при необходимости настройки порта и лимита.
2. Выполните `./deploy.ps1 -Plan`, затем развёртывание существующей командой `./deploy.ps1` или утверждённым workflow. Релизный инструмент запускает API на образе проверенного релиза после готовности бота и сообщает отдельный статус API. Проверьте `/readyz` локально на сервере и `/api/v1/groups` через HTTPS.
3. Чтобы отключить API, уберите `api` из `COMPOSE_PROFILES` и остановите сервис командой `docker compose --profile api stop api`, используя Compose-файл, каталог проекта и имя проекта действующего релиза. При откате к предыдущему выпуску используйте `./deploy.ps1 -RollbackRelease '<SHA>-<UTC timestamp>'`. Для переключения с восстановлением БД останавливаются и бот, и HTTP-читатель. [Релиз и откат](../scripts/OPERATIONS.md).

Если статус API равен `unavailable`, повторите запуск только HTTP-сервиса на образе действующего релиза. На сервере откройте корень развёртывания и подставьте имя своего Compose-проекта, если оно отличается от `schedule-bot`.

```sh
compose_file=$(python3 -c 'import json; print(json.load(open(".current-release.json"))["compose"])')
image=$(python3 -c 'import json; print(json.load(open(".current-release.json"))["image"])')
SCHEDULE_BOT_IMAGE="$image" docker compose -p schedule-bot --project-directory "$PWD" \
  -f "$compose_file" --profile api up --no-build --no-deps --wait api
```

### Страница установки виджета

Скопируйте [`widget-install.html`](widget-install.html) на хост и настройте точный маршрут `/widget` на том же HTTPS-адресе.

Для Nginx добавьте в блок HTTPS-сервера:

```nginx
location = /widget {
    alias /var/www/schedule/widget-install.html;
    default_type text/html;
    charset utf-8;
}
```

Для Caddy храните HTML в отдельном каталоге, доступном внутри контейнера, и добавьте в блок сайта:

```caddyfile
handle /widget {
    root * /data/schedule-setup-guide
    rewrite * /widget-install.html
    header Content-Type "text/html; charset=utf-8"
    file_server
}
```

Проверьте конфигурацию прокси и откройте страницу по HTTPS. В `WIDGET_GUIDE_URL` укажите полный адрес страницы, например `https://schedule.example.org/widget`. Сам виджет загружает расписание по адресу API, указанному внутри HTML. Если переносите API на другой хост, обновите оба адреса в инструкции.
