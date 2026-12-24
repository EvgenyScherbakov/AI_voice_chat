# ЗАДАНИЕ: Демо-стенд «AI-ассистент ЦИК России»

Ты — senior full-stack инженер. Реализуй production-качественное демо веб-приложения
«AI-ассистент Центральной избирательной комиссии РФ» для показа заказчику.
Работай автономно, не задавай вопросов: при неоднозначности выбирай простое надёжное решение.
Весь UI — на русском языке. Comments в коде — на русском или английском.

## 1\. Продукт

* Заказчик заходит по ссылке, логинится (логин/пароль), видит деловой чат-интерфейс.
* Задаёт вопросы об избирательном процессе — получает потоковые ответы отечественной языковой модели.
* Кнопка микрофона открывает полноэкранный голосовой режим: заказчик говорит,
ассистент отвечает синтезированной речью, речь можно перебивать.
* Везде заметен бейдж «Демо-стенд» и дисклеймер, что это не официальный сервис ЦИК.
* Визуальный эталон: файл `design/mockup.html` (открой в браузере). Повтори его стиль,
композицию и CSS-токены; JS в мокапе — заглушка, замени реальной логикой.

## 2\. Стек (фиксирован, не менять)

* Backend: Python 3.12, FastAPI, uvicorn, httpx, openai (AsyncOpenAI), websockets,
PyJWT, bcrypt, pydantic-settings. Без БД: пользователи в users.json, история чатов — localStorage.
* Frontend: React 18 + TypeScript + Vite. react-markdown (без raw HTML). Без UI-китов,
чистый CSS с токенами из мокапа. Иконки — inline SVG. Никаких внешних CDN (ни шрифтов, ни скриптов).
* Деплой: один multi-stage Docker-образ (node собирает фронт → python раздаёт статику и API),
docker-compose: app + caddy (авто-HTTPS).

## 3\. Структура репозитория

&#x20;   backend/app/main.py            # FastAPI: раздача SPA + роутеры
    backend/app/config.py          # pydantic-settings, чтение .env
    backend/app/auth.py            # логин/logout/me, JWT-cookie, rate limit
    backend/app/chat.py            # POST /api/chat → SSE
    backend/app/voice.py           # WS /api/voice → прокси в Realtime API
    backend/app/ai\_client.py       # клиенты: chat + realtime URL/headers
    backend/app/security.py        # security headers, origin check, лимиты
    backend/prompts/system.md      # системный промпт ассистента
    backend/prompts/voice.md       # надстройка промпта для голосового режима
    backend/kb/cik\_faq.md          # компактная база знаний для демо (см. §8)
    backend/scripts/add\_user.py    # создание пользователя (bcrypt) в users.json
    backend/scripts/smoke\_test.py  # health→login→chat, проверяет весь путь
    backend/tests/                 # pytest: auth, тримминг истории, SSE-формат
    frontend/src/...               # страницы/компоненты по мокапу
    design/mockup.html             # визуальный эталон (не менять)
    Dockerfile  docker-compose.yml  Caddyfile  .env.example  README.md


## 4\. Конфигурация (.env, секреты не коммитить; сделать .env.example)

&#x20;   AI\_API\_KEY=              # API-ключ платформы ИИ
    AI\_FOLDER\_ID=            # идентификатор каталога
    AI\_BASE\_URL=https://ai.api.cloud.yandex.net
    AI\_MODEL=yandexgpt-5.1
    AI\_REALTIME\_MODEL=speech-realtime-max-tts-live/latest
    AI\_VOICE=sofia           # голос LiveTTS
    VOICE\_SAMPLE\_RATE=16000  # если модель отвергнет rate — использовать 44100
    SESSION\_SECRET=          # openssl rand -hex 32
    COOKIE\_SECURE=true       # false только для локальной отладки без HTTPS
    DOMAIN=demo.example.com  # для Caddyfile
    APP\_PORT=8000


## 5\. Интеграция платформы ИИ (OpenAI-совместимый API)

### 5.1 Текст — Chat Completions

