#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HS Premiere Bridge v3.1.0 — Dual-Source Commercial OTA Auto-Update Manager (`update_manager.py`)

지원 업데이트 채널 (별도 클라우드 서버 불필요):
1) 호스트 본체 맥 직결 배포 (`host_p2p`):
   - 호스트 맥의 `/Applications/HS Premiere Bridge.app`이 업데이트되면 `ditto`로 서명·권한을 보존한 `.app.zip` 패키지를 자동 캐싱.
   - 리모트 맥북에서 앱을 실행하면 Tailscale P2P 또는 외부 보안 터널을 통해 새 버전을 즉시 감지하고 `.dmg` 수동 복사 없이 원클릭 교체·재실행.
2) GitHub Releases 공식 연동 (`github`):
   - 공개(Public) 또는 비공개(Private, 토큰 지원) GitHub 저장소(`owner/repo`)를 등록하면
     `https://api.github.com/repos/<owner>/<repo>/releases/latest`에서 최신 `.zip` 또는 `.dmg` 릴리스를 감지해 호스트와 리모트 모두 원클릭 자동 업데이트.
"""

import hashlib
import json
import os
import plistlib
import re
import ssl
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

APP_VERSION = "3.4.0"
APP_BUILD = 340
DEFAULT_GITHUB_REPO = "josheevibe/hs-premiere-bridge"
DEFAULT_RELEASE_NOTES = (
    "Fluid 고효율 실시간 오디오 스트리밍 코덱(AudioToolbox HE-AAC/AAC-LC) 탑재: "
    "14트랙 24-bit WAV(28.2GB) 및 ENG 카메라 내장 비압축 PCM(sowt, 파일당 2.7GB) 전송량을 20~24배 압축하고 "
    "16초 블록 + 32초 로컬 RAM 선행 버퍼링으로 Premiere 오디오 클럭 언더런 및 플레이헤드 멈춤 원천 제거"
)
UPDATE_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) HSPremiereBridgeUpdater/3.1"


def parse_semver(ver_str: str) -> Tuple[int, int, int]:
    cleaned = re.sub(r"^[^0-9]*", "", (ver_str or "").strip())
    parts = re.split(r"[^0-9]+", cleaned)
    nums: List[int] = []
    for p in parts[:3]:
        if p.isdigit():
            nums.append(int(p))
    while len(nums) < 3:
        nums.append(0)
    return nums[0], nums[1], nums[2]


def is_newer_version(candidate_ver: str, current_ver: str) -> bool:
    return parse_semver(candidate_ver) > parse_semver(current_ver)


def _urlopen_https(req: urllib.request.Request, timeout: float = 12.0):
    url_str = req.full_url if hasattr(req, "full_url") else str(req)
    if url_str.lower().startswith("https://"):
        cafile = "/etc/ssl/cert.pem"
        ctx = ssl.create_default_context(cafile=cafile) if os.path.isfile(cafile) else ssl.create_default_context()
        return urllib.request.urlopen(req, timeout=timeout, context=ctx)
    return urllib.request.urlopen(req, timeout=timeout)


class UpdateManager:
    def __init__(self, state_dir: Path, project_root: Optional[Path] = None):
        self.state_dir = state_dir
        self.project_root = project_root or Path(__file__).resolve().parent.parent
        self.scratch_dir = self.state_dir / "scratch" / "ota_packages"
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        self.config_file = self.state_dir / "update_config.json"
        self.lock = threading.RLock()
        self._pkg_lock = threading.Lock()
        self._cached_pkg_meta: Optional[Dict[str, Any]] = None

    # ---------- 업데이트 설정 (GitHub 저장소 & 채널) ----------

    def get_config(self, include_secret: bool = False) -> Dict[str, Any]:
        default_cfg = {
            "channel": "auto",  # "auto" | "host" | "github"
            "github_repo": (os.environ.get("HS_BRIDGE_GITHUB_REPO", "").strip() or DEFAULT_GITHUB_REPO),
            "github_token": os.environ.get("HS_BRIDGE_GITHUB_TOKEN", "").strip(),
        }
        with self.lock:
            if self.config_file.is_file():
                try:
                    loaded = json.loads(self.config_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        if isinstance(loaded.get("channel"), str) and loaded["channel"].strip():
                            default_cfg["channel"] = loaded["channel"].strip()
                        if isinstance(loaded.get("github_repo"), str) and loaded["github_repo"].strip():
                            default_cfg["github_repo"] = loaded["github_repo"].strip()
                        if isinstance(loaded.get("github_token"), str):
                            default_cfg["github_token"] = loaded["github_token"].strip()
                except Exception:
                    pass

        if default_cfg["channel"] not in {"auto", "host", "github"}:
            default_cfg["channel"] = "auto"

        out: Dict[str, Any] = {
            "channel": default_cfg["channel"],
            "github_repo": default_cfg["github_repo"],
            "has_github_token": bool(default_cfg["github_token"]),
        }
        if include_secret:
            out["github_token"] = default_cfg["github_token"]
        return out

    def save_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        cur = self.get_config(include_secret=True)
        if "channel" in updates:
            ch = str(updates.get("channel") or "auto").strip()
            if ch in {"auto", "host", "github"}:
                cur["channel"] = ch
        if "github_repo" in updates:
            repo_raw = str(updates.get("github_repo") or "").strip()
            # https://github.com/owner/repo URL을 붙여넣어도 owner/repo 형태로 자동 정규화
            m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", repo_raw)
            if m:
                repo_raw = m.group(1)
            cur["github_repo"] = repo_raw.strip("/")
        if "github_token" in updates:
            tok_val = str(updates.get("github_token") or "").strip()
            if tok_val == "__CLEAR__":
                cur["github_token"] = ""
            elif tok_val:
                cur["github_token"] = tok_val

        to_save = {
            "channel": cur["channel"],
            "github_repo": cur["github_repo"],
            "github_token": cur.get("github_token", ""),
        }
        with self.lock:
            self.config_file.write_text(json.dumps(to_save, ensure_ascii=False, indent=2), encoding="utf-8")
        return self.get_config(include_secret=False)

    # ---------- 호스트 로컬 .app 번들 자동 ZIP 패키징 (P2P 배포용) ----------

    def locate_local_app_bundle(self) -> Optional[Path]:
        candidates = [
            Path("/Applications/HS Premiere Bridge.app"),
            self.project_root / "dist" / "HS Premiere Bridge.app",
        ]
        for cand in candidates:
            exec_bin = cand / "Contents" / "MacOS" / "HSPremiereBridge"
            if cand.is_dir() and exec_bin.is_file():
                return cand
        return None

    def read_bundle_version(self, app_bundle: Optional[Path]) -> Tuple[str, int, int]:
        if not app_bundle:
            return APP_VERSION, APP_BUILD, int(time.time())
        plist_path = app_bundle / "Contents" / "Info.plist"
        exec_path = app_bundle / "Contents" / "MacOS" / "HSPremiereBridge"
        ver = APP_VERSION
        build = APP_BUILD
        mtime = int(exec_path.stat().st_mtime) if exec_path.is_file() else int(time.time())
        if plist_path.is_file():
            try:
                with plist_path.open("rb") as f:
                    pl = plistlib.load(f)
                ver = str(pl.get("CFBundleShortVersionString") or ver).strip()
                b_raw = str(pl.get("CFBundleVersion") or build).strip()
                if b_raw.isdigit():
                    build = int(b_raw)
            except Exception:
                pass
        return ver, build, mtime

    def get_or_build_host_app_package(self) -> Dict[str, Any]:
        app_bundle = self.locate_local_app_bundle()
        if not app_bundle:
            raise FileNotFoundError("호스트에 설치된 HS Premiere Bridge.app 번들을 찾을 수 없습니다.")

        ver, build, mtime = self.read_bundle_version(app_bundle)
        zip_path = self.scratch_dir / f"HS-Premiere-Bridge-v{ver}-{mtime}.zip"

        with self._pkg_lock:
            if (
                self._cached_pkg_meta
                and self._cached_pkg_meta.get("version") == ver
                and self._cached_pkg_meta.get("mtime") == mtime
                and Path(self._cached_pkg_meta["zip_path"]).is_file()
            ):
                return self._cached_pkg_meta

            if not zip_path.is_file():
                # 이전 캐시 ZIP 정리
                for old_zip in self.scratch_dir.glob("HS-Premiere-Bridge-v*.zip"):
                    old_zip.unlink(missing_ok=True)
                tmp_zip = self.scratch_dir / f".tmp_pkg_{os.getpid()}_{int(time.time())}.zip"
                subprocess.run(
                    [
                        "/usr/bin/ditto",
                        "-c",
                        "-k",
                        "--sequesterRsrc",
                        "--keepParent",
                        str(app_bundle),
                        str(tmp_zip),
                    ],
                    check=True,
                    timeout=60,
                )
                tmp_zip.replace(zip_path)

            h = hashlib.sha256()
            with zip_path.open("rb") as f:
                while True:
                    chunk = f.read(1048576)
                    if not chunk:
                        break
                    h.update(chunk)

            meta = {
                "ok": True,
                "version": ver,
                "build": build,
                "mtime": mtime,
                "zip_path": str(zip_path),
                "size_bytes": zip_path.stat().st_size,
                "sha256": h.hexdigest(),
                "asset_kind": "zip",
                "release_notes": DEFAULT_RELEASE_NOTES,
            }
            self._cached_pkg_meta = meta
            return meta

    def get_host_manifest(self) -> Dict[str, Any]:
        app_bundle = self.locate_local_app_bundle()
        ver, build, mtime = self.read_bundle_version(app_bundle)
        return {
            "ok": True,
            "service": "hs_premiere_bridge_ota",
            "version": ver,
            "build": build,
            "mtime": mtime,
            "asset_kind": "zip",
            "download_route": "/api/update/download-app.zip",
            "bootstrap_script_route": "/update.sh",
            "release_notes": DEFAULT_RELEASE_NOTES,
        }

    # ---------- 원격 업데이트 조회 (Host P2P + GitHub Releases 통합) ----------

    def _check_host_p2p(self, host_url: str, token: str = "") -> Optional[Dict[str, Any]]:
        clean = (host_url or "").strip().rstrip("/")
        if not clean:
            return None
        headers = {"User-Agent": UPDATE_UA}
        if token:
            headers["X-Bridge-Token"] = token
        req = urllib.request.Request(f"{clean}/api/update/manifest", headers=headers)
        with _urlopen_https(req, timeout=8.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not data.get("ok") or not data.get("version"):
            return None
        dl_route = data.get("download_route") or "/api/update/download-app.zip"
        return {
            "source": "host_p2p",
            "source_label": "호스트 본체 맥 (직결)",
            "version": str(data["version"]),
            "build": int(data.get("build") or 0),
            "asset_kind": str(data.get("asset_kind") or "zip"),
            "download_url": f"{clean}{dl_route}",
            "download_headers": {"X-Bridge-Token": token} if token else {},
            "release_notes": str(data.get("release_notes") or ""),
        }

    def _check_github_release(self, repo: str, github_token: str = "") -> Optional[Dict[str, Any]]:
        clean_repo = (repo or "").strip().strip("/")
        if not clean_repo or "/" not in clean_repo:
            return None
        api_url = f"https://api.github.com/repos/{clean_repo}/releases/latest"
        headers = {
            "User-Agent": UPDATE_UA,
            "Accept": "application/vnd.github+json",
        }
        if github_token:
            headers["Authorization"] = f"Bearer {github_token}"

        req = urllib.request.Request(api_url, headers=headers)
        with _urlopen_https(req, timeout=10.0) as resp:
            rel = json.loads(resp.read().decode("utf-8"))

        tag = str(rel.get("tag_name") or rel.get("name") or "").strip()
        ver = re.sub(r"^[vV]", "", tag).strip()
        if not ver:
            return None

        assets = rel.get("assets") or []
        chosen_asset = None
        asset_kind = "zip"
        # .zip 번들 우선 선택, 없으면 .dmg 선택
        for ext, kind in ((".zip", "zip"), (".dmg", "dmg")):
            for a in assets:
                aname = str(a.get("name") or "").lower()
                if aname.endswith(ext):
                    chosen_asset = a
                    asset_kind = kind
                    break
            if chosen_asset:
                break

        if not chosen_asset:
            return None

        dl_headers: Dict[str, str] = {"User-Agent": UPDATE_UA}
        if github_token:
            # Private 저장소 에셋 다운로드는 API URL + Accept: application/octet-stream 사용
            dl_url = str(chosen_asset.get("url") or chosen_asset.get("browser_download_url") or "")
            dl_headers["Authorization"] = f"Bearer {github_token}"
            dl_headers["Accept"] = "application/octet-stream"
        else:
            dl_url = str(chosen_asset.get("browser_download_url") or "")

        if not dl_url:
            return None

        return {
            "source": "github",
            "source_label": f"GitHub ({clean_repo})",
            "version": ver,
            "build": 0,
            "asset_kind": asset_kind,
            "size_bytes": int(chosen_asset.get("size") or 0),
            "download_url": dl_url,
            "download_headers": dl_headers,
            "release_notes": str(rel.get("body") or "").strip(),
            "html_url": str(rel.get("html_url") or ""),
        }

    def check_for_updates(
        self,
        current_version: str = APP_VERSION,
        role: str = "remote",
        host_url: str = "",
        host_token: str = "",
    ) -> Dict[str, Any]:
        cfg = self.get_config(include_secret=True)
        channel = cfg.get("channel") or "auto"
        gh_repo = cfg.get("github_repo") or ""
        gh_tok = cfg.get("github_token") or ""

        candidates: List[Dict[str, Any]] = []
        errors: List[str] = []

        if channel in ("auto", "host") and role == "remote" and host_url:
            try:
                h_cand = self._check_host_p2p(host_url, host_token)
                if h_cand:
                    candidates.append(h_cand)
            except Exception as exc:
                errors.append(f"호스트 버전 확인 실패: {exc}")

        if channel in ("auto", "github") and gh_repo:
            try:
                g_cand = self._check_github_release(gh_repo, gh_tok)
                if g_cand:
                    candidates.append(g_cand)
            except Exception as exc:
                errors.append(f"GitHub 릴리스 확인 실패: {exc}")

        best: Optional[Dict[str, Any]] = None
        for cand in candidates:
            if best is None or parse_semver(cand["version"]) > parse_semver(best["version"]):
                best = cand

        if best is None:
            return {
                "ok": True,
                "current_version": current_version,
                "latest_version": current_version,
                "update_available": False,
                "source": "",
                "source_label": "최신 버전 유지 중",
                "errors": errors,
                "config": self.get_config(include_secret=False),
            }

        has_new = is_newer_version(best["version"], current_version)
        return {
            "ok": True,
            "current_version": current_version,
            "latest_version": best["version"],
            "update_available": has_new,
            "source": best["source"],
            "source_label": best["source_label"],
            "asset_kind": best["asset_kind"],
            "size_bytes": best.get("size_bytes", 0),
            "download_url": best["download_url"],
            "download_headers": best.get("download_headers") or {},
            "release_notes": best.get("release_notes") or DEFAULT_RELEASE_NOTES,
            "errors": errors,
            "config": self.get_config(include_secret=False),
        }

    # ---------- 구버전(v3.0.0 이하) 맥북에서 DMG 복사 없이 1회 전환하는 부트스트랩 스크립트 ----------

    def build_bootstrap_shell_script(self, base_url: str) -> str:
        clean_base = base_url.rstrip("/")
        return f"""#!/bin/zsh
