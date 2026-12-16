#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HS Premiere Remote Bridge — 호스트 맥 ↔ 리모트 맥 환경 진단 및 자동 마이그레이션 엔진
지원 항목:
  1. fonts   : 사용자 설치 폰트(~/Library/Fonts) 및 공용 추가 폰트(/Library/Fonts) + .prproj 사용 폰트 추출
  2. mogrt   : 모션 그래픽 템플릿 (.mogrt)
  3. luts    : Lumetri 커스텀 색보정 LUT (.cube, .3dl, .look, .itx)
  4. presets : 프리미어 이펙트 프리셋(.prfpset), 단축키(.kys), 레이아웃, Media Encoder 사용자 프리셋(.epr)
  5. plugins : 서드파티 비디오/오디오 플러그인(MediaCore / VST3 / AudioUnit) 버전 비교 및 포터블 번들 마이그레이션
"""

import concurrent.futures
import gzip
import hashlib
import json
import os
import plistlib
import re
import shutil
import ssl
import stat
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


def urlopen_with_macos_certs(req: urllib.request.Request, timeout: float = 30.0):
    url_str = req.full_url if hasattr(req, "full_url") else str(req)
    if url_str.lower().startswith("https://"):
        cafile = "/etc/ssl/cert.pem"
        ctx = ssl.create_default_context(cafile=cafile) if os.path.isfile(cafile) else ssl.create_default_context()
        return urllib.request.urlopen(req, timeout=timeout, context=ctx)
    return urllib.request.urlopen(req, timeout=timeout)


FONT_EXTENSIONS = {".ttf", ".otf", ".ttc", ".dfont"}
LUT_EXTENSIONS = {".cube", ".3dl", ".look", ".itx", ".lut"}
PLUGIN_BUNDLE_EXTENSIONS = {".plugin", ".bundle", ".prm", ".aex", ".vst3", ".component"}

# Adobe 기본 내장 시작 화면 패널 및 브릿지 자체 확장은 사용자 확장 패널 동기화 목록에서 제외
EXCLUDED_EXTENSION_IDS = {"com.hs.premiere.remotebridge"}
EXCLUDED_EXTENSION_PREFIXES = ("com.adobe.ccx.", "com.adobe.butler.")

# 전용 라이선스 데몬·시스템 인스톨러가 필수여서 단순 번들 복사 대신 설치 안내를 띄워야 하는 상용 벤더 키워드
INSTALLER_REQUIRED_PLUGIN_KEYWORDS = (
    "red giant",
    "maxon",
    "magic bullet",
    "universe",
    "trapcode",
    "boris",
    "continuum",
    "sapphire",
    "mocha",
    "neat video",
    "fxfactory",
    "filmconvert",
    "dehancer",
    "twixtor",
    "revision",
    "autokroma",
    "braw",
    "waves",
    "izotope",
    "rx ",
    "fabfilter",
)

# macOS /Library/Fonts 내 기본 시스템 프리셋 폰트 제외 필터(사용자 추가 폰트만 깔끔하게 동기화)
APPLE_DEFAULT_LIBRARY_FONTS = {
    "arial unicode.ttf",
}


def compute_fast_fingerprint(file_path: Path) -> str:
    """파일 크기 + 앞/뒤 64KB 샘플 기반 초고속 SHA-256 지문 계산 (수백 개 폰트/MOGRT를 0.2초 내 스캔)."""
    st = file_path.stat()
    size = st.st_size
    h = hashlib.sha256()
    h.update(f"{size}:".encode("utf-8"))
    chunk_size = 65536
    with file_path.open("rb") as f:
        if size <= chunk_size * 2:
            h.update(f.read())
        else:
            h.update(f.read(chunk_size))
            f.seek(max(0, size - chunk_size))
            h.update(f.read(chunk_size))
    return h.hexdigest()[:24]


def compute_bundle_fingerprint(bundle_path: Path) -> Tuple[str, int, Dict[str, str]]:
    """macOS 플러그인 번들(.plugin, .bundle 등 디렉토리 구조)의 버전 메타데이터와 총 용량·지문 추출."""
    info_meta: Dict[str, str] = {
        "bundle_id": "",
        "version": "",
        "vendor": "",
    }
    plist_candidates = [
        bundle_path / "Contents" / "Info.plist",
        bundle_path / "Resources" / "Info.plist",
    ]
    for plist_file in plist_candidates:
        if plist_file.is_file():
            try:
                with plist_file.open("rb") as pf:
                    pdata = plistlib.load(pf)
                info_meta["bundle_id"] = str(pdata.get("CFBundleIdentifier", "") or "")
                info_meta["version"] = str(
                    pdata.get("CFBundleShortVersionString")
                    or pdata.get("CFBundleVersion")
                    or ""
                )
                info_meta["vendor"] = str(
                    pdata.get("NSHumanReadableCopyright")
                    or pdata.get("CFBundleGetInfoString")
                    or ""
                )[:120]
            except Exception:
                pass
            break

    total_size = 0
    file_count = 0
    latest_mtime = 0.0
    content_hasher = hashlib.sha256()
    if bundle_path.is_file():
        st = bundle_path.stat()
        total_size = st.st_size
        file_count = 1
        latest_mtime = st.st_mtime
    else:
        for root, _, files in os.walk(bundle_path, followlinks=True):
            for fname in sorted(files):
                if fname.startswith("."):
                    continue
                fpath = Path(root) / fname
                try:
                    st = fpath.stat()
                    total_size += st.st_size
                    file_count += 1
                    if st.st_mtime > latest_mtime:
                        latest_mtime = st.st_mtime
                    rel_f = fpath.relative_to(bundle_path).as_posix()
                    f_sig = compute_fast_fingerprint(fpath) if file_count <= 250 else str(st.st_size)
                    content_hasher.update(f"{rel_f}:{st.st_size}:{f_sig};".encode("utf-8"))
                except OSError:
                    continue

    raw_sig = f"{bundle_path.name}|{info_meta['bundle_id']}|{info_meta['version']}|{total_size}|{file_count}|{content_hasher.hexdigest()[:16]}"
    fp = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:24]
    return fp, total_size, info_meta


def parse_extension_panel_metadata(ext_dir: Path) -> Dict[str, str]:
    """Adobe CEP(CSXS/manifest.xml) 또는 UXP(manifest.json) 확장 패널의 메뉴 표시명·ID·버전 추출."""
    meta = {"bundle_id": ext_dir.name, "version": "", "menu_name": ext_dir.name}
    cep_xml = ext_dir / "CSXS" / "manifest.xml"
    if safe_is_file(cep_xml):
        try:
            txt = cep_xml.read_text(encoding="utf-8", errors="replace")
            tree = ET.fromstring(txt)
            meta["bundle_id"] = (tree.attrib.get("ExtensionBundleId") or ext_dir.name).strip()
            meta["version"] = (tree.attrib.get("ExtensionBundleVersion") or "").strip()
            for el in tree.iter():
                if el.tag.endswith("Menu") and el.text and el.text.strip():
                    mtxt = el.text.strip()
                    if not mtxt.startswith("%"):
                        meta["menu_name"] = mtxt
                        break
        except Exception:
            pass
        return meta

    uxp_json = ext_dir / "manifest.json"
    if safe_is_file(uxp_json):
        try:
            udata = json.loads(uxp_json.read_text(encoding="utf-8", errors="replace"))
            meta["bundle_id"] = str(udata.get("id") or ext_dir.name).strip()
            meta["version"] = str(udata.get("version") or "").strip()
            nm = udata.get("name")
            if isinstance(nm, dict):
                nm = nm.get("ko") or nm.get("default") or nm.get("en") or ext_dir.name
            if nm:
                meta["menu_name"] = str(nm).strip()
        except Exception:
            pass
    return meta


def ensure_cep_player_debug_mode() -> None:
    """서명되지 않은 사내/커스텀 CEP 확장 패널(HS Color Import, HS Face Split, HS Zoom 등)이 Premiere Pro에서 즉시 로드되도록 CSXS 디버그 모드를 활성화."""
    for ver in range(8, 17):
        try:
            subprocess.run(
                ["/usr/bin/defaults", "write", f"com.adobe.CSXS.{ver}", "PlayerDebugMode", "1"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
        except Exception:
            pass


def safe_is_dir(p: Path) -> bool:
    """macOS TCC(문서/라이브러리 폴더 권한) 제한 환경에서도 PermissionError 없이 안전하게 디렉토리 여부 확인."""
    try:
        return p.is_dir()
    except OSError:
        return False


def safe_is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:
        return False


_DOCS_TCC_LOCK = threading.Lock()
_DOCS_TCC_STATE: Dict[str, Any] = {
    "status": "unknown",  # "unknown" | "allowed" | "blocked"
    "checked_at": 0.0,
    "probe_thread": None,
}


def _is_documents_dir_accessible(home_dir: Path) -> bool:
    """백그라운드 상태 폴링이 ~/Documents 권한 확인을 반복 호출해 macOS tccd를 적체시키지 않도록 단일 스레드 서킷 브레이커로 보호."""
    docs_dir = home_dir / "Documents"
    now = time.time()
    with _DOCS_TCC_LOCK:
        st = _DOCS_TCC_STATE["status"]
        age = now - float(_DOCS_TCC_STATE["checked_at"])
        pt = _DOCS_TCC_STATE["probe_thread"]
        if st == "allowed" and age < 45.0:
            return True
        if st == "blocked" and age < 25.0:
            return False
        if pt is not None and pt.is_alive():
            return False

        ev = threading.Event()
        res_box = [False]

        def _probe() -> None:
            try:
                if os.path.isdir(docs_dir):
                    os.listdir(docs_dir)
                    res_box[0] = True
            except OSError:
                res_box[0] = False
            finally:
                with _DOCS_TCC_LOCK:
                    _DOCS_TCC_STATE["status"] = "allowed" if res_box[0] else "blocked"
                    _DOCS_TCC_STATE["checked_at"] = time.time()
                ev.set()

        t = threading.Thread(target=_probe, daemon=True)
        _DOCS_TCC_STATE["probe_thread"] = t
        _DOCS_TCC_STATE["status"] = "blocked"
        _DOCS_TCC_STATE["checked_at"] = now
        t.start()

    if not ev.wait(timeout=1.0):
        return False
    return bool(res_box[0])


def reset_documents_tcc_cache() -> None:
    with _DOCS_TCC_LOCK:
        _DOCS_TCC_STATE["status"] = "unknown"
        _DOCS_TCC_STATE["checked_at"] = 0.0


def detect_premiere_profile_dirs(home: Optional[Path] = None) -> List[Tuple[str, Path]]:
    """~/Documents/Adobe/Premiere Pro/<버전>/Profile-<계정> 디렉토리를 최신 버전순으로 탐색."""
    home_dir = home or Path.home()
    results: List[Tuple[str, Path]] = []
    if not _is_documents_dir_accessible(home_dir):
        return results
    base = home_dir / "Documents" / "Adobe" / "Premiere Pro"
    if not safe_is_dir(base):
        return results

    try:
        version_dirs = sorted(
            [d for d in base.iterdir() if safe_is_dir(d) and re.match(r"^\d+\.\d+", d.name)],
            key=lambda p: [int(x) for x in re.findall(r"\d+", p.name)[:2]],
            reverse=True,
        )
        for vdir in version_dirs:
            profiles = sorted([p for p in vdir.iterdir() if safe_is_dir(p) and p.name.startswith("Profile-")])
            for prof in profiles:
                results.append((vdir.name, prof))
    except OSError:
        pass
    return results


def detect_ame_preset_dirs(home: Optional[Path] = None) -> List[Tuple[str, Path]]:
    """~/Documents/Adobe/Adobe Media Encoder/<버전>/Presets 탐색."""
    home_dir = home or Path.home()
    results: List[Tuple[str, Path]] = []
    if not _is_documents_dir_accessible(home_dir):
        return results
    base = home_dir / "Documents" / "Adobe" / "Adobe Media Encoder"
    if not safe_is_dir(base):
        return results

    try:
        version_dirs = sorted(
            [d for d in base.iterdir() if safe_is_dir(d) and re.match(r"^\d+\.\d+", d.name)],
            key=lambda p: [int(x) for x in re.findall(r"\d+", p.name)[:2]],
            reverse=True,
        )
        for vdir in version_dirs:
            preset_dir = vdir / "Presets"
            if safe_is_dir(preset_dir):
                results.append((vdir.name, preset_dir))
    except OSError:
        pass
    return results


def is_adobe_temp_cache_path(path_str: str) -> bool:
    """Premiere Pro 임시 렌더 프리뷰(.PRV), 오디오 피크(.pek), 미디어 캐시(.cfa/.ims) 경로 여부 판별."""
    if not path_str:
        return False
    cache_markers = (
        "Adobe Premiere Pro Video Previews",
        "Adobe Premiere Pro Audio Previews",
        "Adobe Premiere Pro Preview Files",
        "Adobe Premiere Pro Auto-Save",
        ".PRV/",
        "/Adobe/Common/Peak Files/",
        "/Adobe/Common/Media Cache Files/",
        "/Adobe/Common/Media Cache/",
    )
    if any(mk in path_str for mk in cache_markers):
        return True
    low = path_str.lower()
    return low.endswith((".pek", ".cfa", ".ims"))


def inspect_prproj_requirements(prproj_path: Path) -> Dict[str, Any]:
    """
    Premiere Pro 프로젝트(.prproj = gzipped XML)를 열어 실제로 사용된:
      - 참조 미디어 파일 경로 목록
      - 텍스트/그래픽에 사용된 폰트 이름 후보
      - 타임라인에 적용된 비디오/오디오 이펙트 MatchName 목록
    을 정밀 추출한다.
    """
    result: Dict[str, Any] = {
        "project_path": str(prproj_path),
        "referenced_files": [],
        "used_fonts": [],
        "used_effects": [],
        "is_gzip_xml": False,
    }
    if not prproj_path.is_file():
        return result

    try:
        with gzip.open(prproj_path, "rb") as gz:
            raw_bytes = gz.read()
        xml_text = raw_bytes.decode("utf-8", errors="ignore")
        result["is_gzip_xml"] = True
    except Exception:
        try:
            xml_text = prproj_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return result

    # 1. 미디어 경로 추출 (<FilePath>...</FilePath> 및 <ActualMediaFilePath>...) — 임시 프리뷰/피크 캐시 제외
    file_paths: Set[str] = set()
    for m in re.finditer(r"<(?:ActualMediaFilePath|FilePath)>([^<\r\n]+)</(?:ActualMediaFilePath|FilePath)>", xml_text):
        p = m.group(1).strip("\r\n\t")
        if p.startswith("/") and not p.startswith("//") and not is_adobe_temp_cache_path(p):
            file_paths.add(p)

    # 2. 폰트 이름 추출 (Premiere Text / Essential Graphics XML 태그 및 JSON 스타일 블록)
    fonts: Set[str] = set()
    for m in re.finditer(r"(?:<FontName>|\"fontEditValue\"\s*:\s*\"|\"fontName\"\s*:\s*\")([A-Za-z0-9가-힣_\- ]{2,64})(?:</FontName>|\")", xml_text):
        fname = m.group(1).strip()
        if fname and fname.lower() not in {"none", "default", "null", "true", "false"}:
            fonts.add(fname)

    # 3. 적용된 이펙트/트랜지션 MatchName 추출 (기본 내장 AE.ADBE 기본 모션/불투명도 외 서드파티 파악용)
    effects: Set[str] = set()
    builtin_prefixes = (
        "AE.ADBE Motion",
        "AE.ADBE Opacity",
        "AE.ADBE Volume",
        "AE.ADBE Channel Volume",
        "AE.ADBE Panner",
        "ADBE ",
    )
    for m in re.finditer(r"<MatchName>([^<]{3,100})</MatchName>", xml_text):
        eff = m.group(1).strip()
        if eff and not eff.startswith(builtin_prefixes):
            effects.add(eff)

    result["referenced_files"] = sorted(file_paths)
    result["used_fonts"] = sorted(fonts)
    result["used_effects"] = sorted(effects)
    return result


class EnvironmentMigrator:
    """호스트 맥 환경 스캔, 리모트 맥 환경과의 비교(Diff), 자동 다운로드 및 안전한 설치 수행."""

    def __init__(self, extra_mogrt_dirs: Optional[List[Path]] = None):
        self.home = Path.home()
        self.extra_mogrt_dirs = extra_mogrt_dirs or []

    def _scan_regular_dir(
        self,
        base_dir: Path,
        scope_tag: str,
        allowed_exts: Optional[Set[str]] = None,
        exclude_names_lower: Optional[Set[str]] = None,
        recursive: bool = True,
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        if not safe_is_dir(base_dir):
            return items

        try:
            iterator = list(base_dir.rglob("*")) if recursive else list(base_dir.iterdir())
        except OSError:
            return items

        for fpath in iterator:
            if not safe_is_file(fpath) or fpath.name.startswith("."):
                continue
            if exclude_names_lower and fpath.name.lower() in exclude_names_lower:
                continue
            if allowed_exts and fpath.suffix.lower() not in allowed_exts:
                continue
            try:
                rel = fpath.relative_to(base_dir).as_posix()
                st = fpath.stat()
                items.append(
                    {
                        "key": f"{scope_tag}/{rel}",
                        "rel_path": rel,
                        "scope": scope_tag,
                        "name": fpath.name,
                        "abs_path": str(fpath),
                        "size": st.st_size,
                        "mtime": int(st.st_mtime),
                        "fingerprint": compute_fast_fingerprint(fpath),
                    }
                )
            except OSError:
                continue
        items.sort(key=lambda x: x["key"].lower())
        return items

    def scan_fonts(self) -> List[Dict[str, Any]]:
        user_fonts = self._scan_regular_dir(
            self.home / "Library" / "Fonts",
            scope_tag="user_fonts",
            allowed_exts=FONT_EXTENSIONS,
        )
        sys_fonts = self._scan_regular_dir(
            Path("/Library/Fonts"),
            scope_tag="system_fonts",
            allowed_exts=FONT_EXTENSIONS,
            exclude_names_lower=APPLE_DEFAULT_LIBRARY_FONTS,
        )
        # 파일명 기준 중복 제거(user_fonts 우선)
        seen_names: Set[str] = {item["name"].lower() for item in user_fonts}
        merged = list(user_fonts)
        for s_item in sys_fonts:
            if s_item["name"].lower() not in seen_names:
                merged.append(s_item)
                seen_names.add(s_item["name"].lower())
        return merged

    def scan_mogrts(self) -> List[Dict[str, Any]]:
        user_mogrt = self._scan_regular_dir(
            self.home / "Library" / "Application Support" / "Adobe" / "Common" / "Motion Graphics Templates",
            scope_tag="user_mogrt",
            allowed_exts={".mogrt"},
        )
        sys_mogrt = self._scan_regular_dir(
            Path("/Library/Application Support/Adobe/Common/Motion Graphics Templates"),
            scope_tag="system_mogrt",
            allowed_exts={".mogrt"},
        )
        merged = list(user_mogrt)
        seen = {x["rel_path"].lower() for x in merged}
        for item in sys_mogrt:
            if item["rel_path"].lower() not in seen:
                merged.append(item)
                seen.add(item["rel_path"].lower())

        for idx, extra_dir in enumerate(self.extra_mogrt_dirs):
            extra_items = self._scan_regular_dir(
                extra_dir,
                scope_tag=f"project_mogrt_{idx}",
                allowed_exts={".mogrt"},
            )
            for item in extra_items:
                if item["name"].lower() not in seen:
                    merged.append(item)
                    seen.add(item["name"].lower())
        return merged

    def scan_luts(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for sub in ("Technical", "Creative"):
            user_dir = self.home / "Library" / "Application Support" / "Adobe" / "Common" / "LUTs" / sub
            sys_dir = Path("/Library/Application Support/Adobe/Common/LUTs") / sub
            u_items = self._scan_regular_dir(user_dir, scope_tag=f"user_lut_{sub.lower()}", allowed_exts=LUT_EXTENSIONS)
            s_items = self._scan_regular_dir(sys_dir, scope_tag=f"system_lut_{sub.lower()}", allowed_exts=LUT_EXTENSIONS)
            seen = {x["rel_path"].lower() for x in u_items}
            items.extend(u_items)
            for si in s_items:
                if si["rel_path"].lower() not in seen:
                    items.append(si)
                    seen.add(si["rel_path"].lower())
        return items

    def scan_presets(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        profiles = detect_premiere_profile_dirs(self.home)
        if profiles:
            # 가장 최신 Premiere Pro 프로필 기준 스캔
            ver, prof_dir = profiles[0]
            # 1) 이펙트 프리셋 (.prfpset)
            effect_preset = prof_dir / "Effect Presets and Custom Items.prfpset"
            if effect_preset.is_file():
                st = effect_preset.stat()
                items.append(
                    {
                        "key": "premiere_profile/Effect Presets and Custom Items.prfpset",
                        "rel_path": "Effect Presets and Custom Items.prfpset",
                        "scope": "premiere_profile",
                        "premiere_version": ver,
                        "name": effect_preset.name,
                        "label": f"이펙트 프리셋 ({ver})",
                        "abs_path": str(effect_preset),
                        "size": st.st_size,
                        "mtime": int(st.st_mtime),
                        "fingerprint": compute_fast_fingerprint(effect_preset),
                    }
                )
            # 2) 커스텀 키보드 단축키 (Mac/*.kys)
            mac_kys_dir = prof_dir / "Mac"
            for kys_item in self._scan_regular_dir(mac_kys_dir, scope_tag="premiere_shortcuts", allowed_exts={".kys"}):
                kys_item["premiere_version"] = ver
                kys_item["label"] = f"단축키 세팅: {kys_item['name']} ({ver})"
                items.append(kys_item)

            # 3) 사용자 작업 영역 레이아웃 (Layouts/*.xml)
            layouts_dir = prof_dir / "Layouts"
            for lay_item in self._scan_regular_dir(
                layouts_dir, scope_tag="premiere_layouts", allowed_exts={".xml"}, recursive=False
            ):
                if lay_item["name"].lower() == "userworkspace.xml" or "workspace" in lay_item["name"].lower():
                    lay_item["premiere_version"] = ver
                    lay_item["label"] = f"작업 영역 레이아웃: {lay_item['name']}"
                    items.append(lay_item)

        # 4) Adobe Media Encoder 사용자 내보내기 프리셋 (.epr)
        ame_dirs = detect_ame_preset_dirs(self.home)
        if ame_dirs:
            ame_ver, ame_preset_dir = ame_dirs[0]
            for epr_item in self._scan_regular_dir(ame_preset_dir, scope_tag="ame_presets", allowed_exts={".epr"}):
                epr_item["ame_version"] = ame_ver
                epr_item["label"] = f"내보내기 프리셋: {epr_item['name']}"
                items.append(epr_item)

        return items

    def scan_plugins(self) -> List[Dict[str, Any]]:
        plugin_roots = [
            ("user_mediacore", self.home / "Library" / "Application Support" / "Adobe" / "Common" / "Plug-ins" / "7.0" / "MediaCore"),
            ("system_mediacore", Path("/Library/Application Support/Adobe/Common/Plug-ins/7.0/MediaCore")),
            ("user_vst3", self.home / "Library" / "Audio" / "Plug-Ins" / "VST3"),
            ("user_audiounit", self.home / "Library" / "Audio" / "Plug-Ins" / "Components"),
        ]
        items: List[Dict[str, Any]] = []
        for scope, root_dir in plugin_roots:
            if not safe_is_dir(root_dir):
                continue
            for root, dirs, files in os.walk(root_dir, onerror=lambda _e: None):
                root_path = Path(root)
                matched_bundles: List[Path] = []
                for d in list(dirs):
                    dpath = root_path / d
                    if dpath.suffix.lower() in PLUGIN_BUNDLE_EXTENSIONS:
                        matched_bundles.append(dpath)
                        dirs.remove(d)  # 번들 내부로 더 내려가지 않음
                for f in files:
                    fpath = root_path / f
                    if fpath.suffix.lower() in PLUGIN_BUNDLE_EXTENSIONS:
                        matched_bundles.append(fpath)

                for bpath in matched_bundles:
                    try:
                        rel = bpath.relative_to(root_dir).as_posix()
                        fp, total_size, meta = compute_bundle_fingerprint(bpath)
                        combined_text = f"{bpath.name} {rel} {meta['bundle_id']} {meta['vendor']}".lower()
                        requires_installer = any(k in combined_text for k in INSTALLER_REQUIRED_PLUGIN_KEYWORDS)
                        # 150MB 이하이고 전용 라이선스 데몬 키워드가 없으면 포터블 자동 전송 허용
                        portable_migratable = (not requires_installer) and (total_size <= 150 * 1024 * 1024)
                        items.append(
                            {
                                "key": f"{scope}/{rel}",
                                "rel_path": rel,
                                "scope": scope,
                                "name": bpath.name,
                                "abs_path": str(bpath),
                                "is_bundle_dir": bpath.is_dir(),
                                "size": total_size,
                                "fingerprint": fp,
                                "bundle_id": meta["bundle_id"],
                                "version": meta["version"],
                                "vendor": meta["vendor"],
                                "requires_installer": requires_installer,
                                "portable_migratable": portable_migratable,
                            }
                        )
                    except OSError:
                        continue
        items.sort(key=lambda x: x["name"].lower())
        return items

    def scan_extensions(self) -> List[Dict[str, Any]]:
        """Premiere Pro 확장 기능 패널(창 > 확장 기능: CEP 및 UXP)을 사용자/시스템 경로에서 전수 탐색."""
        ext_roots = [
            ("user_cep", self.home / "Library" / "Application Support" / "Adobe" / "CEP" / "extensions"),
            ("system_cep", Path("/Library/Application Support/Adobe/CEP/extensions")),
            ("user_uxp", self.home / "Library" / "Application Support" / "Adobe" / "UXP" / "Plugins" / "External"),
            ("system_uxp", Path("/Library/Application Support/Adobe/UXP/extensions")),
        ]
        items: List[Dict[str, Any]] = []
        seen_folder_names: Set[str] = set()

        for scope, root_dir in ext_roots:
            if not safe_is_dir(root_dir):
                continue
            try:
                entries = sorted(list(root_dir.iterdir()), key=lambda p: p.name.lower())
            except OSError:
                continue

            for entry in entries:
                fname = entry.name
                low = fname.lower()
                if fname.startswith(".") or low in EXCLUDED_EXTENSION_IDS:
                    continue
                if any(low.startswith(pref) for pref in EXCLUDED_EXTENSION_PREFIXES):
                    continue
                if low in seen_folder_names:
                    continue

                real_dir = entry.resolve() if entry.is_symlink() else entry
                if not safe_is_dir(real_dir):
                    continue
                if not (safe_is_file(real_dir / "CSXS" / "manifest.xml") or safe_is_file(real_dir / "manifest.json")):
                    continue

                pmeta = parse_extension_panel_metadata(real_dir)
                bid_low = pmeta["bundle_id"].lower()
                if bid_low in EXCLUDED_EXTENSION_IDS or any(bid_low.startswith(pref) for pref in EXCLUDED_EXTENSION_PREFIXES):
                    continue

                try:
                    fp, total_size, _ = compute_bundle_fingerprint(real_dir)
                    menu_name = pmeta["menu_name"] or fname
                    ver = pmeta["version"]
                    items.append(
                        {
                            "key": f"{scope}/{fname}",
                            "rel_path": fname,
                            "scope": scope,
                            "name": menu_name,
                            "folder_name": fname,
                            "label": f"{menu_name} (v{ver})" if ver else menu_name,
                            "abs_path": str(real_dir),
                            "is_bundle_dir": True,
                            "size": total_size,
                            "fingerprint": fp,
                            "bundle_id": pmeta["bundle_id"],
                            "version": ver,
                            "requires_installer": False,
                            "portable_migratable": True,
                        }
                    )
                    seen_folder_names.add(low)
                except OSError:
                    continue

        items.sort(key=lambda x: x["name"].lower())
        return items

    def build_full_manifest(self, active_prproj: Optional[Path] = None) -> Dict[str, Any]:
        """호스트 또는 로컬 맥의 6대 프리미어 작업 환경 전체 매니페스트 생성."""
        fonts = self.scan_fonts()
        mogrts = self.scan_mogrts()
        luts = self.scan_luts()
        presets = self.scan_presets()
        extensions = self.scan_extensions()
        plugins = self.scan_plugins()

        project_req = inspect_prproj_requirements(active_prproj) if active_prproj else None

        return {
            "generated_at": int(time.time()),
            "hostname": os.uname().nodename,
            "user": self.home.name,
            "premiere_2024_installed": Path("/Applications/Adobe Premiere Pro 2024").exists(),
            "ame_2024_installed": Path("/Applications/Adobe Media Encoder 2024").exists(),
            "counts": {
                "fonts": len(fonts),
                "mogrts": len(mogrts),
                "luts": len(luts),
                "presets": len(presets),
                "extensions": len(extensions),
                "plugins": len(plugins),
            },
            "categories": {
                "fonts": fonts,
                "mogrts": mogrts,
                "luts": luts,
                "presets": presets,
                "extensions": extensions,
                "plugins": plugins,
            },
            "project_requirements": project_req,
        }

    def compare_with_host(self, host_manifest: Dict[str, Any]) -> Dict[str, Any]:
        """호스트 매니페스트와 현재 리모트 맥의 로컬 환경을 1:1 비교해 누락/버전차이/동기화 대상을 산출."""
        local_manifest = self.build_full_manifest()
        host_cats = host_manifest.get("categories", {})
        local_cats = local_manifest.get("categories", {})
        proj_req = host_manifest.get("project_requirements") or {}
        used_fonts_lower = {f.lower().replace(" ", "") for f in proj_req.get("used_fonts", [])}

        report: Dict[str, Any] = {
            "host_hostname": host_manifest.get("hostname", "Host Mac"),
            "local_hostname": local_manifest.get("hostname", "Remote Mac"),
            "compared_at": int(time.time()),
            "summary": {},
            "diff": {
                "fonts": [],
                "mogrts": [],
                "luts": [],
                "presets": [],
                "extensions": [],
                "plugins": [],
            },
        }

        # 1) Fonts 비교 (파일명 대소문자 무시 기준 매칭)
        local_font_map = {x["name"].lower(): x for x in local_cats.get("fonts", [])}
        for h_font in host_cats.get("fonts", []):
            lname = h_font["name"].lower()
            stem_norm = Path(h_font["name"]).stem.lower().replace(" ", "").replace("-", "")
            is_project_required = any(
                (uf in stem_norm or stem_norm in uf) for uf in used_fonts_lower if len(uf) >= 3
            )
            l_font = local_font_map.get(lname)
            if l_font is None:
                report["diff"]["fonts"].append(
                    {
                        **h_font,
                        "status": "missing",
                        "project_required": is_project_required,
                        "action": "auto_install",
                    }
                )
            elif l_font["fingerprint"] != h_font["fingerprint"]:
                report["diff"]["fonts"].append(
                    {
                        **h_font,
                        "status": "outdated",
                        "project_required": is_project_required,
                        "action": "auto_update",
                    }
                )

        # 2) MOGRT 비교
        local_mogrt_map = {x["name"].lower(): x for x in local_cats.get("mogrts", [])}
        for h_item in host_cats.get("mogrts", []):
            l_item = local_mogrt_map.get(h_item["name"].lower())
            if l_item is None or l_item["fingerprint"] != h_item["fingerprint"]:
                report["diff"]["mogrts"].append(
                    {
                        **h_item,
                        "status": "missing" if l_item is None else "outdated",
                        "action": "auto_install",
                    }
                )

        # 3) LUTs 비교 (Technical / Creative 구분 유지)
        local_lut_map = {
            f"{ 'technical' if 'technical' in x['scope'] else 'creative' }/{x['rel_path'].lower()}": x
            for x in local_cats.get("luts", [])
        }
        for h_item in host_cats.get("luts", []):
            bucket = "technical" if "technical" in h_item["scope"] else "creative"
            l_item = local_lut_map.get(f"{bucket}/{h_item['rel_path'].lower()}")
            if l_item is None or l_item["fingerprint"] != h_item["fingerprint"]:
                report["diff"]["luts"].append(
                    {
                        **h_item,
                        "lut_bucket": bucket,
                        "status": "missing" if l_item is None else "outdated",
                        "action": "auto_install",
                    }
                )

        # 4) Presets (이펙트 프리셋, 단축키, 레이아웃, AME 프리셋)
        local_preset_map = {f"{x['scope']}/{x['rel_path'].lower()}": x for x in local_cats.get("presets", [])}
        for h_item in host_cats.get("presets", []):
            l_item = local_preset_map.get(f"{h_item['scope']}/{h_item['rel_path'].lower()}")
            if l_item is None or l_item["fingerprint"] != h_item["fingerprint"]:
                report["diff"]["presets"].append(
                    {
                        **h_item,
                        "status": "missing" if l_item is None else "different",
                        "action": "auto_install_with_backup",
                    }
                )

        # 5) Premiere Pro 확장 패널 (CEP · UXP) 비교 (폴더명 및 파일 지문 정밀 대조)
        local_ext_map = {
            (x.get("folder_name") or x["rel_path"]).lower(): x for x in local_cats.get("extensions", [])
        }
        for h_ext in host_cats.get("extensions", []):
            fk = (h_ext.get("folder_name") or h_ext["rel_path"]).lower()
            l_ext = local_ext_map.get(fk)
            if l_ext is None:
                report["diff"]["extensions"].append(
                    {
                        **h_ext,
                        "status": "missing",
                        "action": "auto_bundle_copy",
                    }
                )
            elif l_ext.get("fingerprint") != h_ext.get("fingerprint") or (
                h_ext.get("version") and l_ext.get("version") != h_ext.get("version")
            ):
                report["diff"]["extensions"].append(
                    {
                        **h_ext,
                        "local_version": l_ext.get("version", ""),
                        "status": "outdated",
                        "action": "auto_bundle_copy",
                    }
                )

        # 6) 서드파티 플러그인 비교
        local_plugin_map = {x["name"].lower(): x for x in local_cats.get("plugins", [])}
        for h_plug in host_cats.get("plugins", []):
            l_plug = local_plugin_map.get(h_plug["name"].lower())
            if l_plug is None:
                report["diff"]["plugins"].append(
                    {
                        **h_plug,
                        "status": "missing",
                        "action": "auto_bundle_copy" if h_plug.get("portable_migratable") else "manual_installer_required",
                    }
                )
            elif (h_plug.get("version") and l_plug.get("version") and h_plug["version"] != l_plug["version"]) or (
                h_plug.get("portable_migratable") and l_plug.get("fingerprint") != h_plug.get("fingerprint")
            ):
                report["diff"]["plugins"].append(
                    {
                        **h_plug,
                        "local_version": l_plug.get("version"),
                        "status": "version_mismatch",
                        "action": "auto_bundle_copy" if h_plug.get("portable_migratable") else "manual_update_required",
                    }
                )

        for cat in ("fonts", "mogrts", "luts", "presets", "extensions", "plugins"):
            total_host = len(host_cats.get(cat, []))
            diff_items = report["diff"][cat]
            manual_cnt = sum(1 for d in diff_items if "manual" in d.get("action", ""))
            auto_cnt = len(diff_items) - manual_cnt
            report["summary"][cat] = {
                "host_total": total_host,
                "synced_count": max(0, total_host - len(diff_items)),
                "need_auto_migrate": auto_cnt,
                "need_manual_action": manual_cnt,
            }

        return report

    def resolve_local_install_target(self, category: str, item: Dict[str, Any]) -> Optional[Path]:
        """리모트 맥에서 관리자 권한(sudo) 없이도 Premiere Pro가 100% 즉시 인식하는 사용자 영역 설치 경로 매핑."""
        rel_path = item["rel_path"].lstrip("/")
        if ".." in Path(rel_path).parts:
            return None

        if category == "fonts":
            return self.home / "Library" / "Fonts" / Path(rel_path).name

        if category == "mogrts":
            return (
                self.home
                / "Library"
                / "Application Support"
                / "Adobe"
                / "Common"
                / "Motion Graphics Templates"
                / rel_path
            )

        if category == "luts":
            sub = "Technical" if "technical" in item.get("scope", "").lower() else "Creative"
            return (
                self.home
                / "Library"
                / "Application Support"
                / "Adobe"
                / "Common"
                / "LUTs"
                / sub
                / rel_path
            )

        if category == "presets":
            scope = item.get("scope", "")
            if scope in {"premiere_profile", "premiere_shortcuts", "premiere_layouts"}:
                profiles = detect_premiere_profile_dirs(self.home)
                if profiles:
                    _, target_prof = profiles[0]
                else:
                    ver = item.get("premiere_version", "24.0")
                    target_prof = (
                        self.home / "Documents" / "Adobe" / "Premiere Pro" / ver / f"Profile-{self.home.name}"
                    )
                if scope == "premiere_profile":
                    return target_prof / rel_path
                if scope == "premiere_shortcuts":
                    return target_prof / "Mac" / rel_path
                if scope == "premiere_layouts":
                    return target_prof / "Layouts" / rel_path
            elif scope == "ame_presets":
                ame_dirs = detect_ame_preset_dirs(self.home)
                if ame_dirs:
                    _, ame_dir = ame_dirs[0]
                else:
                    ver = item.get("ame_version", "24.0")
                    ame_dir = self.home / "Documents" / "Adobe" / "Adobe Media Encoder" / ver / "Presets"
                return ame_dir / rel_path

        if category == "extensions":
            scope = item.get("scope", "")
            folder_name = Path(rel_path).name
            if "uxp" in scope:
                return (
                    self.home
                    / "Library"
                    / "Application Support"
                    / "Adobe"
                    / "UXP"
                    / "Plugins"
                    / "External"
                    / folder_name
                )
            return (
                self.home
                / "Library"
                / "Application Support"
                / "Adobe"
                / "CEP"
                / "extensions"
                / folder_name
            )

        if category == "plugins":
            scope = item.get("scope", "")
            if "vst3" in scope:
                return self.home / "Library" / "Audio" / "Plug-Ins" / "VST3" / rel_path
            if "audiounit" in scope:
                return self.home / "Library" / "Audio" / "Plug-Ins" / "Components" / rel_path
            # MediaCore 플러그인: 시스템 폴더 쓰기 권한이 있으면 시스템 MediaCore, 없으면 사용자 MediaCore로 안전 설치
            sys_mc = Path("/Library/Application Support/Adobe/Common/Plug-ins/7.0/MediaCore")
            if os.access(sys_mc, os.W_OK):
                return sys_mc / rel_path
            return (
                self.home
                / "Library"
                / "Application Support"
                / "Adobe"
                / "Common"
                / "Plug-ins"
                / "7.0"
                / "MediaCore"
                / rel_path
            )

        return None

    def migrate_from_host(
        self,
        host_url: str,
        token: str = "",
        selected_categories: Optional[List[str]] = None,
        progress_cb: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """호스트 서버에서 누락된 환경 파일들을 일괄 스트리밍 다운로드하여 리모트 맥에 자동 설치."""
        base_url = host_url.rstrip("/")
        headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 HSPremiereBridge/2.1.3"}
        if token:
            headers["X-Bridge-Token"] = token

        if progress_cb:
            progress_cb(1, 100, "호스트 환경 목록 조회 및 변경 항목 분석 중...")

        req = urllib.request.Request(f"{base_url}/api/env/manifest", headers=headers)
        with urlopen_with_macos_certs(req, timeout=20) as resp:
            host_manifest = json.loads(resp.read().decode("utf-8"))

        diff_report = self.compare_with_host(host_manifest)
        cats = selected_categories or ["fonts", "mogrts", "luts", "presets", "extensions", "plugins"]
        if "extensions" in cats:
            ensure_cep_player_debug_mode()

        tasks: List[Tuple[str, Dict[str, Any]]] = []
        manual_warnings: List[Dict[str, Any]] = []
        for cat in cats:
            for item in diff_report["diff"].get(cat, []):
                if "manual" in item.get("action", ""):
                    manual_warnings.append(
                        {
                            "category": cat,
                            "name": item["name"],
                            "version": item.get("version", ""),
                            "reason": "상용 인스톨러/라이선스 인증이 필요한 플러그인입니다. 리모트 맥에 동일 버전을 설치해 주세요.",
                        }
                    )
                else:
                    tasks.append((cat, item))

        installed: List[Dict[str, Any]] = []
        failed: List[Dict[str, Any]] = []
        backup_stamp = time.strftime("%Y%m%d_%H%M%S")
        res_lock = threading.Lock()
        done_counter = [0]
        total = len(tasks)

        def _install_one(cat: str, item: Dict[str, Any]) -> None:
            target_path = self.resolve_local_install_target(cat, item)
            if target_path is None:
                with res_lock:
                    done_counter[0] += 1
                    failed.append({"category": cat, "name": item["name"], "error": "유효하지 않은 대상 경로"})
                return

            last_err: Optional[Exception] = None
            for attempt in range(3):
                tmp_file: Optional[Path] = None
                try:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    if cat == "presets" and target_path.exists() and attempt == 0:
                        bak_dir = target_path.parent / "_RemoteBridge_Backups"
                        bak_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(target_path, bak_dir / f"{target_path.name}.{backup_stamp}.bak")

                    q = urllib.parse.urlencode({"category": cat, "key": item["key"]})
                    dl_req = urllib.request.Request(f"{base_url}/api/env/download?{q}", headers=headers)
                    with urlopen_with_macos_certs(dl_req, timeout=120) as dl_resp:
                        is_zip_bundle = dl_resp.headers.get("X-Bundle-Archive") == "zip"
                        tmp_file = (
                            target_path.parent
                            / f".tmp_{target_path.name}_{os.getpid()}_{threading.get_ident()}"
                        )
                        with tmp_file.open("wb") as out_f:
                            shutil.copyfileobj(dl_resp, out_f, length=262144)

                    if is_zip_bundle:
                        if target_path.exists():
                            if target_path.is_dir() and not target_path.is_symlink():
                                shutil.rmtree(target_path)
                            else:
                                target_path.unlink()
                        with zipfile.ZipFile(tmp_file, "r") as zf:
                            zf.extractall(target_path)
                            # ZIP 압축 해제 시 손실되는 UNIX 실행 권한(예: HS Face Split의 bin/hs-face-track) 완벽 복원
                            for zinfo in zf.infolist():
                                if zinfo.is_dir():
                                    continue
                                ext_f = target_path / zinfo.filename
                                if not ext_f.exists():
                                    continue
                                unix_mode = (zinfo.external_attr >> 16) & 0o777
                                rel_parts = Path(zinfo.filename).parts
                                is_exec_path = (
                                    "bin" in rel_parts
                                    or "MacOS" in rel_parts
                                    or ext_f.suffix.lower() in {".sh", ".command", ".tool"}
                                )
                                if is_exec_path:
                                    unix_mode = max(unix_mode, 0o755) | 0o111
                                if unix_mode > 0:
                                    try:
                                        os.chmod(ext_f, unix_mode)
                                    except OSError:
                                        pass
                        try:
                            subprocess.run(
                                ["/usr/bin/xattr", "-dr", "com.apple.quarantine", str(target_path)],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=6,
                                check=False,
                            )
                        except Exception:
                            pass
                        tmp_file.unlink(missing_ok=True)
                    else:
                        tmp_file.replace(target_path)

                    with res_lock:
                        done_counter[0] += 1
                        cur_n = done_counter[0]
                        installed.append(
                            {
                                "category": cat,
                                "name": item["name"],
                                "installed_to": str(target_path),
                            }
                        )
                    if progress_cb:
                        progress_cb(cur_n, total, f"동기화 중 ({cur_n}/{total}): {item['name']}")
                    return
                except Exception as exc:
                    last_err = exc
                    if tmp_file is not None:
                        try:
                            tmp_file.unlink(missing_ok=True)
                        except OSError:
                            pass
                    time.sleep(0.35 * (attempt + 1))

            with res_lock:
                done_counter[0] += 1
                cur_n = done_counter[0]
                failed.append({"category": cat, "name": item["name"], "error": str(last_err)})
            if progress_cb:
                progress_cb(cur_n, total, f"건너뜀 ({cur_n}/{total}): {item['name']}")

        if total > 0:
            if progress_cb:
                progress_cb(0, total, f"총 {total}개 누락·변경 항목 병렬 동기화 시작...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futures = [pool.submit(_install_one, cat, item) for cat, item in tasks]
                concurrent.futures.wait(futures)
        else:
            if progress_cb:
                progress_cb(1, 1, "선택한 모든 항목이 이미 호스트와 일치합니다.")

        by_cat: Dict[str, int] = {}
        for inst in installed:
            ck = inst.get("category", "")
            by_cat[ck] = by_cat.get(ck, 0) + 1

        return {
            "ok": len(failed) == 0,
            "total_target_count": total,
            "installed_count": len(installed),
            "installed_by_category": by_cat,
            "failed_count": len(failed),
            "manual_warning_count": len(manual_warnings),
            "installed": installed,
            "failed": failed,
            "manual_warnings": manual_warnings,
            "diff_summary_before": diff_report["summary"],
        }


def pack_bundle_to_temp_zip(bundle_dir: Path, scratch_dir: Path) -> Path:
    """확장 패널·플러그인 번들 디렉토리를 심볼릭 링크 추적 및 UNIX 실행 권한(0755 등) 보존 상태로 임시 ZIP 패키징."""
    scratch_dir.mkdir(parents=True, exist_ok=True)
    real_dir = bundle_dir.resolve() if bundle_dir.is_symlink() else bundle_dir
    zip_path = scratch_dir / f"bundle_{hashlib.md5(f'{real_dir}:{time.time_ns()}'.encode()).hexdigest()[:14]}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(real_dir, followlinks=True):
            for fname in files:
                if fname == ".DS_Store":
                    continue
                fpath = Path(root) / fname
                if not safe_is_file(fpath):
                    continue
                rel = fpath.relative_to(real_dir).as_posix()
                try:
                    st = fpath.stat()
                    dt = time.localtime(max(315532800, int(st.st_mtime)))[:6]
                    zi = zipfile.ZipInfo(filename=rel, date_time=dt)
                    zi.compress_type = zipfile.ZIP_DEFLATED
                    mode = stat.S_IMODE(st.st_mode) or 0o644
                    zi.external_attr = ((stat.S_IFREG | mode) & 0xFFFF) << 16
                    zf.writestr(zi, fpath.read_bytes())
                except OSError:
                    continue
    return zip_path
