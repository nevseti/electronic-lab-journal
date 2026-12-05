# Электронный лабораторный журнал

Учебный настольный прототип для Windows. Руководитель выдаёт поручение. Лаборант сохраняет наблюдение, итог и исходный файл. Карточку можно найти по коду партии. Руководитель видит результат рядом с поручением и может получить сводку за период в CSV.

- `app/` — окно Electron и интерфейс на React и TypeScript.
- `backend/` — локальный сервер на Python. Он хранит записи и готовит снимок SQLite для сводки.
- `journal-report/` — модуль Java 21 для подсчёта итогов и экспорта CSV.
- `eval/journal/` — вымышленный исходный лист DEMO-042 и сравнение результатов Python и Java.

Ручной ввод, поиск по карточкам и сводка работают без ключа модели. Для помощи модели используйте свой OpenAI-совместимый адрес и ключ в настройках модели. По умолчанию указан адрес локального сервера.

## Сборка и запуск

Нужны Windows x64, Python 3.12, Node.js 20 или новее и JDK 21. Команды выполняются из корня проекта в PowerShell. Первый шаг скачивает зависимости и модели.

```powershell
py -3.12 build/make_runtime.py
Set-Location app
npm ci
npm run dist
```

Переносимая сборка появится в папке `release/`. Запустите EXE и откройте «Лабораторный журнал». При первом запуске приложение развернёт встроенную среду.

## Проверка журнала

Чтобы проверить сборку, из папки `app/` выполните:

```powershell
node scripts/smoke.mjs ../release/AgentRAG.exe --scenario journal
```

Сценарий запускает сборку с отдельной тестовой папкой данных, создаёт поручения, проверяет сохранение и скачивание исходного листа, повторный запуск и выгрузку сводки.

Для тестов Python выполните из корня проекта:

```powershell
build/runtime/python/python.exe -m venv --system-site-packages backend/.venv
backend/.venv/Scripts/python.exe -m pip install -r backend/requirements-dev.txt
Push-Location backend
.venv/Scripts/python.exe -m pytest
Pop-Location
backend/.venv/Scripts/python.exe -m pytest eval/journal/test_procedural_report.py
```
