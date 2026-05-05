# ComfyUI_SaveImageEx

ComfyUI 기본 `SaveImage` 노드를 99% 그대로 유지하면서 기능을 추가한 확장 저장 노드입니다.

- **WebP 저장** — 손실(lossy) / 무손실(lossless) 선택
- **JPEG 저장** — 손실 압축, 투명도 채널 자동 변환
- **memo 입력** — 외부 문자열을 이미지 메타데이터에 직접 임베드
- **API 직접 호출 시 filename_prefix 패턴 정상 동작** — `%date:...%`, `%NodeTitle.widget%`

---

## 설치

```
ComfyUI/custom_nodes/ComfyUI_SaveImageEx/
    __init__.py
    nodes.py
    README.md
```

폴더째로 `custom_nodes`에 넣고 ComfyUI 재시작.

---

## 노드: 💾 Save Image Ex

**카테고리** `image`

---

## filename_prefix 지원 패턴 전체

ComfyUI의 파일명 치환 시스템은 두 레이어로 나뉩니다. 이 노드는 양쪽 모두 지원합니다.

### JS-side 패턴 (UI 및 API 직접 호출 양쪽 동작)

#### 날짜·시간 — `%date:FORMAT%`

| 토큰 | 의미 | 예시 |
|---|---|---|
| `yyyy` | 연도 4자리 | `2026` |
| `yy` | 연도 2자리 | `26` |
| `MM` | 월 (0패딩) | `05` |
| `M` | 월 (패딩 없음) | `5` |
| `dd` | 일 (0패딩) | `04` |
| `d` | 일 (패딩 없음) | `4` |
| `hh` | 시 24h (0패딩) | `09` |
| `h` | 시 (패딩 없음) | `9` |
| `mm` | 분 (0패딩) | `07` |
| `m` | 분 (패딩 없음) | `7` |
| `ss` | 초 (0패딩) | `03` |
| `s` | 초 (패딩 없음) | `3` |

```
# 예시
%date:yyyy-MM-dd%/%date:hhmmss%
→ 2026-05-04/143022
```

> UI에서 사용 시 클라이언트(브라우저) 시각 기준.  
> API 직접 호출 시 서버 로컬 시각 기준으로 Python에서 처리.

#### 노드 위젯 값 — `%NodeTitle.widget_name%`

워크플로 내 임의 노드의 위젯 값을 파일명에 삽입합니다.

```
%KSampler.seed%
%Empty Latent Image.width%
%CheckpointLoaderSimple.ckpt_name%
%KSampler.cfg%
%KSampler.sampler_name%
```

- **NodeTitle**: 노드 우클릭 → Properties → **Node name for S&R** (없으면 노드 타이틀)
- 같은 타입 노드가 여러 개일 경우 S&R 이름으로 구분
- API 직접 호출 시에는 `_meta.title` 기준으로만 조회됨 (S&R 이름은 프론트엔드 전용)
- 값이 노드 연결(링크)이면 치환 불가, 원문 유지

---

### Python-side 패턴 (get_save_image_path 내부 처리)

| 토큰 | 의미 | 비고 |
|---|---|---|
| `%width%` | 이미지 픽셀 너비 | 실제 저장 이미지 기준 |
| `%height%` | 이미지 픽셀 높이 | 실제 저장 이미지 기준 |
| `%year%` | 연도 | 서버 로컬 시각 |
| `%month%` | 월 (0패딩 2자리) | 서버 로컬 시각 |
| `%day%` | 일 (0패딩 2자리) | 서버 로컬 시각 |
| `%hour%` | 시 (0패딩 2자리) | 서버 로컬 시각 |
| `%minute%` | 분 (0패딩 2자리) | 서버 로컬 시각 |
| `%second%` | 초 (0패딩 2자리) | 서버 로컬 시각 |

---

### 내부 자동 처리

| 항목 | 설명 |
|---|---|
| `_{counter:05}_` | 폴더 내 기존 파일 최대 번호 + 1. **제거 불가.** |
| `%batch_num%` | 배치 이미지 처리 시 자동 삽입. 배치 1장이면 `0` 고정. |

