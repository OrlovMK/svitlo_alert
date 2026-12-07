# svitlo_alert

Telegram-бот, що попереджає про зміну зон у графіку відключень АТ «Миколаївобленерго»
([off.energy.mk.ua](https://off.energy.mk.ua/)). Специфікація: [docs/SPEC.md](docs/SPEC.md).

## Як працює

- Під час запуску й кожні 15 хв (00:00, 00:15, 00:30, …) бот читає графік з API сайту
  та зберігає останню версію в `data/schedule_cache.json`.
- Раз на хвилину перевіряє канал [@mk_energy_ua](https://t.me/mk_energy_ua). Коли там з'являється
  новий запис, графік перечитується одразу і ще раз через 5 хв.
- Кольори зон узяті з легенди сайту: 🟢 «Є світло», 🟡 «Електропостачання можливе»,
  🔴 «Заплановане/Актуальне відключення».
- За обрану кількість хвилин до зміни зони користувач отримує повідомлення:
  - 🟢→🟡: попередження про жовту зону з часом;
  - 🟡→🔴 (і 🟢→🔴): попередження про відключення;
  - 🔴→🟡, 🟡→🟢 (і 🔴→🟢): «можливе світло»;
  - колір не змінюється: нічого.

## Команди бота

| Команда | Дія |
|---|---|
| `/start` | підписатися: обрати групу та час попередження |
| `/status` | поточна зона, наступна зміна та графік на сьогодні |
| `/group` | змінити групу |
| `/time` | змінити, за скільки хвилин попереджати (5/10/15/30/60/90) |
| `/stop` | відписатися (налаштування видаляються) |

## Запуск

Потрібен Python 3.10+.

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows; на Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env          # Linux: cp .env.example .env
# впишіть у .env токен бота від @BotFather
python main.py
```

Тести: `python -m unittest discover -s tests -t .`

Після запуску відкрийте бота в Telegram і надішліть `/start`. Зупинити бота — `Ctrl+C`.

На Windows у PowerShell активація середовища — `.venv\Scripts\Activate.ps1`. Якщо PowerShell
забороняє виконання скриптів, один раз виконайте:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

Можна й без активації: `.venv\Scripts\python.exe main.py`.

## Автозапуск під час увімкнення ПК (Windows)

Бот має запускатися з папки проєкту — там він шукає `.env` і `data\`.

> ⚠️ Бот має працювати **лише в одному екземплярі**: два запуски з тим самим токеном дають
> помилку `TelegramConflictError`. Перед налаштуванням автозапуску закрийте вже запущеного бота.

### Спосіб 1 — папка «Автозавантаження» (простий)

Бот стартує після входу в Windows у звичайному вікні консолі, журнал видно у вікні.

1. Створіть у папці проєкту файл `start_bot.bat`:
   ```bat
   @echo off
   cd /d "%~dp0"
   .venv\Scripts\python.exe main.py
   ```
2. `Win+R` → `shell:startup` → Enter.
3. Покладіть у відкриту папку **ярлик** на `start_bot.bat`
   (правою кнопкою по файлу → «Створити ярлик», перенесіть ярлик туди).

Мінуси: закриття вікна зупиняє бота; після падіння він сам не перезапускається.

### Спосіб 2 — Планувальник завдань (без вікна, з автоперезапуском)

Виконайте в PowerShell **з папки проєкту**:

```powershell
$dir = (Get-Location).Path
$action   = New-ScheduledTaskAction -Execute "$dir\.venv\Scripts\pythonw.exe" -Argument "main.py" -WorkingDirectory $dir
$trigger  = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$trigger.Delay = "PT1M"   # зачекати 1 хв, поки з'явиться інтернет
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit 0 -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "svitlo_alert" -Action $action -Trigger $trigger -Settings $settings
```

- `pythonw.exe` запускає Python без вікна консолі;
- якщо бот завершиться з помилкою, Windows перезапускатиме його щохвилини.

Керування завданням (або мишкою: `Win+R` → `taskschd.msc`):

```powershell
Start-ScheduledTask   -TaskName svitlo_alert                     # запустити зараз
Stop-ScheduledTask    -TaskName svitlo_alert                     # зупинити
Unregister-ScheduledTask -TaskName svitlo_alert -Confirm:$false  # видалити
```

Мінус: без вікна журнал бота ніде не зберігається.