set -e
echo "========================================================"
echo "HS Premiere Bridge 원격 자동 업데이트 (v{APP_VERSION}) 시작..."
echo "========================================================"
TMP_DIR="$(mktemp -d /tmp/hs_bridge_ota.XXXXXX)"
ZIP_FILE="$TMP_DIR/HS-Premiere-Bridge.zip"
echo "[1/3] 호스트({clean_base})에서 최신 앱 패키지 다운로드 중..."
/usr/bin/curl -fL --progress-bar "{clean_base}/api/update/download-app.zip" -o "$ZIP_FILE"
echo "[2/3] 앱 압축 해제 및 무결성 검증 중..."
/usr/bin/ditto -x -k "$ZIP_FILE" "$TMP_DIR/extracted"
NEW_APP="$TMP_DIR/extracted/HS Premiere Bridge.app"
if [ ! -x "$NEW_APP/Contents/MacOS/HSPremiereBridge" ]; then
  echo "앱 패키지 검증에 실패했습니다."
  rm -rf "$TMP_DIR"
  exit 1
fi
/usr/bin/xattr -dr com.apple.quarantine "$NEW_APP" 2>/dev/null || true
echo "[3/3] 기존 앱 종료 및 /Applications/HS Premiere Bridge.app 자동 교체 중..."
/usr/bin/osascript -e 'tell application "HS Premiere Bridge" to quit' >/dev/null 2>&1 || true
/usr/bin/curl -sS -X POST http://127.0.0.1:19766/api/remote/drive-unmount >/dev/null 2>&1 || true
sleep 0.5
/usr/sbin/lsof -ti tcp:19766 | xargs kill -9 2>/dev/null || true
rm -rf "/Applications/HS Premiere Bridge.app"
mv "$NEW_APP" "/Applications/HS Premiere Bridge.app"
rm -rf "$TMP_DIR"
open "/Applications/HS Premiere Bridge.app"
echo "========================================================"
echo "업데이트 완료: HS Premiere Bridge v{APP_VERSION} 이(가) 실행되었습니다."
echo "다음 업데이트부터는 앱 내부의 [지금 업데이트 및 재실행] 버튼으로 원클릭 진행됩니다."
echo "========================================================"
"""

    def build_bootstrap_html_page(self, base_url: str) -> str:
        clean_base = base_url.rstrip("/")
        cmd = f"curl -fsSL {clean_base}/update.sh | zsh"
        return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>HS Premiere Bridge v{APP_VERSION} 원격 업데이트</title>
  <style>
    body {{
      margin: 0; padding: 48px 20px; background: #121214; color: #ededef;
      font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", sans-serif;
      display: flex; justify-content: center;
    }}
    .card {{
      max-width: 580px; width: 100%; background: #1a1a1d;
      border: 1px solid rgba(255,255,255,0.09); border-radius: 14px; padding: 28px;
    }}
    h1 {{ font-size: 18px; margin: 0 0 8px 0; }}
    p {{ font-size: 13px; color: #a1a1a8; line-height: 1.6; margin: 0 0 18px 0; }}
    .code-box {{
      background: #232327; border: 1px solid rgba(255,255,255,0.09); border-radius: 10px;
      padding: 12px 14px; font-family: "SF Mono", Menlo, monospace; font-size: 12px;
      word-break: break-all; margin-bottom: 12px; color: #ededef;
    }}
    .row {{ display: flex; gap: 10px; }}
    .btn {{
      height: 36px; padding: 0 16px; border-radius: 8px; border: none; cursor: pointer;
      font-size: 13px; font-weight: 600; text-decoration: none;
      display: inline-flex; align-items: center; justify-content: center;
    }}
    .primary {{ background: #ededef; color: #121214; }}
    .secondary {{ background: #26262a; color: #ededef; border: 1px solid rgba(255,255,255,0.1); }}
  </style>
</head>
<body>
  <div class="card">
    <h1>HS Premiere Bridge v{APP_VERSION} 업데이트 센터</h1>
    <p>DMG 파일을 복사할 필요 없이 아래 명령어 한 줄을 터미널에 붙여넣거나 앱 ZIP을 직접 내려받아 설치하면, 이후 버전부터는 앱 내부의 [지금 업데이트 및 재실행] 버튼 한 번으로 자동 업데이트됩니다.</p>
    <div class="code-box" id="cmdText">{cmd}</div>
    <div class="row">
      <button class="btn primary" onclick="navigator.clipboard.writeText(document.getElementById('cmdText').innerText);this.innerText='명령어 복사됨';">터미널 원클릭 설치 명령어 복사</button>
      <a class="btn secondary" href="{clean_base}/api/update/download-app.zip">앱 패키지(.zip) 직접 다운로드</a>
    </div>
  </div>
</body>
</html>"""
