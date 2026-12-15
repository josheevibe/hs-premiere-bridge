# HS Premiere Bridge — Design System Master (`MASTER.md`)

## 1. 5-Line Product Direction (`unslop` Contract)

1. **Product:** 외부 맥북의 로컬 Premiere Pro에서 경량 프록시로 편집하고 본체 호스트 맥의 원본 스토리지·작업 환경·고화질 렌더링과 동기화하는 원격 편집 브릿지 앱이다.
2. **Character:** `차분한`, `정밀한`, `신뢰할 수 있는`
3. **World:** 편집실 하드웨어 콘솔과 알루미늄 맥 워크스테이션 (`Graphite` 중립 무채색 램프).
4. **Moments:**
   - 상단 연결 텔레메트리 스트립 (호스트-리모트 연결 경로, 로그인 계정, 플러그인 준비 상태 요약)
   - 호스트 디스크 및 프로젝트 패키지 브라우저 (원본 대비 프록시 절감량과 작업별 지정 수신 경로 제어)
5. **Signature:** 고정폭 경로·코드 토큰 (`SF Mono` `홈 › Movies › 작업폴더` 및 `HSB-` 연동 코드 칩 + `6pt` 연결 상태 점).

---

## 2. Quantitative Tokens (`Graphite` Neutral Ramp & `4pt` Grid)

| Token | Light Mode | Dark Mode | Rule |
| --- | --- | --- | --- |
| Sidebar Surface | Native `.sidebar` Vibrancy (`#F3F3F4`) | Native `.sidebar` Vibrancy (`#0F0F10`) | Width `232pt` (`200~260pt`), Row `32pt`, Gap `4pt` |
| Page Canvas | `#FAFAFA` | `#141415` | Zero chromatic tint |
| Group / Card Surface | `#FFFFFF` | `#19191B` | Radius `12pt`, No decorative drop-shadow |
| Input / Raised Row | `#F4F4F5` | `#232325` | Radius `8pt` (`12pt - 4pt` / `16pt - 8pt` rule), Height `32pt` |
| Hairline Border (`1pt`) | `rgba(23, 23, 23, 0.08)` | `rgba(237, 237, 237, 0.08)` | `8%` of Primary Text |
| Primary Text | `#171717` | `#EDEDED` | Contrast > `12:1` |
| Secondary Text | `#525252` | `#A1A1A6` | Contrast >= `4.5:1` |
| Muted Text & Icons | `#6E6E73` | `#8E8E95` | Contrast >= `4.5:1` on canvas/card |
| Primary CTA Button | Bg `#171717` / Text `#FAFAFA` | Bg `#EDEDED` / Text `#141415` | One Primary CTA per view |
| Single Accent | System `#0A84FF` | System `#0A84FF` | Active dot, selection check, progress fill only |
| Semantic Positive / Error | `#16A34A` / `#DC2626` | `#4CC38A` / `#E5484D` | Always paired with symbol + text |

---

## 3. Layout, CJK Typography & Anti-Slop Rules

- **4pt Scale:** `4, 8, 12, 16, 20, 24, 32, 40, 48pt`.
- **Unified Horizontal Baseline:** Sidebar traffic-light header `52pt` == Content toolbar `52pt` with continuous `1pt` bottom hairline.
- **Single Vertical Plumb Line:** Content left/right padding fixed to **`20pt`** from toolbar to list rows and bottom action bar.
- **Korean CJK Rules:**
  - Minimum font size floor: **`12pt` (`12px`)** — never shrink Korean text to `10~11pt`; shorten labels instead.
  - Font stack: `Apple SD Gothic Neo`, `-apple-system`, `Pretendard`, `sans-serif`. Monospace (`SF Mono`) restricted to IP, port, pairing codes, file paths, and `tabular-nums` file sizes.
  - Weight hierarchy: `400` (Body), `500` (Label / Control), `600` (Section / Title). Zero synthetic Korean italics (`italic`).
- **Strict Bans:** Zero emojis in UI, zero purple/indigo gradients, zero internal drop shadows, zero rainbow pill badges, zero exclamation marks (`!`) or "Not X, but Y" copy.