* base\_url: `${AI\_BASE\_URL}/v1`, AsyncOpenAI(api\_key=..., default\_headers={"OpenAI-Project": FOLDER\_ID}).
* model: `gpt://{FOLDER\_ID}/{AI\_MODEL}` (контекст 32k).
* Параметры: temperature=0.3, max\_tokens=1500, stream=True.
* Сообщения: \[system(промпт+БЗ)] + история. Роли system/developer из клиентского payload ВЫРЕЗАТЬ.
* Обработка ошибок апстрима: 401/403 → лог с причиной, пользователю 502 «Сервис временно
недоступен»; 429 → 429 + Retry-After; таймауты: connect 10s, общий 120s; 1 ретрай на 5xx/429
с экспоненциальной паузой. Ключ не логировать никогда.

### 5.2 Голос — Realtime API (WebSocket)

* URL: `wss://ai.api.cloud.yandex.net/v1/realtime/openai?model=gpt://{FOLDER\_ID}/{AI\_REALTIME\_MODEL}`
* Заголовок: `Authorization: Api-Key {KEY}`. Heartbeat/ping \~20s.
* Сразу после подключения отправить session.update:
{"type":"session.update","session":{
"type":"realtime",
"instructions": "<system.md + voice.md + БЗ>",
"output\_modalities":\["audio"],
"audio":{
"input":{"format":{"type":"audio/pcm","rate":VOICE\_SAMPLE\_RATE},
"turn\_detection":{"type":"server\_vad","threshold":0.5,"silence\_duration\_ms":800}},
"output":{"format":{"type":"audio/pcm","rate":VOICE\_SAMPLE\_RATE},"voice":"sofia"}}}}
* Аудио туда: `{"type":"input\_audio\_buffer.append","audio":"<base64 PCM16 mono>"}`.
* События оттуда, которые нужно обработать:
session.created; input\_audio\_buffer.speech\_started (пользователь заговорил → прервать
воспроизведение); conversation.item.input\_audio\_transcription.completed (текст пользователя);
response.output\_text.delta (текст ответа); response.output\_audio.delta (base64 PCM ответа);
response.done; error. Неизвестные события — игнорировать без падения.
* Лимиты: 1 голосовая сессия на пользователя, максимум 15 минут, затем корректное закрытие.

## 6\. HTTP/WS-контракт бэкенда

* POST /api/auth/login {username,password} → 200 + httpOnly-cookie `session` (JWT HS256, exp 12h,
SameSite=Lax, Secure по флагу). Неверные данные → 401 «Неверный логин или пароль» (без уточнений).
Лимит: 10 попыток / 15 мин на IP+логин. POST /api/auth/logout → сброс cookie. GET /api/auth/me → {username, display\_name}.
* POST /api/chat {messages:\[{role:"user"|"assistant",content}]} → SSE (text/event-stream):
event: delta  data: {"text":"..."}     # инкременты
event: done   data: {}                 # нормальное завершение
event: error  data: {"message":"..."}  # ошибка апстрима
Заголовки: Cache-Control: no-cache, X-Accel-Buffering: no. При обрыве клиента — отменить апстрим.
Валидация: сообщение ≤4000 символов; история ≤30 сообщений и ≤24000 символов (обрезать старые).
Лимит: 20 запросов/мин на пользователя.
* WS /api/voice — авторизация по cookie на handshake + проверка Origin; невалидно → close(4401).
Протокол клиент↔сервер (JSON):
клиент→сервер: {"type":"audio","data":"<b64>"} | {"type":"mute","value":bool}
сервер→клиент: {"type":"ready"} | {"type":"user\_speech\_started"} |
{"type":"user\_transcript","text"} | {"type":"assistant\_text\_delta","delta"} |
{"type":"audio","data":"<b64>"} | {"type":"turn\_done"} | {"type":"error","message"}
Сервер — тупой прокси с маппингом событий из §5.2, injecting session.update сам.
* GET /api/health → {"status":"ok"} (без обращения к платформе ИИ).
* Все мутирующие запросы и WS: проверка Origin/Referer против своего домена (CSRF).
* Security headers: CSP (default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:;
connect-src 'self'; frame-ancestors 'none'), X-Content-Type-Options, Referrer-Policy: no-referrer.
* Пользователи: users.json \[{username, password\_hash(bcrypt), display\_name}]; создаются
scripts/add\_user.py. Файла нет → при старте внятная ошибка в логе с инструкцией.

