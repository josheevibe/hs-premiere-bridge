#!/bin/zsh
# HS Premiere Bridge — GitHub Releases 원클릭 빌드 및 자동 발행 스크립트
# 사용법:
#   ./scripts/publish_github_release.sh [owner/repo]

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO="${1:-${HS_BRIDGE_GITHUB_REPO:-josheevibe/hs-premiere-bridge}}"
TOKEN_FILE="$HOME/.hs_premiere_remote_bridge/github_publish_token"

if [ -z "$GITHUB_TOKEN" ] && [ -f "$TOKEN_FILE" ]; then
  export GITHUB_TOKEN="$(tr -d ' \r\n' < "$TOKEN_FILE")"
fi

echo "[1/3] 최신 macOS .app 및 .dmg 빌드 중..."
"$SCRIPT_DIR/build_macos_app.sh"

APP_BUNDLE="$PROJECT_ROOT/dist/HS Premiere Bridge.app"
VER="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$APP_BUNDLE/Contents/Info.plist")"
TAG="v${VER}"
ZIP_FILE="$PROJECT_ROOT/dist/HS-Premiere-Bridge-macOS-${TAG}.zip"
DMG_SRC="$PROJECT_ROOT/dist/HS Premiere Bridge Installer.dmg"
DMG_FILE="$PROJECT_ROOT/dist/HS-Premiere-Bridge-Installer-${TAG}.dmg"

echo "[2/3] 자동 업데이트용 서명 보존 ZIP 및 DMG 패키지 준비 중 ($TAG)..."
rm -f "$ZIP_FILE" "$DMG_FILE"
/usr/bin/ditto -c -k --sequesterRsrc --keepParent "$APP_BUNDLE" "$ZIP_FILE"
cp -f "$DMG_SRC" "$DMG_FILE"

echo "[3/3] GitHub Releases (${REPO} @ ${TAG}) 업로드 중..."
if command -v gh >/dev/null 2>&1; then
  gh release delete "$TAG" --repo "$REPO" --yes >/dev/null 2>&1 || true
  gh release create "$TAG" "$ZIP_FILE" "$DMG_FILE" \
    --repo "$REPO" \
    --title "HS Premiere Bridge ${TAG}" \
    --notes "HS Premiere Bridge ${TAG} macOS 자동 업데이트 공식 릴리스"
  echo "GitHub Release 발행 완료: https://github.com/${REPO}/releases/tag/${TAG}"
  exit 0
fi

if [ -z "$GITHUB_TOKEN" ]; then
  echo "오류: GITHUB_TOKEN 또는 $TOKEN_FILE 파일이 없습니다."
  exit 1
fi

python3 - "$REPO" "$TAG" "$ZIP_FILE" "$DMG_FILE" <<'PY'
import json, os, ssl, sys, urllib.parse, urllib.request
from pathlib import Path

repo, tag, zip_p, dmg_p = sys.argv[1], sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
token = os.environ["GITHUB_TOKEN"].strip()
cafile = "/etc/ssl/cert.pem"
ctx = ssl.create_default_context(cafile=cafile) if os.path.isfile(cafile) else ssl.create_default_context()

headers = {
    "Authorization": f"Bearer {token}",
    "Accept": "application/vnd.github+json",
    "User-Agent": "HSPremiereBridgePublisher/3.1",
}

def req_json(url, method="GET", payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    h = dict(headers)
    if data is not None:
        h["Content-Type"] = "application/json; charset=utf-8"
    r = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(r, timeout=45, context=ctx) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else {}

release_notes = (
    f"## HS Premiere Bridge {tag} — 타임라인 컷 시작점 선행 웜업 & 2레인 재생 QoS 스케줄러\n\n"
    "- **타임라인 컷 시작점(Cut In-Point GOP) 시간순 선행 웜업:** `.prproj` 시퀀스(직접 컷·멀티캠 선택 트랙·상위 가시 트랙 필터)에서 실제 재생되는 모든 컷 전환 시작 지점을 시간순으로 선행 인코딩하여 장시간 촬영본 깊은 타임코드 진입 스파이크 제거\n"
    "- **2레인 QoS 하드웨어 워커 격리 & 충돌 우회(Collision Failover):** 본편 연속 재생 전용 워커 레인(`play`/`pf`)과 빈(Bin) 포스터 썸네일·오디오·백그라운드 웜업 보조 레인(`probe`/`prewarm`)을 물리 격리하고 동시 컷 전환 시 유휴 재생 워커로 자동 우회\n"
    "- **초고속 미디어 리링크 일괄 번들 & 호스트 피크파일(`.pek`) 무다운로드 자동 연결 포함**\n"
)

try:
    rel = req_json(f"https://api.github.com/repos/{repo}/releases/tags/{tag}")
except Exception:
    rel = req_json(
        f"https://api.github.com/repos/{repo}/releases",
        method="POST",
        payload={
            "tag_name": tag,
            "target_commitish": "main",
            "name": f"HS Premiere Bridge {tag}",
            "body": release_notes,
            "draft": False,
            "prerelease": False,
        },
    )

upload_tmpl = rel["upload_url"].split("{")[0]
for a in rel.get("assets", []):
    if a["name"] in {zip_p.name, dmg_p.name}:
        req_json(f"https://api.github.com/repos/{repo}/releases/assets/{a['id']}", method="DELETE")

for fpath, ctype in ((zip_p, "application/zip"), (dmg_p, "application/x-apple-diskimage")):
    q = urllib.parse.urlencode({"name": fpath.name})
    up_headers = dict(headers)
    up_headers["Content-Type"] = ctype
    raw_bytes = fpath.read_bytes()
    up_headers["Content-Length"] = str(len(raw_bytes))
    r = urllib.request.Request(f"{upload_tmpl}?{q}", data=raw_bytes, headers=up_headers, method="POST")
    with urllib.request.urlopen(r, timeout=300, context=ctx) as resp:
        resp.read()
    print(f"  업로드 완료: {fpath.name} ({len(raw_bytes)/(1024*1024):.1f} MB)")

print(f"GitHub Release 발행 완료: {rel.get('html_url')}")
PY
