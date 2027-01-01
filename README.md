# dtek-krem-bridge

Графік відключень ДТЕК КРЕМ (Київська область) у вигляді JSON, який бот на
мініку читає напряму.

Схема: GitHub Actions раннер раз на 15 хвилин ходить на
`dtek-krem.com.ua/ua/shutdowns`, забирає інлайнові JS-глоби
`DisconSchedule.preset` (тижневий план) і `DisconSchedule.fact` (факт по
годинах) і комітить нормалізований результат у гілку `data`.

Споживачам:

```
https://raw.githubusercontent.com/PLNB1038/dtek-krem-bridge/data/out/schedule.json
https://raw.githubusercontent.com/PLNB1038/dtek-krem-bridge/data/out/raw_preset.json
https://raw.githubusercontent.com/PLNB1038/dtek-krem-bridge/data/out/raw_fact.json
```

Поле `updated_at` обов'язково звіряти: протух > 90 хв -> переходити на
фолбек (alerts.org.ua тощо).

Форс-ран: `gh workflow run scrape` або POST repository_dispatch з типом
`scrape` (потрібен токен з contents:write на цей репо).

## Стани сайту і кольори рана

Скрейпер розрізняє проблеми сайту та проблеми формату. Все, що
 відбувається на боці сайту, - ЗЕЛЕНИЙ м'який вихід: `out/` лишається
порожнім, крок publish не чіпає гілку `data` (там морозиться останній
робочий файл), бот сам бачить протухання і йде на фолбек. ЧЕРВОНИЙ -
лише справжній дрейф формату (треба людина).

| Стан | Ознака | Результат рана |
| --- | --- | --- |
| Нормальна сторінка | `DisconSchedule.preset/fact` інлайн | schedule.json у `data` |
| Екстрені відключення | 200 без DisconSchedule + попап "введені екстрені відключення" (ДТЕК ховає графіки сам; KEM+KREM 29.12.2026) | зелений soft skip |
| Imperva IP-блок | 403 ~0.9KB, `edet=15`, Incapsula incident ID (раннери з 29.12.2026 ~18:23 UTC) | зелений soft skip |
| Imperva-стаб | 200, тіло <2.5KB | зелений soft skip |
| Технічні роботи ДТЕК | 200, `global-stub` | зелений soft skip |
| Нічне вікно ДТЕК | preset є, у fact немає `today` (~00:00-05:00) | зелений, raw-файли пишуться |
| Дрейф формату | preset знайдено, але структура не валідна | червоний |

## Проксі (опція)

Поки IP раннерів під Imperva-блоком, можна маршрутизувати запити через
проксі з чистим IP: додати секрет `SCRAPER_PROXY_URL`
(`http://user:pass@host:port`) у налаштуваннях репозиторію. Воркфлоу вже
прокидує його у скрейпер; без секрету нічого не змінюється.

## Версія curl_cffi

Запінена на `curl_cffi==0.17.1` - версія останнього успішного фетчу.
Матриця 29.12 показала: 0.17.1 і 0.18.0 поводяться однаково (блок
Imperva не залежить від версії/відпечатка), тому оновлення наразі
безперспективне і лише додає мінну.

## Фетчер із браузером (домашній сервер)

З 29.12.2026 Imperva відсікає IP раннерів GitHub, і `scraper.py` на Actions
сторінки не бачить. З домашньої мережі сайт пускає лише справжній видимий
Chrome: перший захід дає заглушку, другий через кілька секунд - нормальну
сторінку (перевірено 02.01.2027 на мініку під Xvfb, холодний профіль, без
людини). Headless-режим розпізнається і не проходить.

`fetch_browser.py` робить той самий разбор, що й `scraper.py`, але сторінку
приходить видимий Chrome, а публікація йде через GitHub API у ту саму гілку
`data` - ботові нічого міняти не треба. Публікація - один коміт-знімок
поверх `main` (дерево main + три файли), гілка перемикається на нього одним
атомарним оновленням посилання: історія не росте і немає моменту, коли
файлу немає. Публікує, коли графік змінився, або раз на 45 хв (heartbeat,
щоб 90-хвилинна перевірка свіжості в бота проходила). Поки раннери
заблоковані, воркфлоу `scrape` вимкнено, щоб не ганяти порожні рани.

Запуск у контейнері з Chrome + Xvfb (образ `google-search`, мінік; код
репо лежить у `/opt/dtek-fetcher/repo`):

```
docker run -d --name dtek-fetcher --restart unless-stopped \
  --shm-size=256m --security-opt apparmor=unconfined -e DISPLAY=:99 \
  -v /opt/dtek-fetcher:/data \
  -v /opt/dtek-schedule-bot/bridge_ping_token.txt:/secrets/bridge_ping_token.txt:ro \
  google-search:latest tini -- sh -c 'mkdir -p /tmp/.X11-unix && chmod 1777 /tmp/.X11-unix && rm -f /tmp/.X99-lock /tmp/.X11-unix/X99; Xvfb :99 -screen 0 1366x900x24 -nolisten tcp & sleep 1; exec python3 /data/repo/fetch_browser.py'
```

Токен - fine-grained PAT з Contents: read and write на цей репо. Перевірка
без публікації: `DTEK_DRY_RUN=1 DTEK_ONCE=1`. Офлайн-тест розбору сторінки:
`python test_scraper.py`.
