#!/bin/zsh
# HS Premiere Bridge v3.0.0 — Native macOS .app & Drag-and-Drop .dmg Builder (AppKit + WebKit + VideoToolbox Fluid Engine)

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
APP_NAME="HS Premiere Bridge"
BUNDLE_ID="com.hs.premiere.remotebridge.app"

DIST_DIR="$PROJECT_ROOT/dist"
APP_BUNDLE="$DIST_DIR/${APP_NAME}.app"
CONTENTS_DIR="$APP_BUNDLE/Contents"
MACOS_DIR="$CONTENTS_DIR/MacOS"
RESOURCES_DIR="$CONTENTS_DIR/Resources"
PAYLOAD_DIR="$RESOURCES_DIR/payload"
UI_DIR="$RESOURCES_DIR/ui"

echo "[1/6] 기존 빌드 산출물 정리 중..."
rm -rf "$APP_BUNDLE" "$DIST_DIR/${APP_NAME} Installer.dmg" "$DIST_DIR/dmg_staging"
mkdir -p "$MACOS_DIR" "$PROJECT_ROOT/bin" "$PAYLOAD_DIR/server" "$PAYLOAD_DIR/bin" "$PAYLOAD_DIR/cep-extension" "$UI_DIR"

echo "[2/6] 앱 아이콘(AppIcon.icns) 렌더링 중..."
ICON_GEN_BIN="/tmp/hs_icon_gen"
rm -f "$ICON_GEN_BIN"
/usr/bin/clang -O2 -fobjc-arc -framework Cocoa -framework CoreGraphics \
  "$PROJECT_ROOT/macos-app/generate_icon.m" -o "$ICON_GEN_BIN"
"$ICON_GEN_BIN" "$RESOURCES_DIR/AppIcon.icns"
rm -f "$ICON_GEN_BIN"

echo "[3/6] Apple Silicon VideoToolbox Fluid 하드웨어 미디어 엔진 컴파일 중..."
/usr/bin/clang -O3 -fobjc-arc \
  -target arm64-apple-macos13.0 \
  -framework Foundation \
  -framework AVFoundation \
  -framework CoreMedia \
  -framework CoreVideo \
  -framework VideoToolbox \
  -framework AudioToolbox \
  "$PROJECT_ROOT/macos-app/FluidMediaEngine.m" \
  -o "$PROJECT_ROOT/bin/HSPremiereFluidEngine"
chmod 755 "$PROJECT_ROOT/bin/HSPremiereFluidEngine"

echo "[4/6] 네이티브 macOS AppKit 바이너리 컴파일 중..."
/usr/bin/clang -O2 -fobjc-arc \
  -target arm64-apple-macos13.0 \
  -framework Cocoa \
  -framework WebKit \
  "$PROJECT_ROOT/macos-app/NativeBridgeApp.m" \
  -o "$MACOS_DIR/HSPremiereBridge"

echo "[5/6] Info.plist 및 Fluid 스트리밍 서버·프리미어 확장 번들링 중..."
cat > "$CONTENTS_DIR/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>ko</string>
  <key>CFBundleDisplayName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleExecutable</key>
  <string>HSPremiereBridge</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>${BUNDLE_ID}</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>${APP_NAME}</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>3.8.0</string>
  <key>CFBundleVersion</key>
  <string>380</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSNetworkVolumesUsageDescription</key>
  <string>네트워크 스토리지(NAS)에 저장된 Premiere Pro 프로젝트와 미디어 파일을 실시간 스트리밍하고 원격 편집하기 위해 접근 권한이 필요합니다.</string>
  <key>NSRemovableVolumesUsageDescription</key>
  <string>외장 디스크 볼륨에 저장된 Premiere Pro 프로젝트와 미디어 파일을 실시간 스트리밍하기 위해 접근 권한이 필요합니다.</string>
  <key>NSDesktopFolderUsageDescription</key>
  <string>데스크탑 폴더의 Premiere Pro 프로젝트와 편집 소스를 불러오기 위해 접근 권한이 필요합니다.</string>
  <key>NSDocumentsFolderUsageDescription</key>
  <string>문서 폴더의 Premiere Pro 프리셋·단축키 및 프로젝트를 동기화하기 위해 접근 권한이 필요합니다.</string>
  <key>NSDownloadsFolderUsageDescription</key>
  <string>다운로드 폴더의 편집 소스 파일을 불러오기 위해 접근 권한이 필요합니다.</string>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsArbitraryLoads</key>
    <true/>
  </dict>
</dict>
</plist>
EOF

cp -f "$PROJECT_ROOT/macos-app/ui/app_ui.html" "$UI_DIR/app_ui.html"
cp -f "$PROJECT_ROOT/server/"*.py "$PAYLOAD_DIR/server/"
cp -f "$PROJECT_ROOT/bin/HSPremiereFluidEngine" "$PAYLOAD_DIR/bin/HSPremiereFluidEngine"
chmod 755 "$PAYLOAD_DIR/bin/HSPremiereFluidEngine"
if [ -f "$PROJECT_ROOT/bin/cloudflared" ]; then
  cp -f "$PROJECT_ROOT/bin/cloudflared" "$PAYLOAD_DIR/bin/cloudflared"
  chmod 755 "$PAYLOAD_DIR/bin/cloudflared"
fi
cp -R "$PROJECT_ROOT/cep-extension/"* "$PAYLOAD_DIR/cep-extension/"
cp -f "$PROJECT_ROOT/cep-extension/.debug" "$PAYLOAD_DIR/cep-extension/.debug"

/usr/bin/codesign --force --deep --identifier "${BUNDLE_ID}" -r="designated => identifier \"${BUNDLE_ID}\"" --sign - "$APP_BUNDLE"

echo "[6/6] 드래그 앤 드롭 설치용 DMG 패키징 중..."
DMG_STAGING="$DIST_DIR/dmg_staging"
mkdir -p "$DMG_STAGING"
cp -R "$APP_BUNDLE" "$DMG_STAGING/"
ln -s /Applications "$DMG_STAGING/Applications"

/usr/bin/hdiutil create \
  -volname "${APP_NAME}" \
  -srcfolder "$DMG_STAGING" \
  -ov \
  -format UDZO \
  "$DIST_DIR/${APP_NAME} Installer.dmg" >/dev/null

rm -rf "$DMG_STAGING"

echo "빌드 완료:"
echo "  App : $APP_BUNDLE"
echo "  DMG : $DIST_DIR/${APP_NAME} Installer.dmg"
