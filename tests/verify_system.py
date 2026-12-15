#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HS Premiere Remote Bridge — 실제 macOS 환경 End-to-End 자동 검증 테스트
검증 항목:
  1. 호스트 맥 Adobe Premiere Pro / Media Encoder 버전 및 시스템 .epr 프리셋 탐색
  2. 호스트 5대 환경(폰트, MOGRT, LUT, 프리셋, 플러그인) 매니페스트 스캔 속도 및 정합성
  3. 상위 버전(Premiere 2026 XML Version=44) .prproj 생성 -> 의존성 추출 & 하위 버전(Premiere 2024 XML Version=42) 무손실 다운그레이드 호환 패치
  4. 실제 샘플 MP4 영상 하드웨어 가속(avconvert) 프록시 변환 + 외부 폴더 경량 에셋 자동 수집
  5. 로컬 브릿지 데몬 기동 후 Pull(리모트 다운로드) -> 리모트 편집 & 신규 에셋 추가 -> Push(호스트 역전송 & 백업 & 자동 버전 패치) 통합 검증
"""

import gzip
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "server"))

from auth_manager import decode_pairing_code, encode_pairing_url
from bridge_daemon import BridgeRequestHandler, BridgeState, discover_export_presets
from env_migrator import EnvironmentMigrator, inspect_prproj_requirements
import proxy_engine
from proxy_engine import (
    detect_encoder_backend,
    detect_installed_adobe_apps,
    download_file_resilient,
    ensure_prproj_version_compatibility,
    import_host_files_to_remote_project,
    prepare_project_for_remote,
    pull_project_to_remote,
    push_project_from_remote,
    read_prproj_xml_version,
    upload_asset_resilient,
)


def create_test_mp4(video_path: Path) -> None:
    """워크스페이스 내 실제 샘플 MP4를 복사하여 실제 비디오 스트림 프록시 인코딩을 검증(없으면 Swift 생성 폴백)."""
    workspace_dir = ROOT_DIR.parent
    for cand in workspace_dir.rglob("*.mp4"):
        try:
            if cand.is_file() and 10_000 < cand.stat().st_size < 50_000_000:
                shutil.copy2(cand, video_path)
                return
        except OSError:
            continue
    swift_code = """
import AVFoundation
import CoreVideo
import Foundation

let outURL = URL(fileURLWithPath: CommandLine.arguments[1])
try? FileManager.default.removeItem(at: outURL)
let writer = try! AVAssetWriter(outputURL: outURL, fileType: .mp4)
let settings: [String: Any] = [
    AVVideoCodecKey: AVVideoCodecType.h264,
    AVVideoWidthKey: 1920,
    AVVideoHeightKey: 1080
]
let input = AVAssetWriterInput(mediaType: .video, outputSettings: settings)
let adaptor = AVAssetWriterInputPixelBufferAdaptor(
    assetWriterInput: input,
    sourcePixelBufferAttributes: [
        kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_32ARGB),
        kCVPixelBufferWidthKey as String: 1920,
        kCVPixelBufferHeightKey as String: 1080
    ]
)
writer.add(input)
writer.startWriting()
writer.startSession(atSourceTime: .zero)

var buf: CVPixelBuffer?
CVPixelBufferCreate(kCFAllocatorDefault, 1920, 1080, kCVPixelFormatType_32ARGB, nil, &buf)
for frame in 0..<15 {
    while !input.isReadyForMoreMediaData { Thread.sleep(forTimeInterval: 0.01) }
    let t = CMTime(value: CMTimeValue(frame), timescale: 15)
    adaptor.append(buf!, withPresentationTime: t)
}
input.markAsFinished()
let sem = DispatchSemaphore(value: 0)
writer.finishWriting { sem.signal() }
sem.wait()
"""
    with tempfile.NamedTemporaryFile("w", suffix=".swift", delete=False) as sf:
        sf.write(swift_code)
        swift_file = Path(sf.name)
    try:
        subprocess.run(["/usr/bin/swift", str(swift_file), str(video_path)], check=True, capture_output=True)
    finally:
        swift_file.unlink(missing_ok=True)


def create_test_wav(wav_path: Path) -> None:
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(b"\x00\x00\x00\x00" * 4800)


def create_mock_prproj(prproj_path: Path, xml_version: int, media_paths: list) -> None:
    file_tags = "\n".join(f"  <Media><ActualMediaFilePath>{p}</ActualMediaFilePath></Media>" for p in media_paths)
    xml_doc = f"""<?xml version="1.0" encoding="UTF-8"?>
