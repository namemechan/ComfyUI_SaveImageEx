"""
SaveImageEx  –  ComfyUI 기본 SaveImage 호환 + WebP 지원 + memo EXIF 저장

[filename_prefix 치환 구현 방침]

ComfyUI의 치환 시스템은 두 레이어로 나뉩니다:

  ① JS 프론트엔드 (saveImageExtraOutput.ts :: applyTextReplacements)
       %date:FORMAT%          – 커스텀 날짜 형식
       %NodeTitle.widget%     – 노드 위젯 값
     → 브라우저에서 백엔드 전송 직전에 치환됨.
       API 직접 호출 시에는 이 치환이 일어나지 않아 패턴이 그대로 도달함.

  ② Python 백엔드 (folder_paths.py :: get_save_image_path :: compute_vars)
       %width% %height%
       %year% %month% %day% %hour% %minute% %second%
     → get_save_image_path 내부에서 처리됨.

  이 노드는 ①을 Python에서 재현하여, API 직접 호출 시에도 동일하게 동작하도록 합니다.
  ②는 get_save_image_path 가 이미 처리하므로 중복 처리하지 않습니다.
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

    처리 순서:
      1. %date:FORMAT%         → 위의 _format_date 토큰 집합으로 변환
      2. %NodeTitle.widget%    → prompt dict 에서 해당 노드 위젯 값으로 변환
         (S&R 이름 우선, 없으면 title 로 fallback)
         연결(list) 이 아닌 직접 값만 치환.

    %width% %height% %year% 등 Python-side 토큰은 get_save_image_path 가 처리하므로
    이 함수에서는 건드리지 않습니다.
    """
    now = time.localtime()

    # ── 1. %date:FORMAT% ──────────────────────────────────────
    def _date_sub(m: re.Match) -> str:
        return _format_date(m.group(1), now)

    prefix = re.sub(r'%date:(.*?)%', _date_sub, prefix)

    # ── 2. %NodeTitle.widget% or %SRName.widget% ──────────────
    if prompt:
        # Python-side 단독 토큰 (점 없음) 은 get_save_image_path 가 처리 → 건드리지 않음
        _PYTHON_SIDE_TOKENS = {'width', 'height', 'year', 'month', 'day', 'hour', 'minute', 'second'}

        # 노드 S&R 이름 → (title, inputs) 인덱스 미리 구성
        # prompt 구조: { "node_id": { "class_type":..., "_meta": {"title":...}, "inputs":{...} } }
        nodes_by_sr:    dict[str, dict] = {}
        nodes_by_title: dict[str, dict] = {}

        for node in prompt.values():
            if not isinstance(node, dict):
                continue
            meta   = node.get('_meta', {})
            title  = meta.get('title', '')
            # S&R 이름은 보통 _meta 안에 없지만, 일부 버전에서 포함될 수 있음
            sr_name = (meta.get('properties', {}) or {}).get('Node name for S&R', '')

            if sr_name:
                nodes_by_sr.setdefault(sr_name, node)
            if title:
                nodes_by_title.setdefault(title, node)

        def _node_sub(m: re.Match) -> str:
            inner = m.group(1)
            parts = inner.split('.')
            # 점 없는 단독 토큰은 Python-side 처리 또는 미지원 → 원문 유지
            if len(parts) != 2:
                return m.group(0)
            node_ref, widget_name = parts[0], parts[1]
            # 혹시 Python-side 토큰과 겹치면 원문 유지
            if inner in _PYTHON_SIDE_TOKENS:
                return m.group(0)
            # S&R 이름 우선, 없으면 title
            node = nodes_by_sr.get(node_ref) or nodes_by_title.get(node_ref)
            if node is None:
                return m.group(0)
            val = node.get('inputs', {}).get(widget_name)
            # 연결(list) 은 치환 불가, None 도 치환 안 함
            if val is None or isinstance(val, list):
                return m.group(0)
            return str(val)

        prefix = re.sub(r'%([^%]+)%', _node_sub, prefix)

    return prefix


# ────────────────────────────────────────────────────────────
#  EXIF 유틸
# ────────────────────────────────────────────────────────────