---

### 활용 예시

```
# 날짜 폴더 + 시간 파일명
%date:yyyy-MM-dd%/%date:hhmmss%

# 날짜 폴더 + 시드
%date:yyyy-MM-dd%/seed_%KSampler.seed%

# 해상도 분류 폴더
%width%x%height%/%date:yyyy-MM-dd%/image

# 모델 + 샘플러 + CFG 기록
%CheckpointLoaderSimple.ckpt_name%/%KSampler.sampler_name%_cfg%KSampler.cfg%

# Python-side 날짜 + 시드
%year%%month%%day%_%hour%%minute%%second%_%KSampler.seed%
```

---

## 입력 파라미터

### required

| 파라미터 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `images` | IMAGE | — | 저장할 이미지 |
| `filename_prefix` | STRING | `"ComfyUI"` | 파일명 접두사. 위의 동적 패턴 사용 가능 |
| `format` | COMBO | `"png"` | `png` / `webp (lossy)` / `webp (lossless)` / `jpeg` |
| `lossy_quality` | INT | `90` | 손실 압축 품질 1~100 (webp lossy / jpeg 공용). lossless / png 시 무시 |
| `png_compress` | INT | `4` | PNG zlib 압축 레벨 0~9. png 선택 시에만 유효 |

### optional

| 파라미터 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `memo` | STRING (multiline) | `""` | 이미지 메타데이터에 추가로 저장할 임의 텍스트 |

### hidden (자동)

| 파라미터 | 설명 |
|---|---|
| `prompt` | ComfyUI 워크플로우 JSON |
| `extra_pnginfo` | ComfyUI 추가 메타데이터 (workflow 등) |

---

## 포맷별 상세

| 포맷 | 알파채널 | 메타데이터 방식 | 워크플로 불러오기 |
|---|---|---|---|
| `png` | ✅ | tEXt 청크 | ✅ 안정적 |
| `webp (lossy)` | ✅ | EXIF UserComment JSON | 버전에 따라 상이 |
| `webp (lossless)` | ✅ | EXIF UserComment JSON | 버전에 따라 상이 |
| `jpeg` | ❌ (자동 RGB 변환) | EXIF UserComment JSON | ❌ 미지원 |

---

## memo 가 어디에 저장되는가

### PNG

`PngInfo`의 `tEXt` 청크에 `memo` 키로 저장됩니다.

```python
from PIL import Image
img = Image.open("ComfyUI_00001_.png")
print(img.info.get("memo"))
print(img.info.get("prompt"))
```

### WebP / JPEG

EXIF `UserComment` (태그 0x9286) 필드에 JSON 형식으로 저장됩니다.

```json
{
  "prompt": { ... },
  "workflow": { ... },
  "memo": "여기에 메모 텍스트"
}
```

```python
import json
from PIL import Image

img  = Image.open("ComfyUI_00001_.webp")  # 또는 .jpg
exif = img.getexif().get_ifd(0x8769)      # ExifIFD
raw  = exif.get(0x9286, b"")              # UserComment

# ASCII prefix 8 bytes 제거 후 파싱
data = json.loads(raw[8:].decode("utf-8", errors="replace"))
print(data.get("memo"))
```

---

## 의존성

| 라이브러리 | 필수 여부 | 역할 |
|---|---|---|
| `Pillow` | **필수** | 이미지 저장 (ComfyUI 기본 포함) |
| `numpy` | **필수** | 텐서 변환 (ComfyUI 기본 포함) |
| `piexif` | **선택** | WebP / JPEG EXIF 생성 개선. 없어도 동작함 |

`piexif` 미설치 시 `struct`로 최소 EXIF 바이트를 직접 조립합니다.

```bash
pip install piexif
```

---

## 외부 자동화 파이프라인 활용 예

```
[String from API] ──→ [Any Intermediate Node] ──→ memo
                                                        ↘
[KSampler] ──→ [VAE Decode] ──→ images ──→ 💾 Save Image Ex
```