## 7\. Frontend: экраны и поведение (по design/mockup.html)

* /login: форма логин/пароль, показ пароля, ошибка 401, после успеха → /.
* /: сайдбар (новый диалог, список диалогов из localStorage, переименование не нужно, удаление — да,
карточка пользователя, выход) + топбар (заголовок, бейдж «Демо-стенд», статус модели) + чат.
* Пустой диалог: приветствие + 4 чипса-подсказки (клик = отправка вопроса).
* Сообщения: user справа (синий), assistant слева (белая карточка, аватар, markdown без raw HTML,
кнопка «Копировать»). Стриминг с курсором/точками; кнопка «Стоп» (AbortController) во время генерации.
Ошибка → тост + кнопка «Повторить» у последнего вопроса.
* Composer: автo-grow textarea, Enter=отправка, Shift+Enter=перенос, микрофон слева, send справа.
Под ним дисклеймер: «Ответы формируются ИИ и могут содержать неточности. Официальная информация — cikrf.ru».
* Голосовой режим (оверлей): состояния connecting / listening / thinking / speaking / error;
анимированный «орб», живая расшифровка (реплика пользователя + текст ответа), кнопки «Микрофон вкл/выкл»
и красная «Завершить». Подсказка про наушники. Закрытие = остановить треки, закрыть WS и AudioContext.
* Диалоги и активный id — в localStorage (ключ на пользователя). Сессия переживает F5.
* Адаптив: ≤900px сайдбар — выдвижной drawer, чипсы в колонку, оверлей на весь экран.
* Доступность: фокус-стили, aria-label на иконочных кнопках, контраст AA.

## 8\. Контент ассистента

* backend/prompts/system.md (базис, доработай формулировки):
«Ты — AI-ассистент Центральной избирательной комиссии Российской Федерации (демонстрационный стенд).
Помогай гражданам и членам комиссий разбираться в избирательном процессе РФ: порядок голосования,
поиск участка, "Мобильный избиратель", голосование на дому и вне помещения, ДЭГ, наблюдение,
подсчёт голосов, ГАС "Выборы", права избирателей. Стиль: официально-деловой, доброжелательный,
на "вы", без канцелярита. Правила: 1) Никаких политических оценок, агитации, прогнозов результатов.
2) Не выдумывай даты, цифры, результаты и нормы права; при неуверенности прямо скажи и направь на
официальный сайт cikrf.ru. 3) Не запрашивай персональные данные. 4) Опирайся на базу знаний ниже;
она приоритетнее твоих общих знаний. 5) Ответ 3–8 предложений, уместны списки и шаги.
6) Вопросы вне темы выборов — вежливо верни к теме. 7) В конце содержательного ответа указывай:
"Подробнее: официальный сайт ЦИК России — cikrf.ru". База знаний: <содержимое kb/cik\_faq.md>»
* backend/prompts/voice.md: «Отвечай устно: 1–3 предложения, разговорно-деловой стиль, без markdown,
списков и ссылок-URL; числа и аббревиатуры произноси словами; при длинной теме предложи продолжить.»
* kb/cik\_faq.md: напиши 12–15 кратких фактических блоков (по 3–6 предложений): поиск своего участка
(цифровые сервисы ЦИК/Госуслуги), паспорт на участке, «Мобильный избиратель» (заявление заранее),
голосование на дому (заявление в УИК), вне помещения, ДЭГ (где применяется, как через Госуслуги),
единый день голосования (второе воскресенье сентября), наблюдатели, права избирателя, испорченный
бюллетень (замена), ГАС «Выборы», доступность для маломобильных, информационные центры ЦИК.
В шапке файла пометь: «Демо-контент; фактологию проверяет заказчик перед публичным показом».
Не указывай конкретные даты будущих выборов и цифры результатов.

