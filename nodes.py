"""
SaveImageEx  –  ComfyUI 기본 SaveImage 호환 + WebP / JPEG 지원 + memo EXIF 저장

[filename_prefix 치환 구현 방침]

ComfyUI의 치환 시스템은 두 레이어로 나뉩니다:

  ① JS 프론트엔드 (saveImageExtraOutput.ts :: applyTextReplacements)
       %date:FORMAT%          – 커스텀 날짜 형식
       %NodeTitle.widget%     – 노드 위젯 값 (S&R 이름 또는 타이틀 기준)
     → 브라우저에서 백엔드 전송 직전에 치환됨.
       API 직접 호출 시에는 이 치환이 일어나지 않아 패턴이 그대로 도달함.

  ② Python 백엔드 (folder_paths.py :: get_save_image_path :: compute_vars)
       %width% %height%
       %year% %month% %day% %hour% %minute% %second%
     → get_save_image_path 내부에서 처리됨.

  이 노드는 ①을 Python에서 재현하여, API 직접 호출 시에도 동일하게 동작합니다.
  ②는 get_save_image_path 가 이미 처리하므로 중복 처리하지 않습니다.

  ※ Node name for S&R 은 프론트엔드 전용 프로퍼티로, 서버사이드 prompt JSON에
     포함되지 않습니다. API 직접 호출 시 노드 조회는 _meta.title 기준으로만
     동작하며, S&R 이름 기반 치환은 JS 레이어에서만 처리됩니다.
"""

import json
import os
import re
import struct
import time
import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo

import folder_paths
from comfy.cli_args import args

# piexif 는 선택적 의존성 (있으면 더 깔끔한 EXIF 생성)
try:
    import piexif
    _HAS_PIEXIF = True
except ImportError:
    _HAS_PIEXIF = False


# ────────────────────────────────────────────────────────────
#  JS formatDate 재현
# ────────────────────────────────────────────────────────────
# ComfyUI saveImageExtraOutput.ts 의 formatDate 와 동일한 토큰 집합.
# 단일 정규식 패스로 처리 (긴 토큰 우선 → 짧은 토큰 오염 방지).
#
# 지원 토큰:
#   yyyy  – 연도 4자리   (예: 2026)
#   yy    – 연도 2자리   (예: 26)
#   MM    – 월  제로패딩  (예: 04)
#   M     – 월  그대로   (예: 4)
#   dd    – 일  제로패딩  (예: 05)
#   d     – 일  그대로   (예: 5)
#   hh    – 시  제로패딩  (예: 09)
#   h     – 시  그대로   (예: 9)
#   mm    – 분  제로패딩  (예: 07)
#   m     – 분  그대로   (예: 7)
#   ss    – 초  제로패딩  (예: 03)
#   s     – 초  그대로   (예: 3)

def _format_date(fmt: str, t: time.struct_time) -> str:
    tokens = {
        'yyyy': str(t.tm_year),
        'yy':   str(t.tm_year)[-2:],
        'MM':   str(t.tm_mon).zfill(2),
        'M':    str(t.tm_mon),
        'dd':   str(t.tm_mday).zfill(2),
        'd':    str(t.tm_mday),
        'hh':   str(t.tm_hour).zfill(2),
        'h':    str(t.tm_hour),
        'mm':   str(t.tm_min).zfill(2),
        'm':    str(t.tm_min),
        'ss':   str(t.tm_sec).zfill(2),
        's':    str(t.tm_sec),
    }
    # 긴 토큰을 먼저 매칭하도록 내림차순 정렬
    pattern = '|'.join(re.escape(k) for k in sorted(tokens, key=len, reverse=True))
    return re.sub(pattern, lambda m: tokens[m.group(0)], fmt)


# ────────────────────────────────────────────────────────────
#  JS applyTextReplacements 재현 (Python 버전)
# ────────────────────────────────────────────────────────────

