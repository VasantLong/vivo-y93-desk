#!/usr/bin/env bash
# 维护 vivo Y93 无线 ADB；把副屏页面/状态推到手机本地文件；Via 打开本地页面
set -u

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
ADB="$HOME/.local/bin/adb"
PHONE_PORT="${PHONE_ADB_PORT:-5555}"
DEFAULT_IP="${PHONE_IP:-192.168.3.8}"
IP_FILE="$APP_DIR/phone.ip"
DEV_FILE="$APP_DIR/phone.device"
REMOTE_DIR="/sdcard/Android/data/mark.via/files/y93"
URL="file://${REMOTE_DIR}/index.html"
QUIET=0
RELAUNCH=0
# 睡觉时段（默认 23:00–07:00，可由 sleep.conf 的 Y93_SLEEP_START / Y93_SLEEP_END 覆盖）
SLEEP_CONF="$APP_DIR/sleep.conf"
if [ -f "$SLEEP_CONF" ]; then . "$SLEEP_CONF"; fi
SLEEP_START="${Y93_SLEEP_START:-23:00}"
SLEEP_END="${Y93_SLEEP_END:-07:00}"
in_sleep_window() {
  local now start end
  now="$(date +%H%M)"
  start="${SLEEP_START/:/}"
  end="${SLEEP_END/:/}"
  now=$((10#$now)); start=$((10#$start)); end=$((10#$end))
  if [ "$start" -le "$end" ]; then
    [ "$now" -ge "$start" ] && [ "$now" -lt "$end" ]
  else
    [ "$now" -ge "$start" ] || [ "$now" -lt "$end" ]
  fi
}
for arg in "$@"; do
  case "$arg" in
    --quiet) QUIET=1 ;;
    --relaunch) RELAUNCH=1 ;;
  esac
done

log() { [ "$QUIET" = "1" ] || echo "[y93] $*"; }

list_serials() {
  "$ADB" devices 2>/dev/null | awk 'NR>1 && $2=="device" {print $1}'
}

USB="$(list_serials | awk '$0 !~ /:/ {print; exit}')"
WIFI_IP=""
if [ -f "$IP_FILE" ]; then
  WIFI_IP="$(cat "$IP_FILE" 2>/dev/null || true)"
fi
[ -n "$WIFI_IP" ] || WIFI_IP="$DEFAULT_IP"
WIFI_SERIAL="${WIFI_IP}:${PHONE_PORT}"

# 有 USB 时刷新手机 IP / 确保无线 ADB 已开启（adb tcpip 5555）
if [ -n "$USB" ]; then
  TCP_PORT="$("$ADB" -s "$USB" shell getprop service.adb.tcp.port 2>/dev/null | tr -d '\r')"
  if [ "$TCP_PORT" != "$PHONE_PORT" ]; then
    log "开启无线 ADB（tcpip $PHONE_PORT）"
    "$ADB" -s "$USB" tcpip "$PHONE_PORT" >/dev/null 2>&1 || true
    sleep 2
  fi
  LOG_IP="$("$ADB" -s "$USB" shell "ip -4 addr show wlan0 2>/dev/null | grep -o 'inet [0-9.]*' | head -1 | cut -d' ' -f2" 2>/dev/null | tr -d '\r')"
  if [ -n "$LOG_IP" ]; then
    printf '%s\n' "$LOG_IP" > "$IP_FILE"
    WIFI_IP="$LOG_IP"
    WIFI_SERIAL="${WIFI_IP}:${PHONE_PORT}"
  fi
fi

# 无线能连就优先用无线，否则回落 USB
if ! list_serials | grep -qx "$WIFI_SERIAL"; then
  "$ADB" connect "$WIFI_SERIAL" >/dev/null 2>&1 || true
  sleep 1
fi
if list_serials | grep -qx "$WIFI_SERIAL"; then
  DEV="$WIFI_SERIAL"
else
  DEV="$USB"
fi
if [ -z "$DEV" ] || ! list_serials | grep -qx "$DEV"; then
  log "离线：$WIFI_SERIAL 不可达"
  exit 1
fi
printf '%s\n' "$DEV" > "$DEV_FILE"

# 睡觉时段：熄屏并阻止 60s 轮询唤醒（stay_on/超时先关）
if in_sleep_window; then
  "$ADB" -s "$DEV" shell "settings put global stay_on_while_plugged_in 0; settings put system screen_off_timeout 30000" >/dev/null 2>&1 || true
  POWER="$("$ADB" -s "$DEV" shell 'dumpsys power | grep "Display Power: state=" | head -1' 2>/dev/null)"
  if printf '%s' "$POWER" | grep -q 'state=ON'; then
    "$ADB" -s "$DEV" shell 'input keyevent 223' >/dev/null 2>&1 || true
    log "睡觉时段：熄屏"
  fi
  log "在线（睡觉时段，熄屏）：$DEV"
  exit 0
fi

# 推送页面与当前状态到手机本地（Via 可直接读取自己的 Android/data 目录）
"$ADB" -s "$DEV" shell "mkdir -p $REMOTE_DIR" >/dev/null 2>&1 || true
"$ADB" -s "$DEV" push "$APP_DIR/index.html" "$REMOTE_DIR/index.html" >/dev/null 2>&1 || true

# 屏幕常亮/亮度/横屏/沉浸栏（幂等；ROTATION=1 为默认横屏，可 Y93_ROTATION=3 反向）
ROTATION="${Y93_ROTATION:-1}"
"$ADB" -s "$DEV" shell "settings put global stay_on_while_plugged_in 7; settings put system screen_off_timeout 2147483647; settings put system screen_brightness_mode 0; settings put system screen_brightness 80; settings put system accelerometer_rotation 0; settings put system user_rotation $ROTATION; settings put global policy_control immersive.full=mark.via" >/dev/null 2>&1 || true

NEED_LAUNCH=$RELAUNCH
STATE="$("$ADB" -s "$DEV" shell 'dumpsys power | grep "Display Power: state=" | head -1; dumpsys window | grep "mCurrentFocus" | head -1' 2>/dev/null)"
if ! printf '%s' "$STATE" | grep -q 'state=ON'; then
  "$ADB" -s "$DEV" shell 'input keyevent 224' >/dev/null 2>&1 || true
  sleep 1
  "$ADB" -s "$DEV" shell 'input keyevent 82' >/dev/null 2>&1 || true
  "$ADB" -s "$DEV" shell 'wm dismiss-keyguard' >/dev/null 2>&1 || true
  NEED_LAUNCH=1
fi
if ! printf '%s' "$STATE" | grep -q 'mark.via'; then
  NEED_LAUNCH=1
fi

if [ "$NEED_LAUNCH" = "1" ]; then
  log "打开副屏页面 $URL"
  "$ADB" -s "$DEV" shell 'am force-stop mark.via' >/dev/null 2>&1 || true
  "$ADB" -s "$DEV" shell "am start -a android.intent.action.VIEW -c android.intent.category.BROWSABLE -c android.intent.category.DEFAULT -d '$URL' -n mark.via/.Shell" >/dev/null 2>&1 || true
fi
log "在线：$DEV"
