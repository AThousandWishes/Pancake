#!/bin/bash
# Переходим в папку бота
cd /opt/pancake_bot

# Активируем виртуальное окружение
source venv/bin/activate

# Запускаем файловый сервер в фоне ( skins - папка рядом со скриптом )
python3 file_server.py & python3 main.py