def _resolve_prefix(prefix: str, prompt=None) -> str:
    """
    ComfyUI JS applyTextReplacements 와 동일한 치환을 Python에서 수행합니다.
    API 직접 호출 시에도 %date:FORMAT% 및 %NodeTitle.widget% 가 정상 동작합니다.

    처리 순서:
      1. %date:FORMAT%      → _format_date 토큰 집합으로 변환 (서버 로컬 시각 기준)
      2. %NodeTitle.widget% → prompt dict 의 _meta.title 기준으로 노드 탐색 후
                              inputs 에서 위젯 값 치환.
                              값이 연결(list)이거나 None이면 원문 유지.

    점(.)이 없는 단독 토큰 (%width%, %year% 등) 은 get_save_image_path 내부
    compute_vars 가 처리하므로 이 함수에서는 건드리지 않습니다.

    ※ Node name for S&R 은 서버사이드 prompt JSON에 포함되지 않으므로
       title 기준 매칭만 수행합니다. S&R 이름 기반 치환은 JS 레이어 전용입니다.
    """
    now = time.localtime()

    # ── 1. %date:FORMAT% ──────────────────────────────────────
    prefix = re.sub(
        r'%date:(.*?)%',
        lambda m: _format_date(m.group(1), now),
        prefix,
    )

    # ── 2. %NodeTitle.widget% ─────────────────────────────────
    if prompt:
        # _meta.title → node 매핑 (첫 번째 매칭 우선, JS 동작과 동일)
        nodes_by_title: dict[str, dict] = {}
        for node in prompt.values():
            if not isinstance(node, dict):
                continue
            title = node.get('_meta', {}).get('title', '')
            if title:
                nodes_by_title.setdefault(title, node)

        def _node_sub(m: re.Match) -> str:
            inner = m.group(1)
            parts = inner.split('.')

            # 점 없는 단독 토큰 → compute_vars 가 처리할 Python-side 토큰. 원문 유지.
            if len(parts) != 2:
                return m.group(0)

            node_ref, widget_name = parts[0], parts[1]
            node = nodes_by_title.get(node_ref)
            if node is None:
                return m.group(0)

            val = node.get('inputs', {}).get(widget_name)
            # 연결(list) 또는 None → 치환 불가, 원문 유지
            if val is None or isinstance(val, list):
                return m.group(0)

            return str(val)

        prefix = re.sub(r'%([^%]+)%', _node_sub, prefix)

    return prefix


# ────────────────────────────────────────────────────────────
#  EXIF 유틸 (WebP / JPEG 공용)
# ────────────────────────────────────────────────────────────
#
# WebP 와 JPEG 의 EXIF 처리 방식 차이
# ─────────────────────────────────────────────────────────────
# JPEG APP1 마커:  [FF E1][길이][Exif\x00\x00][TIFF 데이터]
#   → Pillow 은 save(exif=...) 에 b"Exif\x00\x00<TIFF>" 형태를 기대.
#
# WebP EXIF 청크:  [EXIF][크기][TIFF 데이터]  ← prefix 없음
#   → Pillow >= 9.3.0 (PR #6582): save 시 b"Exif\x00\x00" prefix 를 제거 후 저장.
#   → Pillow < 9.3.0 (버그): prefix 를 제거하지 않고 그대로 저장.
#                             읽을 때 b"Exif\x00\x00" 를 다시 붙여서 반환하므로
#                             b"Exif\x00\x00Exif\x00\x00<TIFF>" 가 되어 piexif 파싱 실패.
#
# 대응:
#   _build_raw_tiff_bytes() — b"Exif\x00\x00" 없는 순수 TIFF 바이트 반환.
#   WebP: 이 값을 그대로 사용 → 모든 Pillow 버전에서 안전.
#   JPEG: b"Exif\x00\x00" + raw_tiff 로 조립 후 사용.
# ─────────────────────────────────────────────────────────────

_EXIF_PREFIX = b"Exif\x00\x00"


