# AI-ассистент ЦИК России (демо-стенд)

Демонстрационный веб-сервис: чат и голосовой режим с AI-ассистентом по вопросам избирательного процесса РФ, с встроенным веб-поиском по официальным источникам.

> Стенд демонстрационный. Не является официальным сервисом ЦИК России.

## Стек

- Backend: Python 3.12, FastAPI, uvicorn, httpx, openai (AsyncOpenAI), websockets, PyJWT, bcrypt, pydantic-settings
- Frontend: React 18 + TypeScript + Vite, react-markdown, чистый CSS
- Деплой: Docker (multi-stage: node build → python runtime) + Caddy (авто-HTTPS)

## Структура

- `backend/app/` — API (auth, chat SSE, voice WS proxy, security)
- `backend/prompts/` — системный промпт и надстройка для голоса
- `backend/kb/` — демо-база знаний
- `backend/scripts/` — создание пользователя и smoke-тест
- `backend/tests/` — pytest
- `frontend/` — React SPA
- `design/mockup.html` — визуальный эталон
- `Dockerfile`, `docker-compose.yml`, `Caddyfile`

## 1. Подготовка платформы ИИ

1. Получите доступ к платформе ИИ с поддержкой отечественной языковой модели, OpenAI-совместимого Responses API, встроенного веб-поиска и голосового Realtime-протокола.
2. Скопируйте **ID каталога (проекта)** — это значение для `AI_FOLDER_ID`.
3. Убедитесь, что подключён **биллинг** и аккаунт активен.
4. Создайте сервисный аккаунт с ролью, позволяющей вызывать языковые модели и веб-поиск, и выпустите для него **API-ключ** (`AI_API_KEY`).
   - Храните ключ только в `.env` на сервере. Не коммитьте его и не передавайте во фронтенд.
5. Уточните в консоли платформы доступные в вашем каталоге модели: для текстовых ответов с веб-поиском, для fallback-пути без поиска и для голосового режима, а также доступный голос. Все технические адреса и имена моделей задаются **только в `.env`**.

> При включённом веб-поиске текстовый канал использует Responses API с встроенным инструментом `web_search`; при `SEARCH_ENABLED=false` — Chat Completions без поиска. Диалоги не сохраняются на стороне платформы (`store=false`).

## 2. Настройка окружения

Скопируйте пример конфигурации:

```bash
cp .env.example .env
```

Заполните `.env` (значения берутся из консоли платформы ИИ):

```env
AI_API_KEY=<ваш API-ключ>
AI_FOLDER_ID=<ID каталога>
AI_BASE_URL=<базовый адрес платформы ИИ>
AI_MODEL=<модель для Chat Completions, fallback>
AI_SEARCH_MODEL=<модель для Responses API с веб-поиском>
AI_REALTIME_MODEL=<голосовая модель Realtime>
AI_VOICE=<голос>
VOICE_SAMPLE_RATE=16000

SEARCH_ENABLED=true
SEARCH_DOMAINS=
SEARCH_CONTEXT_SIZE=low
SEARCH_REGION=

SESSION_SECRET=<случайный секрет>
COOKIE_SECURE=true
DOMAIN=demo.example.com
APP_PORT=8000
```

Сгенерируйте `SESSION_SECRET`:

```bash
openssl rand -hex 32
```

### Веб-поиск

| Переменная | Назначение |
| --- | --- |
| `SEARCH_ENABLED` | `true` — встроенный веб-поиск в текстовом чате и голосе; `false` — текстовый fallback без поиска, без статусов и источников |
| `SEARCH_DOMAINS` | Единый whitelist доменов для текста и голоса, **не более 5**; пусто = поиск по всему интернету. Проверяется при старте |
| `SEARCH_CONTEXT_SIZE` | `low` (по умолчанию, быстро и дёшево для демо), `medium`, `high` (агентский многошаговый поиск — дольше и дороже) |
| `SEARCH_REGION` | Опциональный код региона (например, `213` — Москва) |
| `AI_SEARCH_MODEL` | Модель для Responses API; если выбранная модель не поддерживает веб-поиск, попробуйте другую доступную в каталоге |

При поиске чат отдаёт SSE-события `status` (`searching` → `answering`) и `sources` (дедуплицированный список URL из аннотаций ответа); в пузыре ассистента отображается «Ищу в интернете…», под ответом — чипсы источников. Источники сохраняются в `localStorage` вместе с сообщением.

### Голосовой режим

Голосовой канал работает по схеме «сначала поиск, затем озвучка»:

1. Реплика пользователя фиксируется голосовой сессией и распознаётся; в Realtime отключены инструменты и автоматические ответы по памяти.
2. Бэкенд выполняет обязательный веб-поиск через Responses API (`tool_choice="required"`, тот же whitelist `SEARCH_DOMAINS`) с актуальной датой в инструкциях и формирует короткий ответ для озвучки.
3. Готовый ответ передаётся в Realtime только для озвучки (дословно, без URL и markdown). Оверлей показывает «Ищу информацию…», затем реплику ассистента в формате Q&A.
4. Завершение реплики определяется мягким голосовым детектором (порог 0.7, пауза 2500 мс), чтобы длинные фразы с паузами внутри не разрывались на куски; при новом запросе начатый поиск или озвучка отменяются, чтобы не прозвучал устаревший ответ.

Вопрос о текущей дате отвечается по системным часам без обращения к модели.

## 3. Создание пользователя