<PremiereData Version="{xml_version}">
  <ProjectSettings name="TestRemoteEdit"/>
{file_tags}
  <TextLayer>
    <FontName>Pretendard-Bold</FontName>
  </TextLayer>
  <VideoFilterComponent>
    <MatchName>AE.RedGiant.Looks</MatchName>
  </VideoFilterComponent>
</PremiereData>
"""
    with gzip.open(prproj_path, "wb") as gz:
        gz.write(xml_doc.encode("utf-8"))


def main() -> None:
    print("▶ [1/5] Adobe Premiere Pro / Media Encoder 및 인코더 탐색 검증...")
    apps = detect_installed_adobe_apps()
    presets = discover_export_presets()
    enc = detect_encoder_backend()
    print(f"   - 감지된 Premiere: {[a['name'] + ' v' + a['version'] for a in apps['premiere']]}")
    print(f"   - 감지된 Media Encoder: {[a['name'] + ' v' + a['version'] for a in apps['ame']]}")
    print(f"   - 감지된 내보내기 프리셋(.epr): {len(presets)}개 (1순위: {presets[0]['label'] if presets else '없음'})")
    print(f"   - 하드웨어 프록시 인코더: {enc}")
    assert enc != "none", "비디오 인코더가 감지되어야 합니다."
    assert len(presets) > 0, "최소 1개 이상의 .epr 프리셋이 감지되어야 합니다."

    print("▶ [2/5] 호스트 5대 환경(폰트/MOGRT/LUT/프리셋/플러그인) 스캔 검증...")
    t0 = time.time()
    migrator = EnvironmentMigrator()
    manifest = migrator.build_full_manifest()
    elapsed = time.time() - t0
    print(f"   - 스캔 소요시간: {elapsed:.2f}초 | 결과: {manifest['counts']}")
    assert "fonts" in manifest["categories"] and "plugins" in manifest["categories"]

    with tempfile.TemporaryDirectory(prefix="hs_ppro_bridge_test_") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        host_proj_dir = tmp_root / "HostProject"
        ext_sfx_dir = tmp_root / "ExternalSFX"
        remote_ws_dir = tmp_root / "RemoteMacWorkspace"
        host_proj_dir.mkdir()
        ext_sfx_dir.mkdir()
        remote_ws_dir.mkdir()

        raw_video = host_proj_dir / "Footage" / "CamA_1080p.mp4"
        raw_video.parent.mkdir()
        create_test_mp4(raw_video)

        external_bgm = ext_sfx_dir / "Opening_Theme.wav"
        create_test_wav(external_bgm)

        host_prproj = host_proj_dir / "Episode_Test.prproj"
        create_mock_prproj(host_prproj, xml_version=42, media_paths=[str(raw_video), str(external_bgm)])

        print("▶ [3/5] .prproj 의존성 파서 및 이종 프리미어 버전 자동 호환 패처 검증...")
        req = inspect_prproj_requirements(host_prproj)
        assert "Pretendard-Bold" in req["used_fonts"], "사용 폰트 추출 실패"
        assert "AE.RedGiant.Looks" in req["used_effects"], "서드파티 이펙트 추출 실패"
        assert str(external_bgm) in req["referenced_files"], "외부 참조 미디어 경로 추출 실패"

        # 상위 버전(Version=44, Premiere 2026) -> 하위 버전(Major=24, Version=42) 다운그레이드 테스트
        compat_test_file = tmp_root / "Newer2026.prproj"
        create_mock_prproj(compat_test_file, xml_version=44, media_paths=[str(raw_video)])
        patch_res = ensure_prproj_version_compatibility(compat_test_file, target_premiere_major=24)
        assert patch_res["patched"] is True and read_prproj_xml_version(compat_test_file) == 42
        print(f"   - 이종 버전 패치 검증 통과: XML v{patch_res['source_xml_version']} -> v{patch_res['target_xml_version']}")

        print("▶ [4/5] 하드웨어 가속 프록시 생성 & 외부 경량 에셋 패키징 검증...")
        # 테스트 클립이 작으므로 passthrough 임계값을 0MB로 두어 실제 avconvert 인코딩 강제 검증
        meta = prepare_project_for_remote(host_prproj, preset_key="720p_h264", small_video_passthrough_mb=0)
        proxy_files = list((host_proj_dir / "_RemoteProxies").glob("*_Proxy.mov"))
        ext_collected = list((host_proj_dir / "_RemoteAssets" / "External").glob("*Opening_Theme.wav"))
        assert len(proxy_files) == 1 and proxy_files[0].stat().st_size > 0, "프록시 영상 생성 실패"
        assert len(ext_collected) == 1, "외부 경량 에셋 자동 수집 실패"
        print(f"   - 프록시 생성 완료: {proxy_files[0].name} ({proxy_files[0].stat().st_size} bytes)")
        print(f"   - 외부 음원 자동 수집 완료: {ext_collected[0].name}")

        print("▶ [5/5] 브릿지 서버 기동 후 Host ↔ Remote Pull / 편집 / 신규 에셋 Push 통합 검증...")
        state = BridgeState(mode="host", port=0, token="test-secret", workspace_dir=remote_ws_dir)
        summary_meta = {k: v for k, v in meta.items() if k not in {"media_mappings", "sync_files"}}
        state.projects[meta["project_id"]] = summary_meta

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), BridgeRequestHandler)
        httpd.bridge_state = state  # type: ignore[attr-defined]
        actual_port = httpd.server_address[1]
        server_url = f"http://127.0.0.1:{actual_port}"
        t_srv = threading.Thread(target=httpd.serve_forever, daemon=True)
        t_srv.start()

        try:
            # 1) 호스트 원격 파일시스템 브라우징 & 작업별 새 폴더 생성(/api/fs/*) 검증
            hdrs = {"X-Bridge-Token": "test-secret", "Content-Type": "application/json"}
            with urllib.request.urlopen(
                urllib.request.Request(f"{server_url}/api/fs/roots", headers=hdrs), timeout=10
            ) as r_roots:
                roots_json = json.loads(r_roots.read().decode("utf-8"))
            assert roots_json["ok"] is True and len(roots_json["roots"]) >= 1
            host_user_name = roots_json["host_user"]
            host_home_path = roots_json["host_home"]

            with urllib.request.urlopen(
                urllib.request.Request(
                    f"{server_url}/api/fs/list?path={urllib.parse.quote(str(host_proj_dir))}", headers=hdrs
                ),
                timeout=10,
            ) as r_list:
                list_json = json.loads(r_list.read().decode("utf-8"))
            assert any(e["kind"] == "prproj" and e["name"] == "Episode_Test.prproj" for e in list_json["entries"])

            # 리모트에서 호스트의 원하는 위치에 이번 작업 전용 추가 소스 폴더 직접 생성
            with urllib.request.urlopen(
                urllib.request.Request(
                    f"{server_url}/api/fs/mkdir",
                    data=json.dumps({"parent_path": str(tmp_root), "folder_name": "EpTest_CustomHostImports/03_추가소스"}).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                ),
                timeout=10,
            ) as r_mk:
                mk_json = json.loads(r_mk.read().decode("utf-8"))
            custom_host_target_dir = Path(mk_json["created_path"])
            assert custom_host_target_dir.is_dir(), "호스트 사용자 지정 폴더 원격 생성 실패"

            # 2) 작업자가 지정한 리모트 개별 로컬 작업 폴더(custom_local_dir)로 프로젝트 Pull
            custom_remote_proj_dir = remote_ws_dir / "MyEpisode_Dedicated_Folder"
            pull_res = pull_project_to_remote(
                host_url=server_url,
                project_id=meta["project_id"],
                remote_workspace_root=remote_ws_dir,
                token="test-secret",
                custom_local_dir=custom_remote_proj_dir,
                custom_host_import_dir=str(custom_host_target_dir),
            )
            pulled_prproj = Path(pull_res["local_prproj_path"])
            assert pulled_prproj.parent == custom_remote_proj_dir.resolve(), "사용자 지정 리모트 작업 폴더 배치 실패"

            # 3) 호스트의 다른 로컬 폴더에 있는 BGM 파일을 탐색기로 선택해 리모트 프로젝트 '02_HostBGM' 폴더로 불러오기
            host_library_bgm = ext_sfx_dir / "Library_Action_BGM.wav"
            create_test_wav(host_library_bgm)
            imp_res = import_host_files_to_remote_project(
                host_url=server_url,
                host_file_paths=[str(host_library_bgm)],
                local_project_root=custom_remote_proj_dir,
                project_id=meta["project_id"],
                remote_dest_subdir="02_HostBGM",
                token="test-secret",
            )
            assert imp_res["ok"] is True and (custom_remote_proj_dir / "02_HostBGM" / "Library_Action_BGM.wav").is_file()

            # 4) 리모트 맥북에서:
            #    (a) 작업 폴더 내 직접 만든 하위 폴더(04_Subtitles/SubCard.wav) 추가 -> 하위 폴더 구조 유지 검증
            #    (b) 맥북 외부 폴더(Downloads 시뮬레이션) 파일 끌어다 쓰기 -> 임의 고정 폴더가 아닌 custom_host_target_dir 에 원래 파일명으로 저장 검증
            #    (c) 파인더 SMB 경로(/Volumes/<host_user>/Movies/SMB_Dragged_Clip.mp4) 끌어다 쓰기 -> 중복 업로드 없이 호스트 실제 경로 번역 검증
            remote_sub_dir = custom_remote_proj_dir / "04_Subtitles"
            remote_sub_dir.mkdir()
            remote_tree_file = remote_sub_dir / "SubCard_Sound.wav"
            create_test_wav(remote_tree_file)

            remote_downloads_dir = tmp_root / "RemoteMacDownloads"
            remote_downloads_dir.mkdir()
            remote_external_dragged = remote_downloads_dir / "Client_External_Whoosh.wav"
            create_test_wav(remote_external_dragged)

            simulated_smb_clip = f"/Volumes/{host_user_name}/Movies/SMB_Dragged_Clip.mp4"

            create_mock_prproj(
                pulled_prproj,
                xml_version=44,
                media_paths=[
                    str(raw_video),
                    str(remote_tree_file),
                    str(remote_external_dragged),
                    simulated_smb_clip,
                ],
            )

            # 5) 리모트 -> 호스트 Push (사용자 지정 호스트 수신 폴더 적용)
            push_res = push_project_from_remote(
                host_url=server_url,
                project_id=meta["project_id"],
                local_prproj_path=pulled_prproj,
                token="test-secret",
                custom_host_import_dir=str(custom_host_target_dir),
                organize_by_type=False,
            )
            assert push_res["ok"] is True
            # (a) 프로젝트 내부 하위 폴더 구조(04_Subtitles/SubCard_Sound.wav) 그대로 호스트 프로젝트에 보존되었는지 확인
            assert (host_proj_dir / "04_Subtitles" / "SubCard_Sound.wav").is_file(), "프로젝트 하위 폴더 트리 보존 실패"
            # (b) 맥북 외부에서 끌어온 파일이 난수 접두어 없이 사용자가 지정한 호스트 폴더(custom_host_target_dir)에 정확히 저장되었는지 확인!
            expected_custom_saved = custom_host_target_dir / "Client_External_Whoosh.wav"
            assert expected_custom_saved.is_file(), f"사용자 지정 호스트 경로에 파일이 저장되지 않음: {expected_custom_saved}"
            # (c) 파인더 SMB 경로가 호스트 실제 경로(/Users/<host_user>/Movies/SMB_Dragged_Clip.mp4)로 정확히 번역되었는지 확인!
            smb_maps = push_res.get("smb_translated_mappings", [])
            assert len(smb_maps) == 1 and smb_maps[0]["host_original_abs"] == f"{host_home_path}/Movies/SMB_Dragged_Clip.mp4"
            # (d) 호스트 _remote_bridge_meta.json 에 지정 폴더 저장 경로와 SMB 번역 경로가 모두 기록되었는지 확인
            updated_host_meta = json.loads((host_proj_dir / "_remote_bridge_meta.json").read_text(encoding="utf-8"))
            mapped_host_paths = {m.get("host_original_abs") for m in updated_host_meta.get("media_mappings", [])}
            assert str(expected_custom_saved.resolve()) in mapped_host_paths
            assert f"{host_home_path}/Movies/SMB_Dragged_Clip.mp4" in mapped_host_paths
            assert read_prproj_xml_version(host_prproj) == 42

            print("   - 호스트 원격 파일 탐색 & 새 폴더 생성 검증 완료!")
            print(f"   - 작업자 지정 호스트 폴더 저장 완료: {expected_custom_saved}")
            print(f"   - 파인더 SMB 드래그 경로 자동 번역 완료: {simulated_smb_clip} -> {smb_maps[0]['host_original_abs']}")

            print("▶ [6/6] 외부 인터넷 HTTPS 연동 코드 · 멀티 청크 분할 전송 · 리버스 프록시 보안 격리 검증...")
            sample_https = "https://studio-remote-edit.trycloudflare.com"
            https_code = encode_pairing_url(sample_https)
            assert https_code.startswith("HSB-") and decode_pairing_code(https_code) == sample_https

            # 리버스 프록시(Cf-Connecting-Ip) 경유 외부 요청 시 로컬 소켓이어도 무인증 차단(401) 검증
            state.auth.create_or_update_user("testadmin", "pass1234", role="admin")
            ext_unauth_req = urllib.request.Request(
                f"{server_url}/api/status",
                headers={"Cf-Connecting-Ip": "203.0.113.55"},
            )
            blocked_401 = False
            try:
                urllib.request.urlopen(ext_unauth_req, timeout=5)
            except urllib.error.HTTPError as he:
                blocked_401 = (he.code == 401)
            assert blocked_401, "외부 터널 경유 무인증 요청이 401로 차단되어야 합니다."

            # 로그인 세션 발급 후 Cf-Connecting-Ip 경유 정상 접근 및 멀티 청크 분할 업로드/Range 다운로드 검증
            sess = state.auth.login("testadmin", "pass1234", device_name="TestMacBook")
            orig_up_chunk = proxy_engine.UPLOAD_CHUNK_BYTES
            orig_dl_range = proxy_engine.DOWNLOAD_RANGE_BYTES
            proxy_engine.UPLOAD_CHUNK_BYTES = 4096
            proxy_engine.DOWNLOAD_RANGE_BYTES = 4096
            try:
                multi_chunk_src = tmp_root / "MultiChunk_25KB.bin"
                payload_bytes = (b"HS_BRIDGE_CHUNK_TEST_" * 1300)[:25000]
                multi_chunk_src.write_bytes(payload_bytes)
                up_chunk_res = upload_asset_resilient(
                    base_url=server_url,
                    project_id=meta["project_id"],
                    src_file=multi_chunk_src,
                    dest_rel="Chunked_Result.bin",
                    target_host_dir=str(custom_host_target_dir),
                    token=sess["token"],
                )
                saved_chunk_file = Path(up_chunk_res["saved_to"])
                assert saved_chunk_file.is_file() and saved_chunk_file.read_bytes() == payload_bytes

                range_dl_dest = tmp_root / "Range_Downloaded_25KB.bin"
                q_stream = urllib.parse.urlencode({"path": str(saved_chunk_file)})
                download_file_resilient(
                    f"{server_url}/api/fs/stream?{q_stream}",
                    range_dl_dest,
                    headers={"X-Bridge-Token": sess["token"], "Cf-Connecting-Ip": "203.0.113.55"},
                    expected_size=len(payload_bytes),
                )
                assert range_dl_dest.read_bytes() == payload_bytes
            finally:
                proxy_engine.UPLOAD_CHUNK_BYTES = orig_up_chunk
                proxy_engine.DOWNLOAD_RANGE_BYTES = orig_dl_range
            print(f"   - 외부 HTTPS 연동 코드({https_code[:20]}...), 401 보안 격리, 멀티 청크 업로드/다운로드 무결성 검증 완료!")
        finally:
            httpd.shutdown()
            httpd.server_close()

    print("\n✅ 모든 시스템 통합 테스트(6/6)를 완벽하게 통과했습니다!")


if __name__ == "__main__":
    main()