def _build_raw_tiff_bytes(payload: dict) -> bytes | None:
    """
    dict → JSON → 순수 TIFF 바이트열 (b"Exif\\x00\\x00" prefix 없음).

    piexif 가 있으면 사용 (dump 결과에서 prefix 제거).
    없으면 struct 로 최소 TIFF/EXIF 구조를 직접 조립.

    오프셋 레이아웃 (TIFF 헤더 기점):
      0  : TIFF 헤더          8 bytes  (II, 42, IFD0 오프셋=8)
      8  : IFD0               18 bytes (엔트리 1개: ExifSubIFD → 26)
      26 : ExifIFD            18 bytes (엔트리 1개: UserComment → 44)
      44 : UserComment 데이터 (가변 길이)
    """
    if not payload:
        return None

    json_str = json.dumps(payload, ensure_ascii=False)

    if _HAS_PIEXIF:
        try:
            uc_bytes = b"UNICODE\x00" + json_str.encode("utf-16-le")
            exif_dict = {"Exif": {piexif.ExifIFD.UserComment: uc_bytes}}
            raw = piexif.dump(exif_dict)
            # piexif.dump() 는 항상 b"Exif\x00\x00" + TIFF 를 반환
            if raw.startswith(_EXIF_PREFIX):
                raw = raw[len(_EXIF_PREFIX):]
            return raw
        except Exception:
            pass

    # ── piexif 없는 경우: struct 로 최소 TIFF 직접 조립 ──
    uc_value  = b"ASCII\x00\x00\x00" + json_str.encode("utf-8")
    uc_off    = 44   # TIFF 헤더 시작 기점 오프셋
    exifd_off = 26
    ifd0_off  = 8

    ifd0  = struct.pack("<H",    1)                              # 엔트리 수
    ifd0 += struct.pack("<HHII", 0x8769, 4, 1, exifd_off)       # ExifSubIFD 포인터
    ifd0 += struct.pack("<I",    0)                              # 다음 IFD 없음

    exifd  = struct.pack("<H",    1)                             # 엔트리 수
    exifd += struct.pack("<HHII", 0x9286, 7, len(uc_value), uc_off)  # UserComment
    exifd += struct.pack("<I",    0)                             # 다음 IFD 없음

    tiff = b"II" + struct.pack("<HI", 42, ifd0_off)             # TIFF 헤더

    return tiff + ifd0 + exifd + uc_value


def _exif_for_jpeg(raw_tiff: bytes | None) -> bytes | None:
    """JPEG 용: b"Exif\\x00\\x00" prefix 붙인 바이트열 반환."""
    if raw_tiff is None:
        return None
    return _EXIF_PREFIX + raw_tiff


def _build_exif_payload(prompt, extra_pnginfo, memo: str) -> dict:
    """WebP / JPEG 공용 EXIF payload dict 조립."""
    payload: dict = {}
    if prompt is not None:
        payload["prompt"] = prompt
    if extra_pnginfo is not None:
        payload.update(extra_pnginfo)
    if memo:
        payload["memo"] = memo
    return payload


# ────────────────────────────────────────────────────────────
#  노드
# ────────────────────────────────────────────────────────────

