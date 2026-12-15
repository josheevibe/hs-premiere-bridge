#!/bin/zsh
# HS Premiere Bridge v3.0.0 — macOS 원클릭 설치 스크립트 (호스트 본체 & 리모트 맥북 공용)
# 사용법:
#   호스트 본체 맥 설치 (상시 백그라운드 데몬 포함): ./scripts/install_mac.sh --host
#   리모트 클라이언트 맥북 설치                  : ./scripts/install_mac.sh --remote

set -e

ROLE="host"
INSTALL_LAUNCHD="1"

for arg in "$@"; do
  case "$arg" in
    --host)
      ROLE="host"
      ;;
    --remote)
      ROLE="remote"
      INSTALL_LAUNCHD="0"
      ;;
    --no-daemon)
      INSTALL_LAUNCHD="0"
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

CEP_TARGET_DIR="$HOME/Library/Application Support/Adobe/CEP/extensions/com.hs.premiere.remotebridge"
APP_HOME_DIR="$HOME/.hs_premiere_remote_bridge"

echo "========================================================"
echo "HS Premiere Bridge v3.2.0 설치 시작 (모드: $ROLE)"
echo "========================================================"

# 1. 전 버전 Premiere Pro (CC 2018 ~ 2027+) CEP 확장 로드 허용 (CSXS.8 ~ CSXS.14)
echo "[1/4] Adobe CEP 확장 서명 디버그 모드(CSXS 8~14) 활성화 중..."
for ver in 8 9 10 11 12 13 14; do
  defaults write "com.adobe.CSXS.${ver}" PlayerDebugMode 1
done

# 2. 레거시 v2 모듈 정리 및 v3.0 Fluid 백엔드·미디어 엔진 복사 (기존 users.json 보존)
echo "[2/4] Fluid 스트리밍 엔진 및 외부 보안 터널 바이너리 설치 중..."
mkdir -p "$APP_HOME_DIR/server" "$APP_HOME_DIR/bin"
rm -f "$APP_HOME_DIR/server/"*.py
cp -f "$PROJECT_ROOT/server/"*.py "$APP_HOME_DIR/server/"
chmod +x "$APP_HOME_DIR/server/"*.py

if [ -f "$PROJECT_ROOT/bin/HSPremiereFluidEngine" ]; then
  cp -f "$PROJECT_ROOT/bin/HSPremiereFluidEngine" "$APP_HOME_DIR/bin/HSPremiereFluidEngine"
  chmod 755 "$APP_HOME_DIR/bin/HSPremiereFluidEngine"
fi
if [ -f "$PROJECT_ROOT/bin/cloudflared" ]; then
  cp -f "$PROJECT_ROOT/bin/cloudflared" "$APP_HOME_DIR/bin/cloudflared"
  chmod 755 "$APP_HOME_DIR/bin/cloudflared"
fi

# 3. Premiere Pro 사용자 CEP 확장 패널 설치 (sudo 불필요)
echo "[3/4] Premiere Pro 컴패니언 CEP 패널 설치 중..."
mkdir -p "$HOME/Library/Application Support/Adobe/CEP/extensions"
rm -rf "$CEP_TARGET_DIR"
mkdir -p "$CEP_TARGET_DIR/backend"
cp -R "$PROJECT_ROOT/cep-extension/"* "$CEP_TARGET_DIR/"
cp -f "$PROJECT_ROOT/cep-extension/.debug" "$CEP_TARGET_DIR/.debug"
cp -f "$PROJECT_ROOT/server/"*.py "$CEP_TARGET_DIR/backend/"

echo "{\"default_role\": \"${ROLE}\"}" > "$APP_HOME_DIR/install_role.json"

# 4. 호스트 모드일 경우 macOS 재부팅 시에도 자동 켜지는 LaunchAgent 등록
if [ "$ROLE" = "host" ] && [ "$INSTALL_LAUNCHD" = "1" ]; then
  echo "[4/4] 호스트 상시 백그라운드 데몬(LaunchAgent) 등록 중..."
  PLIST_PATH="$HOME/Library/LaunchAgents/com.hs.premiere.remotebridge.host.plist"
  mkdir -p "$HOME/Library/LaunchAgents"
  APP_EXEC="/Applications/HS Premiere Bridge.app/Contents/MacOS/HSPremiereBridge"
  if [ -x "$APP_EXEC" ]; then
    cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.hs.premiere.remotebridge.host</string>
  <key>AssociatedBundleIdentifiers</key>
  <string>com.hs.premiere.remotebridge.app</string>
  <key>ProgramArguments</key>
  <array>
    <string>${APP_EXEC}</string>
    <string>--run-daemon</string>
    <string>host</string>
    <string>19765</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${APP_HOME_DIR}/host_daemon.out.log</string>
  <key>StandardErrorPath</key>
  <string>${APP_HOME_DIR}/host_daemon.err.log</string>
</dict>
</plist>
EOF
  else
    cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.hs.premiere.remotebridge.host</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>${APP_HOME_DIR}/server/bridge_daemon.py</string>
    <string>--mode</string>
    <string>host</string>
    <string>--port</string>
    <string>19765</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${APP_HOME_DIR}/host_daemon.out.log</string>
  <key>StandardErrorPath</key>
  <string>${APP_HOME_DIR}/host_daemon.err.log</string>
</dict>
</plist>
EOF
  fi
  launchctl unload "$PLIST_PATH" >/dev/null 2>&1 || true
  /usr/sbin/lsof -ti tcp:19765 | xargs kill -9 2>/dev/null || true
  sleep 0.3
  launchctl load "$PLIST_PATH"
  echo "   -> 호스트 Fluid 서버 자동 실행됨: http://127.0.0.1:19765"
else
  echo "[4/4] 리모트 클라이언트 구성 완료 (앱 또는 Premiere 확장 실행 시 로컬 에이전트 자동 기동)"
fi

echo ""
echo "설치가 완료되었습니다."
echo "========================================================"