Файл пользователей — `data/users.json` (монтируется в контейнер). Создайте пользователя:

```bash
mkdir -p data
python backend/scripts/add_user.py --username demo --password "demo123" --name "Демо-пользователь" --file data/users.json
```

Можно добавить несколько пользователей, повторив команду с другими логинами.

## 4. Запуск (продакшен / демо с HTTPS)

1. Настройте DNS: A-запись домена (`DOMAIN`) должна указывать на IP сервера.
2. Откройте порты `80` и `443`.
3. Запустите:

```bash
docker compose up -d --build
```

Caddy автоматически получит TLS-сертификат для `DOMAIN`.

Проверка:

```bash
curl -s https://demo.example.com/api/health
```

Ожидаемый ответ: `{"status":"ok"}`.

## 5. Локальный запуск (без TLS)

Для локальной проверки (без домена и сертификата):

1. В `.env` установите `COOKIE_SECURE=false` (или используйте профиль local — он задаёт это автоматически).
2. Создайте `data/users.json` (см. шаг 3).
3. Запустите:

```bash
docker compose --profile local up -d --build app_local
```

Откройте: http://localhost:8080

> Голосовой режим в браузере требует HTTPS или `localhost`. На `localhost` он работает.

## 6. Smoke-тест

После запуска выполните проверку полного пути (health → login → chat SSE → поиск → logout):

```bash
python backend/scripts/smoke_test.py --base-url http://localhost:8080 --username demo --password demo123
```

Для прода:

```bash
python backend/scripts/smoke_test.py --base-url https://demo.example.com --username demo --password demo123
```

Скрипт проверяет:
- `/api/health`
- отказ при неверном пароле (401)
- успешный логин и `/api/auth/me`
- стриминговый ответ `/api/chat` (`delta` + `done`)
- при `SEARCH_ENABLED=true` — сценарий с веб-поиском и проверкой SSE-события `sources`
- logout и недоступность `/api/auth/me` после выхода

## 7. Запуск без Docker (для разработки)

Backend:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r backend/requirements.txt
cp .env.example .env  # заполните значения
python backend/scripts/add_user.py --username demo --password demo123 --name "Демо-пользователь" --file backend/users.json
uvicorn backend.app.main:app --reload --port 8000
```

Frontend (в отдельном терминале):

```bash
cd frontend
npm install
npm run dev
```

Vite проксирует `/api` на `http://localhost:8000` (включая WebSocket).

## 8. Проверки качества

```bash
# Тесты backend
cd backend
pytest -q

# Сборка frontend
cd frontend
npm run build
```

## Troubleshooting

### 401 / 403 от платформы ИИ
- Проверьте `AI_API_KEY` и `AI_FOLDER_ID`.
- Убедитесь, что биллинг активен и сервисный аккаунт имеет нужные роли (включая доступ к веб-поиску).
- Проверьте, что API-ключ не истёк и создан в том же каталоге.
- Посмотрите логи приложения: `docker compose logs -f app` (ключ в логи не пишется).

### Нет ответа в чате / ошибка стрима
- Проверьте `/api/health`.
- Проверьте лимиты и квоты модели в консоли платформы ИИ.
- Убедитесь, что модель из `.env` доступна в вашем каталоге, а при `SEARCH_ENABLED=true` поддерживает веб-поиск в Responses API.

### Поиск не возвращает источники
- Проверьте `SEARCH_ENABLED=true` и whitelist `SEARCH_DOMAINS` (не более 5 доменов; для голосового канала тот же список передаётся как `hosts`).
- Если выбранная модель не поддерживает встроенный поиск, попробуйте другую доступную модель в `AI_SEARCH_MODEL`.
- Модель сама решает, нужен ли поиск: на вопросы из базы знаний она может ответить без поиска и без чипсов источников — это нормально.
- Включите DEBUG-логирование, чтобы увидеть фактические типы событий стрима один раз.

### Нет звука в голосовом режиме
- Убедитесь, что браузер разрешил доступ к микрофону.
- Проверьте, что открыт HTTPS (или localhost).
- Проверьте, что голосовая модель и голос из `.env` доступны.
- Посмотрите логи: `docker compose logs -f app`.
- Если модель отклоняет формат аудио, попробуйте `VOICE_SAMPLE_RATE=44100`.

### Микрофон не работает по HTTP
- Браузеры запрещают микрофон в незащищённом контексте. Используйте HTTPS (продакшен через Caddy) или `localhost` для локальной проверки.

### 429 (слишком много запросов)
- Сработал rate limit приложения или платформы ИИ. Подождите и повторите.

### SSE «зависает» за прокси
- В приложении уже выставлен `X-Accel-Buffering: no`.
- В Caddy включён `flush_interval -1` для reverse_proxy.

## Безопасность

- API-ключи и folder id хранятся только в `.env` на сервере.
- Авторизация: JWT в httpOnly cookie.
- Rate limiting на логин и чат.
- Проверка Origin/Referer для мутирующих запросов и WS.
- Security headers (CSP, X-Content-Type-Options, Referrer-Policy, X-Frame-Options).
- История чата с клиента санитизируется (system/developer роли отбрасываются, лимиты длины).
- Markdown в UI рендерится без raw HTML.

## Демо-контент

База знаний (`backend/kb/cik_faq.md`) — демонстрационная. Перед публичным показом заказчику рекомендуется проверить фактологию и актуальность формулировок.
