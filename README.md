# HS Premiere Bridge v3.1.0

외부 맥북(리모트 클라이언트)의 Premiere Pro에서 본체 호스트 맥 및 NAS(`/Volumes/NAS`)의 파일시스템을 로컬 디스크처럼 마운트해 접근하고, 사전 프록시 인코딩 대기 없이 **Apple Silicon `VideoToolbox` 저지연 하드웨어 실시간 스트리밍 코덱(Fluid 방식)** 과 **실시간 부하 감지 하이브리드 화질 전환(ABR)** 으로 원격 편집하는 macOS 네이티브 솔루션입니다.

---

## 상용 앱 방식 원클릭 자동 업데이트 (`v3.1.0` 탑재 · DMG 수동 복사 불필요)

1. **호스트 본체 직결 자동 업데이트 (별도 서버·GitHub 없이도 즉시 동작):**
   - 호스트 맥에서 앱이 새 버전으로 업데이트되면, 리모트 맥북에서 앱을 실행하는 즉시 상단에 **`새 버전 업데이트 가능 — 지금 업데이트 및 재실행`** 배너가 자동으로 표시됩니다.
   - 버튼 한 번만 누르면 `.dmg` 파일을 옮길 필요 없이 백그라운드에서 새 `.app` 번들을 내려받아 `/Applications/HS Premiere Bridge.app` 교체·플러그인 갱신·앱 자동 재실행까지 완료됩니다.
2. **GitHub Releases 공식 연동 자동 업데이트:**
   - 하단 상태 표시줄의 **`업데이트 설정`**(또는 상단 메뉴 `HS Premiere Bridge > 업데이트 소스 설정...`, `Cmd+,`)에서 GitHub 저장소(`owner/repo`)를 등록하면 호스트 맥과 리모트 맥 모두 `GitHub Releases`의 최신 릴리스를 감지해 원클릭 자동 업데이트합니다.
   - 새 버전 GitHub 발행은 [publish_github_release.sh](file:///Users/admin/Documents/Gemini/HS-Premiere-Remote-Bridge/scripts/publish_github_release.sh) 스크립트 한 줄로 자동 업로드할 수 있습니다.
3. **기존 `v3.0.0` 리모트 맥북에서 DMG 복사 없이 `v3.1.0`으로 전환하는 명령어 (최초 1회):**
   - 리모트 맥북 터미널에서 `curl -fsSL http://<호스트_Tailscale_IP>:19765/update.sh | zsh` 를 실행하거나 브라우저에서 `http://<호스트_Tailscale_IP>:19765/update` 에 접속하면 DMG 복사 없이 즉시 `v3.1.0`으로 전환되며, 이후부터는 앱 내부 버튼으로 영구 자동 업데이트됩니다.
