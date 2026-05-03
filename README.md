# ComfyUI_SaveImageEx

ComfyUI 기본 `SaveImage` 노드를 99% 그대로 유지하면서 두 가지 기능을 추가한 확장 저장 노드입니다.

- **WebP 저장** — 손실(lossy) / 무손실(lossless) 선택, 품질(quality) 설정
- **memo 입력** — 외부 문자열(프롬프트 태그, 작업 ID, API 응답 등)을 이미지 메타데이터에 직접 임베드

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

### 입력

#### required

| 파라미터 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `images` | IMAGE | — | 저장할 이미지 |
| `filename_prefix` | STRING | `"ComfyUI"` | 파일명 접두사. `%date:yyyy-MM-dd%`, `%KSampler.seed%` 같은 동적 형식 가능 |
| `format` | COMBO | `"png"` | `png` / `webp (lossy)` / `webp (lossless)` |
| `webp_quality` | INT | `90` | WebP **손실** 압축 품질 (1~100). lossy 선택 시에만 유효 |
| `png_compress` | INT | `4` | PNG zlib 압축 레벨 (0=비압축, 9=최대압축). png 선택 시에만 유효 |

#### optional

| 파라미터 | 타입 | 기본값 | 설명 |
|---|---|---|---|
| `memo` | STRING (multiline) | `""` | 이미지 메타데이터에 추가로 저장할 임의 텍스트 |

#### hidden (자동)

| 파라미터 | 설명 |
|---|---|
| `prompt` | ComfyUI 워크플로우 JSON |
| `extra_pnginfo` | ComfyUI 추가 메타데이터 (workflow 등) |

---

## memo 가 어디에 저장되는가

### PNG

`PngInfo`의 `tEXt` 청크에 `memo` 키로 저장됩니다.

```
tEXt chunk → key: "memo"  value: <memo 문자열>
tEXt chunk → key: "prompt" value: <workflow JSON>
tEXt chunk → key: "workflow" value: <workflow JSON>
```

Python으로 확인:
```python
from PIL import Image
img = Image.open("ComfyUI_00001_.png")
print(img.info.get("memo"))
print(img.info.get("prompt"))
```

### WebP

EXIF `UserComment` (태그 0x9286) 필드에 JSON 형식으로 저장됩니다.

```json
{
  "prompt": { ... },
  "workflow": { ... },
  "memo": "여기에 메모 텍스트"
}
```

Python으로 확인:
```python
import json
from PIL import Image

img  = Image.open("ComfyUI_00001_.webp")
exif = img.getexif().get_ifd(0x8769)   # ExifIFD
raw  = exif.get(0x9286, b"")           # UserComment

# ASCII prefix 8 bytes 제거 후 파싱
data = json.loads(raw[8:].decode("utf-8", errors="replace"))
print(data.get("memo"))
```

---

## WebP 포맷 상세

| 포맷 | 설명 |
|---|---|
| `webp (lossy)` | 손실 압축. `webp_quality` 값으로 품질 조정 (높을수록 고화질·대용량) |
| `webp (lossless)` | 무손실 압축. PNG 대비 파일 크기가 대체로 작음. `webp_quality` 값은 무시됨 |

> WebP 파일을 ComfyUI에 드래그-드롭해서 워크플로우를 불러오는 기능은  
> ComfyUI 버전에 따라 지원 여부가 다를 수 있습니다.  
> PNG는 항상 안정적으로 워크플로우 불러오기가 됩니다.

---

## 의존성

| 라이브러리 | 필수 여부 | 역할 |
|---|---|---|
| `Pillow` | **필수** | 이미지 저장 (ComfyUI 기본 포함) |
| `numpy` | **필수** | 텐서 변환 (ComfyUI 기본 포함) |
| `piexif` | **선택** | WebP EXIF 생성 개선. 없어도 동작함 |

`piexif`가 없을 경우, 순수 `struct`로 최소 EXIF 바이트를 직접 조립해서 저장합니다.  
더 확실히 쓰고 싶다면:
```bash
pip install piexif
```

---

## 외부 자동화 파이프라인 활용 예

외부 API나 스크립트에서 문자열을 받아 워크플로우를 실행할 때,  
중간 노드를 통과만 하고 이미지에 남지 않던 문자열을 `memo`에 연결해두면  
생성 이미지 파일 자체에 해당 정보가 보존됩니다.

```
[String from API] ──→ [Any Intermediate Node] ──→ memo
                                                        ↘
[KSampler] ──→ [VAE Decode] ──→ images ──→ 💾 Save Image Ex
```
