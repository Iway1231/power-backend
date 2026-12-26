# Запуск і супровід

- [Локальний запуск](#локальний-запуск)
- [Запуск у Docker](#запуск-у-docker)
- [Змінні середовища](#змінні-середовища)
- [Доступ з інтернету](#доступ-з-інтернету)
- [Перевірка роботи](#перевірка-роботи)
- [Оновлення](#оновлення)
- [Резервна копія](#резервна-копія)
- [Типові проблеми](#типові-проблеми)
- [Тести й перевірки](#тести-й-перевірки)

## Локальний запуск

Потрібні Python 3.10 або новіший і Tesseract з мовами `ukr` та `eng`. Без Tesseract працює все, крім читання картинок.

Linux:

```bash
sudo apt-get install tesseract-ocr tesseract-ocr-eng tesseract-ocr-ukr libgl1 libglib2.0-0
python3 -m venv venv
. venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env
uvicorn app.main:app --reload
```

Windows (PowerShell):

```powershell
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
copy .env.example .env
uvicorn app.main:app --reload
```

Відкрийте `http://127.0.0.1:8000/docs`. Перше оновлення починається одразу після запуску; поки воно триває, `/api/v1/status` відповідає `503`.

Адресу й порт задають параметри `uvicorn` (`--host`, `--port`), а не змінні `HOST` і `PORT`.

## Запуск у Docker

```bash
cp .env.production.example .env
# відредагуйте .env, див. нижче
docker compose up --build -d
```

Compose запускає два контейнери:

| Сервіс | Опис |
| --- | --- |
| `api` | FastAPI на `127.0.0.1:8000`, дані в томі `power_data` |
| `redis` | Redis 7, до 128 МБ, дані в томі `redis_data` |

Перед запуском перевірте в `.env`:

- **`ALLOWED_HOSTS`**: справжнє доменне ім'я замість `api.example.com`. Додайте `127.0.0.1`, інакше перевірка здоров'я контейнера отримає відмову.
- **`API_KEY_REQUIRED`**: у прикладі `true`. Поточна версія Android-застосунку ключа не надсилає, тож для неї має бути `false`, а `API_KEY` порожнім. Заданий `API_KEY` вмикає перевірку, навіть якщо `API_KEY_REQUIRED=false`.
- **`CORS_ORIGINS`**: потрібен лише сайтам, що звертаються до API з браузера.

Файл `.env` не можна додавати в git.

## Змінні середовища

Значення перевіряються під час запуску. Помилкове значення зупиняє сервер із поясненням.

| Змінна | Типово | Опис |
| --- | --- | --- |
| `ENVIRONMENT` | `development` | `development`, `test` або `production` |
| `DEBUG` | `false` | Режим налагодження FastAPI, не вмикайте на сервері |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `LOG_FORMAT` | `console` | `console` або `json` |
| `APP_NAME`, `APP_VERSION` | `Power Schedule API`, `1.0.0` | Назва й версія у відповідях |
| `HOST`, `PORT` | `0.0.0.0`, `8000` | Лише перевіряються, адресу задає `uvicorn` |
| `CHANNEL_URL` | `https://t.me/s/nya_merezhi` | Канал Нафтогаз Тепло |
| `WATER_CHANNEL_URL` | `https://t.me/s/vodocanal_nya` | Канал водоканалу |
| `CITY_NAME`, `OPERATOR` | `Новояворівськ`, `Нафтогаз Тепло` | Назви у відповіді `/status` |
| `CITY_ID`, `REGION` | `novoyavorivsk`, `Львівська область` | Зараз не використовуються |
| `TIMEZONE` | `Europe/Kyiv` | Пояс, за яким визначаються день і поточний стан |
| `STATUS_REFRESH_TIMEOUT_SECONDS` | `45` | Час на одне фонове оновлення |
| `STATUS_CACHE_TTL_SECONDS` | `90` | Термін поточного статусу в Redis |
| `REQUEST_TIMEOUT_SECONDS` | `90` | Час очікування відповіді джерела, до 120 |
| `UPSTREAM_RETRY_ATTEMPTS` | `2` | Кількість повторів після тимчасового збою |
| `UPSTREAM_RETRY_BACKOFF_SECONDS` | `0.5` | Перша пауза між повторами, далі подвоюється |
| `LOE_OTG_ID` | `73` | Код громади у Львівобленерго |
| `LOE_CACHE_TTL_SECONDS` | `300` | Кеш будинків, груп і графіка |
| `LOE_DIRECTORY_CACHE_TTL_SECONDS` | `86400` | Кеш населених пунктів і вулиць |
| `LOE_MAX_CONCURRENT_REQUESTS` | `4` | Одночасні запити до Львівобленерго |
| `RATE_LIMIT_REQUESTS` | `120` | Запитів за проміжок на одну IP-адресу й шлях |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Довжина проміжку |
| `REDIS_URL` | порожньо | Адреса Redis; у Compose задається автоматично |
| `REDIS_KEY_PREFIX` | `power-backend` | Початок ключів Redis |
| `API_KEY`, `API_KEY_REQUIRED` | порожньо, `false` | Ключ доступу |
| `CORS_ORIGINS` | порожньо | Дозволені сайти через кому |
| `ALLOWED_HOSTS` | `*` | Дозволені імена хоста через кому |
| `DATA_DIR` | `data` | Тека для збережених даних |

Файл `.env` у робочій теці читається під час запуску, але вже задані змінні середовища важливіші.

Інтервал фонового оновлення (5 хвилин) задано в коді: `STATUS_REFRESH_INTERVAL_SECONDS` в `app/api.py`.

## Доступ з інтернету

Порт `8000` у Compose відкрито лише для самого сервера. Назовні API має виходити через проксі з HTTPS: nginx, Caddy, Tailscale Funnel чи інший. Android-застосунок працює тільки з HTTPS.

Не відкривайте порт `8000` напряму. `uvicorn` у контейнері довіряє заголовкам проксі, тож без проксі клієнт міг би підробити свою адресу й обійти обмеження частоти. Проксі має передавати справжню адресу клієнта в `X-Forwarded-For`, інакше всі користувачі матимуть спільне обмеження.

## Перевірка роботи

```bash
curl http://127.0.0.1:8000/api/v1/health
curl http://127.0.0.1:8000/api/v1/recognition/status
curl "http://127.0.0.1:8000/api/v1/mobile/home?operator=naftogaz&group=2.1"
docker compose ps
docker compose logs --tail 100 api
```

| Ознака | Що означає |
| --- | --- |
| `/health` відповідає `200` | Процес працює. Про свіжість даних це нічого не каже |
| `checked_at` не старший за кілька хвилин | Канал Нафтогаз Тепло читається |
| `problems` порожній | Усі нещодавні дописи зрозумілі |
| `/status` дає `503` з кодом `schedule_not_published` | Нормально: графіка на сьогодні немає |
| `/status` дає `503` з кодом `http_error` | Канал недоступний або допис не зрозуміло |

Журнал не містить адрес, які шукають користувачі, та їхніх IP: журнал доступу `uvicorn` вимкнено, а застосунок пише лише шлях, код і тривалість запиту. Compose зберігає до 30 МБ журналу API.

Корисні рядки журналу: `Power status refresh finished`, `OCR finished in`, `Schedule post … was not understood`, `Schedule groups could not be read`, `Redis operation unavailable`.

## Оновлення

```bash
git pull
docker compose up --build -d
curl http://127.0.0.1:8000/api/v1/health
```

Поки контейнер замінюється, API кілька секунд недоступне й проксі відповідає `502`. Застосунок чекає на це до 30 секунд.

Перед оновленням збережіть попередній образ, щоб можна було повернутися:

```bash
docker tag power-backend:local power-backend:previous
```

Повернення:

```bash
docker tag power-backend:previous power-backend:local
docker compose up -d --no-build api
```

> Робочий сервер проєкту сам оновлюється з гілки `main`: перевіряє новий коміт тестами, збирає образ і повертається до попереднього, якщо перевірка здоров'я невдала. Тому злиття в `main` це розгортання.

Тег `vX.Y.Z` запускає `.github/workflows/release.yml`, який публікує образ у GitHub Container Registry. Перед тегом оновіть `CHANGELOG.md`.

## Резервна копія

Зберігати варто `.env` і том `power_data`. У томі історія статусів і події аварій. Redis містить лише кеш, він заповниться знову.

`.env` може містити ключ, тому копію тримайте зашифрованою.

## Типові проблеми

**Контейнер `api` позначено `unhealthy`, хоча він працює.** Найчастіше `ALLOWED_HOSTS` не містить `127.0.0.1`.

**Усі запити дають `401` або `api_key_not_configured`.** Перевірте `API_KEY` і `API_KEY_REQUIRED`.

**Графік опубліковано, а API його не показує.** Зачекайте 5–10 хвилин і відкрийте `/recognition/status`. Там буде посилання на допис і вид проблеми. На слабкому процесорі розпізнавання може тривати довше за одне оновлення, тоді графік з'явиться після наступного.

**Група має `UNKNOWN` або `incomplete`.** Години на картинці прочитано не повністю. Додайте картинку до `tests/images/` і очікуваний результат, потім виправляйте `ocr.py`.

**Після виправлення розпізнавання результат не змінився.** Діє кеш. Збільште версію ключа, див. [розпізнавання картинок](ARCHITECTURE.md#розпізнавання-картинок).

**Немає адрес Львівобленерго (`upstream_unavailable`).** Перевірте, чи відкривається `https://poweron.loe.lviv.ua/`. Раніше завантажені списки працюють і під час збою.

**Контейнер завершується з `Illegal instruction`.** Пакет зібрано для новішого процесора. Перевірте, чи numpy нижче 2.4.

**`429` у звичайних користувачів.** Імовірно, проксі не передає їхні адреси й вони мають спільне обмеження.

## Тести й перевірки

```bash
ruff check .
ruff format --check .
python -m pytest -q
```

Тести читають справжні картинки, тому їм потрібен Tesseract.

GitHub Actions запускає їх на Python 3.10, 3.11 і 3.12, а також у `python:3.12-slim`, на якому побудовано робочий образ: там інша версія Tesseract, і вона читає трохи інакше. Після цього перевіряється збирання Docker-образу.
