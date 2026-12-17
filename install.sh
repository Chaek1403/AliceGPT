#!/usr/bin/env bash
# Запуск из терминала: bash install.sh [--check]
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
root=$(pwd -P)
die() { printf 'Ошибка: %s\n' "$*" >&2; exit 1; }
pause_step() {
    local reply
    read -r -p 'Enter — продолжить, q — выйти: ' reply || exit 1
    case "$reply" in q|Q|й|Й) exit 0 ;; esac
}
confirm() {
    local reply
    read -r -p "$1 [д/Н] " reply || exit 1
    case "$reply" in д|Д|да|Да|y|Y|yes) return 0 ;; *) return 1 ;; esac
}
case "${1:-}" in
    --check) check_only=1 ;;
    '') check_only=0 ;;
    -h|--help) echo 'bash install.sh — мастер настройки. bash install.sh --check — проверка без записи.'; exit 0 ;;
    *) die 'Неизвестный параметр. Используй bash install.sh --help' ;;
esac
(( $# <= 1 )) || die 'Лишние параметры.'
(( EUID != 0 )) || die 'Запусти от обычного пользователя без sudo.'
[[ $OSTYPE == linux* ]] || die 'Поддерживается Linux.'
printf '\nAliceGPT • мастер настройки для Arch Linux с KDE Plasma\nПапка проекта: %s\n' "$root"
echo 'Мастер не скачивает пакеты и не меняет настройки Bluetooth или системного звука.'
echo 'Оставь проект в этой папке, если планируешь включить автозапуск.'
if [[ ! -e /etc/arch-release || ${XDG_CURRENT_DESKTOP:-} != *KDE* ]]; then
    echo 'Не удалось подтвердить Arch Linux с KDE. Другие окружения не проверены.'
fi

prerequisites() {
    local cmd browser='' missing=0
    for cmd in python3 bluetoothctl pactl paplay pw-cli pw-dump; do
        if ! command -v "$cmd" >/dev/null; then
            echo "Не найдено: $cmd"
            missing=1
        fi
    done
    for cmd in chromium chromium-browser google-chrome google-chrome-stable brave brave-browser; do
        if command -v "$cmd" >/dev/null; then browser=$cmd; break; fi
    done
    if [[ -z $browser ]]; then echo 'Не найден Chromium или Chrome.'; missing=1
    else echo "Браузер: $browser"; fi
    command -v playerctl >/dev/null || echo 'Без playerctl команды медиаплеера недоступны.'
    if (( missing )); then
        echo 'Для Arch с настроенным PipeWire проверь пакеты python, chromium, bluez, bluez-utils, pipewire, pipewire-pulse и libpulse.'
        echo 'Установи недостающее самостоятельно в другом терминале. См. SETUP.md.'
        return 1
    fi
    if [[ -z ${DISPLAY:-}${WAYLAND_DISPLAY:-} ]]; then
        echo 'Открой терминал в графической сессии рабочего стола.'
        return 1
    fi
    pactl info >/dev/null || { echo 'Нет связи с аудиосервером PipeWire/PulseAudio.'; return 1; }
}

inspect_project() {
    python3 -IB - "$1" <<'PY'
import json, re, sys
from pathlib import Path

if sys.version_info < (3, 10):
    sys.exit("Нужен Python 3.10 или новее.")
for name in ("cli.py", "config.py", "server.py", "browser_ctl.py", "audio_bt.py",
             "agent_bridge.py", "smarthome.py", "media_ctl.py",
             "tools/app_ctl.py", "tools/sys_info.py", "tools/power_ctl.py"):
    compile(Path(name).read_bytes(), name, "exec")
manifest = json.loads(Path("extension/manifest.json").read_text())
for name in [manifest["background"]["service_worker"]] + [
        name for item in manifest["content_scripts"] for name in item["js"]]:
    if not (Path("extension") / name).is_file():
        sys.exit("Не найден файл расширения: " + name)
local = Path("config.local.json")
if local.is_symlink() or Path("data").is_symlink():
    sys.exit("Проверь ссылки config.local.json и data перед настройкой.")
cfg = json.loads((local if local.exists() else Path("config.example.json")).read_text())
if not isinstance(cfg, dict):
    sys.exit("Настройки должны быть объектом JSON.")
if cfg.get("host", "127.0.0.1") != "127.0.0.1" or cfg.get("port", 8765) != 8765:
    sys.exit("Мастер рассчитан на 127.0.0.1:8765. Проверь адрес и порт.")
if sys.argv[1] == "configured":
    if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", str(cfg.get("station_mac", ""))):
        sys.exit("Нужно настроить адрес Станции. Запусти bash install.sh.")
    for key in ("bt_sink", "mic_source"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            sys.exit("Не заполнено поле " + key)
print("Синтаксис Python, файлы расширения и структура настроек проверены.")
PY
}

echo 'Шаг 1 из 5. Проверка окружения'
if (( check_only )); then
    status=0
    prerequisites || status=1
    if command -v python3 >/dev/null; then inspect_project configured || status=1; fi
    echo 'Проверка завершена. Браузер, сервер и воспроизведение звука не запускались.'
    exit "$status"
fi
[[ -t 0 && -t 1 ]] || die 'Нужен интерактивный терминал.'
until prerequisites; do pause_step; done
inspect_project initial
if [[ -n ${BRIDGE_PORT:-}${STATION_MAC:-}${BT_SINK:-}${MIC_SOURCE:-} ]]; then
    die 'Переменные BRIDGE_PORT, STATION_MAC, BT_SINK или MIC_SOURCE перекрывают файл. Открой терминал без них.'
fi

echo 'Шаг 2 из 5. Колонка и микрофон'
echo 'В KDE открой Bluetooth, выполни сопряжение со Станцией и подключи её.'
echo 'В настройках звука проверь, что видны колонка и микрофон компьютера.'
echo 'Если мост уже работает, останови его перед настройкой.'
pause_step
choose_device() {
    local title=$1 line answer
    shift
    local -a lines=("$@")
    printf '\n%s\n' "$title"
    local i=0
    for line in "${lines[@]}"; do
        i=$((i+1))
        printf '  %d) %s\n' "$i" "$line"
    done
    while true; do
        read -r -p 'Номер, r — обновить все списки, q — выйти: ' answer || exit 1
        case "$answer" in q|Q) exit 0 ;; r|R) return 1 ;; esac
        if [[ $answer =~ ^[1-9][0-9]{0,4}$ ]] && (( answer <= i )); then
            selected=${lines[answer-1]}
            return 0
        fi
        echo 'Введи номер из списка или r.'
    done
}
while true; do
    mapfile -t stations < <(LC_ALL=C bluetoothctl devices | awk '$1=="Device" {sub(/^Device /,""); print}')
    choose_device 'Выбери Станцию' "${stations[@]}" || continue
    mac=${selected%% *}
    [[ $mac =~ ^([[:xdigit:]]{2}:){5}[[:xdigit:]]{2}$ ]] || die 'Некорректный адрес Bluetooth.'
    mapfile -t sinks < <(pactl list short sinks | awk -v addr="${mac//:/_}" 'index(tolower($2),tolower(addr)) {print $2}')
    if (( ! ${#sinks[@]} )); then
        echo 'Не вижу аудиовыход выбранной Станции. Проверь подключение и профиль A2DP в KDE.'
        pause_step
        continue
    fi
    choose_device 'Выбери выход Станции' "${sinks[@]}" || continue
    sink=$selected
    mapfile -t sources < <(pactl list short sources | awk '$2 !~ /\.monitor$/ && NF>=2 {print $2}')
    choose_device 'Выбери микрофон компьютера' "${sources[@]}" || continue
    mic=$selected
    printf 'Станция: %s\nВыход: %s\nМикрофон: %s\n' "$mac" "$sink" "$mic"
    if confirm 'Всё верно?'; then break; fi
done
if [[ -e config.local.json ]]; then
    echo 'Сохраню остальные параметры и сделаю резервную копию в data/.'
fi
confirm 'Записать выбранные устройства в config.local.json?' || exit 0
python3 -IB - "$mac" "$sink" "$mic" <<'PY'
import json, os, sys, tempfile
from pathlib import Path

path = Path("config.local.json")
data = Path("data")
if path.is_symlink() or data.is_symlink():
    sys.exit("Отказ от записи через символическую ссылку.")
data.mkdir(mode=0o700, exist_ok=True)
old = path.read_bytes() if path.exists() else None
cfg = json.loads(old if old is not None else Path("config.example.json").read_bytes())
cfg.update(zip(("station_mac", "bt_sink", "mic_source"), sys.argv[1:]))
if old is not None:
    with tempfile.NamedTemporaryFile(dir=data, prefix="config.local.", suffix=".bak", delete=False) as backup:
        backup.write(old)
        print("Резервная копия:", Path(backup.name).relative_to(Path.cwd()))
with tempfile.NamedTemporaryFile(dir=".", prefix="config.local.", delete=False, mode="w", encoding="utf-8") as out:
    json.dump(cfg, out, ensure_ascii=False, indent=2)
    out.write("\n")
os.replace(out.name, path)
PY
inspect_project configured
echo 'Шаг 3 из 5. Вход в ChatGPT'
echo 'Откроется отдельный профиль браузера с автоматическим доступом к микрофону.'
echo 'Войди на chatgpt.com. В настройках персонализации открой пользовательские инструкции.'
echo 'Сохрани прежний текст и добавь правила из раздела «Как я настроил ChatGPT для колонки» в SETUP.md.'
echo 'Без Antigravity в пункте 5 оставь только завершение звонка и убери пункт 6.'
echo 'Сохрани изменения и закрой окно. Для первой проверки начни новый голосовой чат.'
if confirm 'Открыть браузер для входа?'; then python3 cli.py login; fi
echo 'Перед продолжением убедись, что вход выполнен и окно закрыто.'
pause_step

echo 'Шаг 4 из 5. Проверка звука'
echo 'Убавь громкость Станции. При проверке прозвучит короткий сигнал.'
if confirm 'Воспроизвести сигнал на Станции?'; then
    until python3 cli.py test-bt; do
        echo 'Проверь Bluetooth и выбранный выход. Для повторной настройки выйди и запусти мастер заново.'
        pause_step
    done
    echo 'Убедись, что сигнал прозвучал именно на Станции.'
    pause_step
fi
echo 'При звонке по умолчанию громкость колонки будет 100%, потока браузера — 150%.'
echo 'Чтобы уменьшить громкость до первого звонка, измени config.local.json по примеру из SETUP.md.'
pause_step

echo 'Шаг 5 из 5. Запуск сервера'
echo 'Можно запускать сервер вручную или включить пользовательскую службу systemd.'
echo 'Служба будет запускаться при входе в графическую сессию. Существующую службу мастер не заменяет.'
if confirm 'Установить службу, включить автозапуск и запустить сервер сейчас?'; then
    command -v systemctl >/dev/null || die 'Нет systemctl. Используй python3 cli.py serve.'
    systemctl --user show-environment >/dev/null || die 'Недоступен пользовательский systemd.'
    unit_dir=${XDG_CONFIG_HOME:-"$HOME/.config"}/systemd/user
    unit=$unit_dir/alice-gpt.service
    if [[ -e $unit || -L $unit ]] || systemctl --user cat alice-gpt.service >/dev/null 2>&1; then
        die 'Служба alice-gpt.service уже существует. Она оставлена без изменений.'
    fi
    [[ -x /usr/bin/python3 ]] || die 'Не найден /usr/bin/python3 для службы.'
    mkdir -p -- "$unit_dir"
    python3 -IB - "$unit" <<'PY'
import os, sys
from pathlib import Path

root = str(Path.cwd())
if any(c in root for c in '\n\r\t"\\'):
    sys.exit("Для службы выбери путь без кавычек, обратных слешей и управляющих символов.")
text = Path("alice-gpt.service").read_text()
text = text.replace("WorkingDirectory=%h/AliceGPT", "WorkingDirectory=" + root.replace("%", "%%"))
text = text.replace("ExecStart=/usr/bin/python3 %h/AliceGPT/cli.py serve", "ExecStart=/usr/bin/python3 cli.py serve")
if "%h/AliceGPT" in text or "ExecStart=/usr/bin/python3 cli.py serve" not in text:
    sys.exit("Проверь шаблон alice-gpt.service.")
with open(sys.argv[1], "x", encoding="utf-8") as unit:
    unit.write(text)
PY
    systemctl --user daemon-reload
    systemctl --user enable --now alice-gpt.service
    systemctl --user is-active --quiet alice-gpt.service || die 'Проверь systemctl --user status alice-gpt.service'
    echo 'Служба запущена. Для отключения: systemctl --user disable --now alice-gpt.service'
else
    printf 'Для ручного запуска выполни в папке проекта: python3 cli.py serve\n'
fi
echo 'После запуска сервера открой в SETUP.md раздел «Первый запуск» и выполни проверку звонка.'
echo 'После сигнала скажи «Ася, ты меня слышишь?», затем «Ася, давай закончим разговор».'
echo 'Ожидаемый ответ — «Кладу трубку». После него звонок должен завершиться.'
echo 'Навык, умный дом и внешний HTTPS мастер не настраивает. Не открывай весь порт 8765 в интернет.'