## 9\. Голосовой режим в браузере (самая рискованная часть — делай точно)

* Захват: getUserMedia({audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true}}).
AudioContext({sampleRate: VOICE\_SAMPLE\_RATE}); если браузер не поддерживает — ресемплируй
в AudioWorklet до целевой частоты вручную. НЕ использовать MediaRecorder.
* AudioWorklet: копим Float32 → Int16 PCM mono, чанки \~100мс → base64 → WS {"type":"audio"}.
При mute=true чанки не отправлять (соединение живо).
* Воспроизведение: один AudioContext; очередь AudioBuffer (PCM16→Float32), планирование через
source.start(nextTime) без щелчков. По "user\_speech\_started": остановить все источники, очистить
очередь (barge-in). Resume контекста — по клику открытия оверлея (autoplay policy).
* Микрофон требует secure context: HTTPS или localhost. В UI при http:// показывать предупреждение,
что голос доступен только по HTTPS.
* Расшифровку пользователя и текст ответа выводи в оверлей и по завершении сессии добавляй
в историю текущего диалога как обычные сообщения.
* Обрыв WS → состояние error с кнопкой «Переподключиться»; все таймеры/треки чистить.

## 10\. Docker и деплой

* Dockerfile: stage1 node:20-alpine (npm ci, npm run build); stage2 python:3.12-slim
(не-root пользователь, только нужные файлы: backend, kb, prompts, dist). CMD uvicorn
app.main:app --host 0.0.0.0 --port 8000 --proxy-headers. HEALTHCHECK на /api/health.
* docker-compose.yml: app (env\_file .env, restart unless-stopped, без публикации порта наружу) +
caddy (ports 80/443, volume Caddyfile и caddy\_data). Caddyfile: `{$DOMAIN} { reverse\_proxy app:8000 }`
— автоматический Let's Encrypt. Для локального теста — профиль compose с портом 8080 без TLS.
* README.md: получение API-ключа в консоли платформы ИИ и folder\_id; настройки доступа;
billing ACTIVE; настройка домена/DNS; генерация SESSION\_SECRET; add\_user.py;
docker compose up -d --build; smoke\_test.py; раздел Troubleshooting (401 платформы, нет звука,
микрофон по HTTP, 429).

## 11\. Грабли, которые обязательно учесть

1. SSE за прокси буферизуется → ставь X-Accel-Buffering:no и не включай буферизацию в Caddy.
2. API-ключ и folder\_id не должны попасть во фронтенд-бандл (проверь grep'ом по dist).
3. MediaRecorder даёт webm/opus — платформа ИИ его не принимает; только PCM через AudioWorklet.
4. Не доверяй истории с клиента: вырезай system-роли, ограничивай длину, экранируй markdown (без HTML).
5. Голос без наушников может сам себя перебивать (эхо) → echoCancellation + подсказка в UI.
6. При обрыве SSE/WS отменяй апстрим-задачи, иначе утечки и лишняя тарификация.
7. Часовые пояса/таймстемпы в UI — локальные, формат ЧЧ:ММ.
8. Не используй герб РФ и официальную символику: логотип — абстрактный «ящик для голосования» из мокапа.

## 12\. Порядок работ и приёмка

Финальный чек-лист (всё должно выполняться):

* \[ ] docker compose up -d --build поднимает стенд; /api/health = 200
* \[ ] неверный пароль → 401 без утечки деталей; /api/chat без cookie → 401
* \[ ] ответ стримится; «Стоп» прерывает; «Повторить» работает после ошибки
* \[ ] F5 сохраняет сессию и историю диалогов
* \[ ] голос: подключение, речь→ответ, перебивание, mute, завершение освобождает микрофон
* \[ ] 375px и 900px: вёрстка не ломается
* \[ ] в frontend-бандле нет ключа; security headers на месте
* \[ ] pytest и tsc/build проходят; smoke\_test проходит против живого стенда