class SaveImageEx:
    """
    ComfyUI 기본 SaveImage와 99% 동일하되,
    · WebP (손실/무손실) 저장 지원
    · JPEG 저장 지원
    · 외부에서 전달받은 문자열(memo)을 메타데이터에 저장
    · API 직접 호출 시에도 %date:...% / %NodeTitle.widget% 정상 동작

    [filename_prefix 지원 패턴]
    ┌──────────────────────────────────────────────────────────┐
    │  JS-side (UI 또는 API 양쪽 동작)                         │
    │    %date:yyyy-MM-dd%   %date:hhmmss%                    │
    │    %NodeTitle.widget%  (예: %KSampler.seed%)             │
    │                                                          │
    │  Python-side (get_save_image_path 내부 compute_vars)     │
    │    %width%  %height%                                     │
    │    %year%  %month%  %day%  %hour%  %minute%  %second%    │
    │                                                          │
    │  내부 자동 처리                                           │
    │    _{counter:05}_  (항상 자동 부여, 제거 불가)            │
    └──────────────────────────────────────────────────────────┘
    """

    FORMATS = ["png", "webp (lossy)", "webp (lossless)", "jpeg"]

    def __init__(self):
        self.output_dir    = folder_paths.get_output_directory()
        self.type          = "output"
        self.prefix_append = ""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": (
                    "IMAGE",
                    {"tooltip": "저장할 이미지"},
                ),
                "filename_prefix": (
                    "STRING",
                    {
                        "default": "ComfyUI",
                        "tooltip": (
                            "파일명 접두사. 아래 패턴 사용 가능:\n"
                            "\n"
                            "[날짜/시간 — JS-side]\n"
                            "  %date:yyyy-MM-dd%  → 2026-05-04\n"
                            "  %date:hhmmss%      → 143022\n"
                            "  %date:yyyy-MM-dd%/%date:hhmmss%  → 폴더/파일명\n"
                            "\n"
                            "[노드 위젯 값 — JS-side]\n"
                            "  %KSampler.seed%\n"
                            "  %Empty Latent Image.width%\n"
                            "  %CheckpointLoaderSimple.ckpt_name%\n"
                            "\n"
                            "[이미지 크기 / 날짜 — Python-side]\n"
                            "  %width%  %height%\n"
                            "  %year%  %month%  %day%\n"
                            "  %hour%  %minute%  %second%\n"
                            "\n"
                            "/ 로 경로 구분 시 자동으로 서브폴더 생성."
                        ),
                    },
                ),
                "format": (
                    cls.FORMATS,
                    {
                        "default": "png",
                        "tooltip": (
                            "저장 포맷.\n"
                            "  png           – 무손실. 워크플로우 메타데이터 가장 안정적.\n"
                            "  webp (lossy)  – 손실 압축. lossy_quality 로 조정.\n"
                            "  webp (lossless) – 무손실 WebP. PNG보다 대체로 작음.\n"
                            "  jpeg          – 손실 압축. lossy_quality 로 조정.\n"
                            "                  투명도(알파) 채널 없음. EXIF에 메타데이터 저장."
                        ),
                    },
                ),
                "lossy_quality": (
                    "INT",
                    {
                        "default": 90,
                        "min": 1,
                        "max": 100,
                        "step": 1,
                        "tooltip": (
                            "손실 압축 품질 (webp lossy / jpeg 공용).\n"
                            "높을수록 고품질·대용량. webp (lossless) / png 선택 시 무시됨."
                        ),
                    },
                ),
                "png_compress": (
                    "INT",
                    {
                        "default": 4,
                        "min": 0,
                        "max": 9,
                        "step": 1,
                        "tooltip": "PNG zlib 압축 레벨. 0=비압축, 9=최대압축(느림). png 선택 시에만 유효.",
                    },
                ),
            },
            "optional": {
                "memo": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": True,
                        "tooltip": (
                            "이미지 메타데이터에 함께 저장할 메모·태그·외부 문자열.\n"
                            "  PNG  → tEXt 청크 'memo' 키\n"
                            "  WebP → EXIF UserComment JSON 내 'memo' 키\n"
                            "  JPEG → EXIF UserComment JSON 내 'memo' 키"
                        ),
                    },
                ),
            },
            "hidden": {
                "prompt":        "PROMPT",
                "extra_pnginfo": "EXTRA_PNGINFO",
            },
        }

    RETURN_TYPES  = ()
    FUNCTION      = "save_images"
    OUTPUT_NODE   = True
    CATEGORY      = "image"
    DESCRIPTION   = (
        "ComfyUI 기본 SaveImage 확장판.\n"
        "WebP(손실/무손실) + JPEG + memo 메타데이터 + API 직접 호출 시 %date:...% 정상 동작."
    )
    SEARCH_ALIASES = ["save", "save image", "webp", "jpeg", "export", "output image"]

    # ── 저장 포맷별 확장자 매핑 ──────────────────────────────
    _EXT: dict[str, str] = {
        "png":              "png",
        "webp (lossy)":     "webp",
        "webp (lossless)":  "webp",
        "jpeg":             "jpg",
    }

    def save_images(
        self,
        images,
        filename_prefix: str = "ComfyUI",
        format: str = "png",
        lossy_quality: int = 90,
        png_compress: int = 4,
        memo: str = "",
        prompt=None,
        extra_pnginfo=None,
    ):
        # ── JS-side 패턴 치환 (API 직접 호출 대비) ──────────
        # get_save_image_path 에 넘기기 전에 처리해야 Windows WinError 123 방지.
        filename_prefix = _resolve_prefix(
            filename_prefix + self.prefix_append,
            prompt,
        )

        # ── Python-side 치환 (%width%, %year% 등) ──────────
        # get_save_image_path 내부 compute_vars 가 처리.
        full_output_folder, filename, counter, subfolder, filename_prefix = (
            folder_paths.get_save_image_path(
                filename_prefix,
                self.output_dir,
                images[0].shape[1],  # width
                images[0].shape[0],  # height
            )
        )

        ext     = self._EXT.get(format, "png")
        results = []

        for batch_number, image in enumerate(images):
            i   = 255.0 * image.cpu().numpy()
            img = Image.fromarray(np.clip(i, 0, 255).astype(np.uint8))

            base_name = filename.replace("%batch_num%", str(batch_number))
            file      = f"{base_name}_{counter:05}_.{ext}"
            save_path = os.path.join(full_output_folder, file)

            # ── PNG ──────────────────────────────────────────
            if format == "png":
                metadata = None
                if not args.disable_metadata:
                    metadata = PngInfo()
                    if prompt is not None:
                        metadata.add_text("prompt", json.dumps(prompt))
                    if extra_pnginfo is not None:
                        for k, v in extra_pnginfo.items():
                            metadata.add_text(k, json.dumps(v))
                    if memo:
                        metadata.add_text("memo", memo)

                img.save(save_path, pnginfo=metadata, compress_level=png_compress)

            # ── WebP ─────────────────────────────────────────
            # WebP EXIF 청크는 b"Exif\x00\x00" prefix 없는 순수 TIFF 바이트를 사용.
            # _build_raw_tiff_bytes() 가 이미 prefix 를 제거한 값을 반환하므로
            # Pillow 버전에 무관하게 이중 prefix 버그를 회피.
            elif format in ("webp (lossy)", "webp (lossless)"):
                is_lossless = (format == "webp (lossless)")

                raw_tiff = None
                if not args.disable_metadata:
                    payload  = _build_exif_payload(prompt, extra_pnginfo, memo)
                    raw_tiff = _build_raw_tiff_bytes(payload)

                save_kwargs: dict = {
                    "lossless": is_lossless,
                    "method":   6,
                }
                if not is_lossless:
                    save_kwargs["quality"] = lossy_quality
                if raw_tiff is not None:
                    save_kwargs["exif"] = raw_tiff  # prefix 없는 순수 TIFF

                img.save(save_path, "WEBP", **save_kwargs)

            # ── JPEG ─────────────────────────────────────────
            # JPEG APP1 는 b"Exif\x00\x00" + TIFF 형태를 기대.
            # _exif_for_jpeg() 로 prefix 를 붙여서 전달.
            elif format == "jpeg":
                # JPEG 는 알파 채널 미지원 → RGB 강제 변환
                if img.mode in ("RGBA", "LA", "P"):
                    img = img.convert("RGB")

                jpeg_exif = None
                if not args.disable_metadata:
                    payload   = _build_exif_payload(prompt, extra_pnginfo, memo)
                    jpeg_exif = _exif_for_jpeg(_build_raw_tiff_bytes(payload))

                save_kwargs = {
                    "quality":  lossy_quality,
                    "optimize": True,
                }
                if jpeg_exif is not None:
                    save_kwargs["exif"] = jpeg_exif

                img.save(save_path, "JPEG", **save_kwargs)

            results.append(
                {"filename": file, "subfolder": subfolder, "type": self.type}
            )
            counter += 1

        return {"ui": {"images": results}}