def _build_exif_bytes(payload: dict) -> bytes | None:
    """
    dict → JSON → EXIF UserComment 바이트 열.
    piexif 가 있으면 사용, 없으면 struct 로 최소 EXIF 직접 조립.
    """
    if not payload:
        return None

    json_str = json.dumps(payload, ensure_ascii=False)

    if _HAS_PIEXIF:
        try:
            uc_bytes = b"UNICODE\x00" + json_str.encode("utf-16-le")
            exif_dict = {"Exif": {piexif.ExifIFD.UserComment: uc_bytes}}
            return piexif.dump(exif_dict)
        except Exception:
            pass

    # ── piexif 없는 경우: 최소 TIFF/EXIF 직접 조립 ──
    # 오프셋 레이아웃 (TIFF 헤더 시작 기준):
    #   0  : TIFF 헤더 8 bytes
    #   8  : IFD0 (1 entry, SubIFD → ExifIFD)  18 bytes
    #   26 : ExifIFD (1 entry, UserComment)     18 bytes
    #   44 : UserComment 데이터
    uc_value  = b"ASCII\x00\x00\x00" + json_str.encode("utf-8")
    uc_off    = 44
    exifd_off = 26
    ifd0_off  = 8

    ifd0   = struct.pack("<H",    1)
    ifd0  += struct.pack("<HHII", 0x8769, 4, 1, exifd_off)
    ifd0  += struct.pack("<I",    0)

    exifd  = struct.pack("<H",    1)
    exifd += struct.pack("<HHII", 0x9286, 7, len(uc_value), uc_off)
    exifd += struct.pack("<I",    0)

    tiff = b"II" + struct.pack("<HI", 42, ifd0_off)

    return b"Exif\x00\x00" + tiff + ifd0 + exifd + uc_value


# ────────────────────────────────────────────────────────────
#  노드
# ────────────────────────────────────────────────────────────

class SaveImageEx:
    """
    ComfyUI 기본 SaveImage와 99% 동일하되,
    · WebP (손실/무손실) 저장 지원
    · 외부에서 전달받은 문자열(memo)을 메타데이터에 저장
    · API 직접 호출 시에도 %date:...% 등 JS-side 패턴 정상 동작
    """

    FORMATS = ["png", "webp (lossy)", "webp (lossless)"]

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
                            "파일명 접두사.\n"
                            "JS-side: %date:yyyy-MM-dd%  %NodeTitle.widget%\n"
                            "Python-side: %width% %height% %year% %month% %day% %hour% %minute% %second%"
                        ),
                    },
                ),
                "format": (
                    cls.FORMATS,
                    {"default": "png"},
                ),
                "webp_quality": (
                    "INT",
                    {
                        "default": 90,
                        "min": 1,
                        "max": 100,
                        "step": 1,
                        "tooltip": "WebP 손실(lossy) 압축 품질. 높을수록 고품질·대용량.",
                    },
                ),
                "png_compress": (
                    "INT",
                    {
                        "default": 4,
                        "min": 0,
                        "max": 9,
                        "step": 1,
                        "tooltip": "PNG zlib 압축 레벨. 0=비압축, 9=최대압축(느림).",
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
                            "PNG → PNGInfo 'memo' 키\n"
                            "WebP → EXIF UserComment JSON 내 'memo' 키"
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
        "WebP(손실/무손실) + memo 메타데이터 + API 직접 호출 시 %date:...% 정상 동작."
    )
    SEARCH_ALIASES = ["save", "save image", "webp", "export", "output image"]

    def save_images(
        self,
        images,
        filename_prefix: str = "ComfyUI",
        format: str = "png",
        webp_quality: int = 90,
        png_compress: int = 4,
        memo: str = "",
        prompt=None,
        extra_pnginfo=None,
    ):
        # JS-side 패턴 치환 (API 직접 호출 대비)
        # get_save_image_path 에 넘기기 전에 처리해야 Windows WinError 123 방지
        filename_prefix = _resolve_prefix(
            filename_prefix + self.prefix_append,
            prompt,
        )

        # Python-side 치환(%width% 등)은 get_save_image_path 내부 compute_vars 가 처리
        full_output_folder, filename, counter, subfolder, filename_prefix = (
            folder_paths.get_save_image_path(
                filename_prefix,
                self.output_dir,
                images[0].shape[1],  # width
                images[0].shape[0],  # height
            )
        )

        results = []

        for batch_number, image in enumerate(images):
            i   = 255.0 * image.cpu().numpy()
            img = Image.fromarray(np.clip(i, 0, 255).astype(np.uint8))

            base_name = filename.replace("%batch_num%", str(batch_number))

            # ── PNG ──────────────────────────────────────────
            if format == "png":
                file      = f"{base_name}_{counter:05}_.png"
                save_path = os.path.join(full_output_folder, file)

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
            else:
                is_lossless = (format == "webp (lossless)")
                file        = f"{base_name}_{counter:05}_.webp"
                save_path   = os.path.join(full_output_folder, file)

                exif_bytes = None
                if not args.disable_metadata:
                    payload: dict = {}
                    if prompt is not None:
                        payload["prompt"] = prompt
                    if extra_pnginfo is not None:
                        payload.update(extra_pnginfo)
                    if memo:
                        payload["memo"] = memo
                    exif_bytes = _build_exif_bytes(payload)

                save_kwargs: dict = {
                    "lossless": is_lossless,
                    "method":   6,
                }
                if not is_lossless:
                    save_kwargs["quality"] = webp_quality
                if exif_bytes is not None:
                    save_kwargs["exif"] = exif_bytes

                img.save(save_path, "WEBP", **save_kwargs)

            results.append(
                {"filename": file, "subfolder": subfolder, "type": self.type}
            )
            counter += 1

        return {"ui": {"images": results}}
