@echo off
REM Roda o Flight Hunter Bot e guarda o log em logs\bot.log
cd /d "%~dp0"
if not exist logs mkdir logs
REM Sem isto, os emojis do log quebram o Python quando a saida vai para arquivo
set PYTHONUTF8=1
echo ==== %date% %time% ==== >> logs\bot.log
python bot.py >> logs\bot.log 2>&1
 