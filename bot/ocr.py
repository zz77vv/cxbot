"""单线程隔离的离线 OCR 服务（懒加载 ddddocr + 自适应阈值切分 + 按钮精确匹配）。

相对 v3 的改动集中在三块，接口与错误码保持不变（drop-in）：
  1) 性能：列投影/行包围盒从逐像素 Python 循环改为 C 级 bytes 切片 + getbbox，
     分段阈值从固定三元组改为 Otsu 自适应（固定值仍作兜底）。实测分段阶段快 1~2 个数量级。
  2) 命中率：白字黑底自动反色、过宽切片二次切分（粘连）、切片上采样、
     引擎返回 -1/NaN 步宽容跳过、新增「概率求和」兜底层。
  3) 运维：忙时排队等待而不是直接 OCRBusyOrClosed、超时后引擎自愈重建、
     失败样本可按 OCR_DEBUG_DIR 落盘、暴露 ocr_stats()。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import time
import unicodedata
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps

from .targets import OCR_IGNORE_BUTTON_KEYWORDS, OCR_MIN_CONFIDENCE

log = logging.getLogger(__name__)

# 兼容旧常量名；现在只作为 Otsu 的自适应兜底阈值
SEGMENT_THRESHOLDS = (115, 140, 90)

MIN_SEG_INK_COLS = 5      # 单列墨点数的判定门槛
MIN_SEG_WIDTH = 12        # 有效切块最小宽度
SEG_MERGE_GAP = 15        # 相邻切片合并间隔
SPLIT_WIDTH_RATIO = 1.7   # 超过中位宽度 1.7 倍视为粘连，二次切分
FAST_PATH_CONFIDENCE = 0.92  # 首视图达到该置信度且候选唯一时跳过第二视图
MODEL_INPUT_MIN_HEIGHT = 48  # 低于该高度上采样，ddddocr beta 对矮字更敏感
DEBUG_DIR_ENV = "OCR_DEBUG_DIR"


class OCRError(RuntimeError):
    def __init__(self, code: str, confidence: float | None = None):
        self.code = code
        self.confidence = confidence
        super().__init__(code)


@dataclass(frozen=True)
class CaptchaCandidate:
    row: int
    col: int
    label: str
    normalized: str


def normalize_text(text: str) -> str:
    norm = unicodedata.normalize("NFKC", text or "")
    return "".join(ch for ch in norm if ch.isalnum() or "\u4e00" <= ch <= "\u9fff").lower()


def extract_captcha_candidates(message, *, only_callback: bool = False) -> list[CaptchaCandidate]:
    """提取参与识别的候选按钮。

    only_callback=True 时只保留 KeyboardButtonCallback（含密码按钮），
    避免把 URL / 切页按钮算进索引，导致 OCR 选中的下标点不到东西。
    """
    items: list[CaptchaCandidate] = []
    for r, row in enumerate(getattr(message, "buttons", None) or []):
        for c, btn in enumerate(row):
            if only_callback:
                inner = getattr(btn, "button", None)
                if inner is None or not hasattr(inner, "data"):
                    continue
                if getattr(inner, "requires_password", False):
                    continue
            label = (getattr(btn, "text", None) or "").strip()
            norm = normalize_text(label)
            if not norm:
                continue
            if any(kw in label or kw in norm for kw in OCR_IGNORE_BUTTON_KEYWORDS):
                continue
            items.append(CaptchaCandidate(r, c, label, norm))
    return items


def _to_png_bytes(img: Image.Image) -> bytes:
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _default_engine_factory():
    # 懒加载 ddddocr/onnxruntime，降低启动耗时和闲时内存占用
    with warnings.catch_warnings():
        import ddddocr

        return ddddocr.DdddOcr(beta=True, show_ad=False)


# ---------------------------------------------------------------- 图像预处理

def _ink_bbox(img: Image.Image, threshold: int):
    """返回墨迹包围盒（C 级实现），threshold 以下的像素视为墨迹。"""
    mask = img.point(lambda v: 255 if v <= threshold else 0)
    return mask.getbbox()


def _col_ink_counts(binary: Image.Image) -> list[int]:
    """按列统计墨点数量。binary 为 mode=L 的二值图（墨=0，底=255）。

    用 bytes 扩展切片把逐像素循环交给 C：等价 O(W*H)，但快 1~2 个数量级。
    """
    w, _h = binary.size
    raw = binary.tobytes()
    return [raw[x::w].count(0) for x in range(w)]


def _otsu_threshold(gray: Image.Image) -> int:
    hist = gray.histogram()[:256]
    total = sum(hist)
    if not total:
        return 128
    sum_all = sum(i * c for i, c in enumerate(hist))
    sum_b = 0.0
    weight_b = 0
    best = -1.0
    threshold = 128
    for value, count in enumerate(hist):
        weight_b += count
        if not weight_b:
            continue
        weight_f = total - weight_b
        if not weight_f:
            break
        sum_b += value * count
        mean_b = sum_b / weight_b
        mean_f = (sum_all - sum_b) / weight_f
        var = weight_b * weight_f * (mean_b - mean_f) ** 2
        if var > best:
            best = var
            threshold = value
    return threshold


def _threshold_candidates(gray: Image.Image) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for t in (_otsu_threshold(gray), *SEGMENT_THRESHOLDS):
        t = max(20, min(235, int(t)))
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _looks_light_on_dark(gray: Image.Image) -> bool:
    """边框一圈偏暗 → 认为是白字黑底，需要反色后再做投影。"""
    w, h = gray.size
    if w < 4 or h < 4:
        return False
    samples: list[int] = []
    step_x = max(1, w // 32)
    step_y = max(1, h // 32)
    for x in range(0, w, step_x):
        samples.append(gray.getpixel((x, 1)))
        samples.append(gray.getpixel((x, h - 2)))
    for y in range(0, h, step_y):
        samples.append(gray.getpixel((1, y)))
        samples.append(gray.getpixel((w - 2, y)))
    return bool(samples) and (sum(samples) / len(samples)) < 110


def _prepare_gray(image: Image.Image) -> Image.Image:
    gray = image.convert("L")
    if _looks_light_on_dark(gray):
        gray = ImageOps.invert(gray)
    return gray


def _upscale_for_model(img: Image.Image) -> Image.Image:
    if img.height >= MODEL_INPUT_MIN_HEIGHT:
        return img
    scale = min(4, max(2, MODEL_INPUT_MIN_HEIGHT // max(1, img.height)))
    return img.resize((img.width * scale, img.height * scale), Image.Resampling.LANCZOS)


def _segment_band(denoised: Image.Image, threshold: int) -> list[list[int]]:
    bw = denoised.point(lambda v: 0 if v <= threshold else 255)
    bw_w, bw_h = bw.size
    col_counts = _col_ink_counts(bw)

    segments: list[list[int]] = []
    in_seg = False
    start = 0
    for x, cnt in enumerate(col_counts):
        if cnt >= MIN_SEG_INK_COLS and not in_seg:
            in_seg = True
            start = x
        elif cnt < MIN_SEG_INK_COLS and in_seg:
            in_seg = False
            if x - start >= MIN_SEG_WIDTH:
                segments.append([start, x])
    if in_seg and bw_w - start >= MIN_SEG_WIDTH:
        segments.append([start, bw_w])

    merged: list[list[int]] = []
    for seg in segments:
        if merged and seg[0] - merged[-1][1] < SEG_MERGE_GAP:
            merged[-1][1] = seg[1]
        else:
            merged.append(seg)
    return merged


def _segment_with_fallback(denoised: Image.Image) -> tuple[list[list[int]], int]:
    used = SEGMENT_THRESHOLDS[0]
    merged: list[list[int]] = []
    for threshold in _threshold_candidates(denoised):
        merged = _segment_band(denoised, threshold)
        if len(merged) >= 2:
            used = threshold
            break
    return merged, used


def _split_wide_segments(segments: list[list[int]]) -> list[list[int]]:
    """宽度异常大的切片按中位宽度均分，处理字符粘连导致的少切。"""
    if len(segments) < 2:
        return segments
    widths = sorted(right - left for left, right in segments)
    median = widths[len(widths) // 2]
    if median < MIN_SEG_WIDTH:
        return segments
    out: list[list[int]] = []
    for left, right in segments:
        width = right - left
        if width >= median * SPLIT_WIDTH_RATIO:
            parts = max(2, min(4, round(width / median)))
            step = width / parts
            for i in range(parts):
                out.append([int(left + i * step), int(left + (i + 1) * step)])
        else:
            out.append([left, right])
    return out


def _ink_band(gray: Image.Image, width: int, height: int) -> Image.Image | None:
    """整图墨迹包围盒兜底：固定比例带切不出东西时用它重新定位文本行。"""
    threshold = min(200, max(90, _otsu_threshold(gray)))
    bbox = _ink_bbox(gray, threshold)
    if not bbox:
        return None
    _left, top, _right, bottom = bbox
    band_h = bottom - top
    if band_h < 12 or band_h > height * 0.9:
        return None
    pad = max(2, int(band_h * 0.12))
    return gray.crop((0, max(0, top - pad), width, min(height, bottom + pad)))


# ---------------------------------------------------------------- 引擎交互

def _decode_charsets(result) -> tuple[str, float | None] | None:
    """把 ddddocr probability 输出解码成文本。

    与旧实现相比：对 -1 / NaN / 越界步宽容跳过，而不是整张图抛 InvalidProbabilities；
    时间步去重保留空白符语义（空白步重置 prev），避免把相邻同字误合并。
    """
    charsets = result.get("charsets") or []
    probs = result.get("probability") or []
    if not charsets or not probs:
        return None

    chars: list[str] = []
    scores: list[float] = []
    prev = None
    for row in probs:
        if not row:
            prev = None
            continue
        idx = max(range(len(row)), key=row.__getitem__)
        best = row[idx]
        if not math.isfinite(best) or best <= 0:
            prev = None
            continue
        ch = charsets[idx] if idx < len(charsets) else ""
        if not ch:
            prev = None
            continue
        if idx != prev:
            chars.append(ch)
        scores.append(float(best))
        prev = idx
    return "".join(chars), (sum(scores) / len(scores) if scores else 0.0)


def _classify_with_confidence(image_bytes: bytes, engine) -> tuple[str, float | None]:
    result = engine.classification(image_bytes, probability=True, png_fix=True)
    if isinstance(result, str):
        return result, None
    if result.get("text") is not None:
        conf = result.get("confidence")
        return str(result.get("text") or ""), (float(conf) if conf is not None else None)
    decoded = _decode_charsets(result)
    if decoded is None:
        return "", None
    return decoded


def _posterior_scores(result, allowed: set[str]) -> dict[str, float] | None:
    """把整段字符概率按时步 top-k 求和到候选字上，作为最后一级投票依据。"""
    charsets = result.get("charsets") or []
    probs = result.get("probability") or []
    if not charsets or not probs:
        return None
    agg: dict[str, float] = {}
    for row in probs:
        if not row:
            continue
        ranked = sorted(range(len(row)), key=row.__getitem__, reverse=True)[:3]
        for idx in ranked:
            value = row[idx]
            if not math.isfinite(value) or value <= 0:
                continue
            ch = charsets[idx] if idx < len(charsets) else ""
            if ch and ch in allowed:
                agg[ch] = agg.get(ch, 0.0) + float(value)
    return agg or None


def _safe_posterior(image_bytes: bytes, engine, allowed: set[str]) -> dict[str, float] | None:
    try:
        raw = engine.classification(image_bytes, probability=True, png_fix=True)
    except (StopIteration, RuntimeError):
        return None
    if not isinstance(raw, dict):
        return None
    return _posterior_scores(raw, allowed)


def _tight_crop_with_padding(
    band: Image.Image, left: int, right: int, *, threshold: int = 160, border: int = 10
) -> Image.Image:
    """按墨迹紧致裁剪字符并在四周补纯白留白，提升边缘识别率。"""
    sub = band.crop((left, 0, right, band.size[1]))
    sw, sh = sub.size
    bbox = _ink_bbox(sub, threshold)
    if bbox:
        top = max(0, bbox[1] - 2)
        bottom = min(sh, bbox[3] + 3)
        if bottom - top >= 4:
            sub = sub.crop((0, top, sw, bottom))
    padded = ImageOps.expand(sub, border=border, fill=255)
    return _upscale_for_model(padded.convert("RGB"))


def _safe_classify(image_bytes: bytes, engine) -> tuple[str, float | None] | None:
    try:
        return _classify_with_confidence(image_bytes, engine)
    except (StopIteration, RuntimeError):
        return None


def _match_unique_candidate(target_char: str, candidate_labels: list[str], conf: float) -> tuple[int, str, float]:
    matched_indices = [i for i, label in enumerate(candidate_labels) if label == target_char]
    if len(matched_indices) != 1:
        raise OCRError("NonUniqueCandidateMatch")
    return matched_indices[0], target_char, conf


def _valid(score: float | None) -> bool:
    return score is not None and math.isfinite(score) and 0 <= score <= 1


# ---------------------------------------------------------------- 主流程

def recognize_duplicate_char_sync(
    image_bytes: bytes,
    candidate_labels: list[str],
    engine,
) -> tuple[int, str, float]:
    """识别「点击图中出现两次的字」验证码（紧致补白 + 双视图 + 微旋投票 + 整行兜底）。"""
    if not candidate_labels:
        raise OCRError("InvalidCandidates")

    with Image.open(BytesIO(image_bytes)) as src:
        image = src.convert("RGB")

    width, height = image.size
    if width < 100 or height < 80:
        raise OCRError("InvalidImageSize")

    gray = _prepare_gray(image)
    band = gray.crop((0, int(height * 0.35), width, int(height * 0.90)))
    denoised = band.filter(ImageFilter.MedianFilter(size=3))
    merged, used_threshold = _segment_with_fallback(denoised)

    # 固定比例带切不出东西时，改用整图墨迹包围盒重试
    if len(merged) < 2:
        alt = _ink_band(gray, width, height)
        if alt is not None and alt.size != band.size:
            alt_denoised = alt.filter(ImageFilter.MedianFilter(size=3))
            alt_merged, alt_threshold = _segment_with_fallback(alt_denoised)
            if len(alt_merged) > len(merged):
                band, denoised = alt, alt_denoised
                merged, used_threshold = alt_merged, alt_threshold

    merged = _split_wide_segments(merged)

    charset = "".join(dict.fromkeys(ch for label in candidate_labels for ch in label))
    candidate_set = set(candidate_labels)
    engine.set_ranges(charset)

    counts: dict[str, int] = {}
    confs: dict[str, float] = {}
    saw_invalid_conf = False
    saw_low_conf = False
    segment_crops: list[Image.Image] = []
    segment_bytes: list[list[bytes]] = []
    segment_best: list[tuple[str, float] | None] = []

    # 1. 第一级：切分单字 + 严苛双视图一致校验（首视图高置信度时跳过第二视图）
    if len(merged) >= 2:
        for left, right in merged:
            crop = _tight_crop_with_padding(band, left, right, threshold=max(150, used_threshold + 20))
            segment_crops.append(crop)
            views = (crop, ImageOps.autocontrast(ImageOps.grayscale(crop)).convert("RGB"))
            view_bytes = [(_to_png_bytes(views[0]))]
            readings = [_classify_with_confidence(view_bytes[0], engine)]

            first_text = normalize_text(readings[0][0])
            first_conf = readings[0][1]
            if (
                first_text
                and first_text[0] in candidate_set
                and _valid(first_conf)
                and first_conf >= FAST_PATH_CONFIDENCE
                and first_text[0] in candidate_labels
            ):
                fast = _match_unique_candidate(first_text[0], candidate_labels, float(first_conf))
                counts[first_text[0]] = counts.get(first_text[0], 0) + 1
                confs[first_text[0]] = min(confs.get(first_text[0], float(first_conf)), float(first_conf))
                segment_best.append((first_text[0], float(first_conf)))
                segment_bytes.append(view_bytes)
                if len(counts) == 1 and counts[first_text[0]] >= 2:
                    return fast
                continue

            view_bytes.append(_to_png_bytes(views[1]))
            readings.append(_classify_with_confidence(view_bytes[1], engine))
            segment_bytes.append(view_bytes)
            texts = [normalize_text(t) for t, _ in readings]
            scores = [s for _, s in readings]

            # 记录单视图中置信度最高的候选字，供第二级微旋/放宽投票使用
            best_single: tuple[str, float] | None = None
            for t, s in zip(texts, scores):
                if t and t[0] in candidate_set and s is not None and math.isfinite(s) and OCR_MIN_CONFIDENCE <= s <= 1:
                    if best_single is None or s > best_single[1]:
                        best_single = (t[0], s)
            segment_best.append(best_single)

            if not texts[0] or texts[0] != texts[1]:
                continue
            if any(s is None or not math.isfinite(s) or not 0 <= s <= 1 for s in scores):
                saw_invalid_conf = True
                continue
            sc = min(scores)
            if sc < OCR_MIN_CONFIDENCE:
                saw_low_conf = True
                continue
            ch = texts[0][0]
            counts[ch] = counts.get(ch, 0) + 1
            confs[ch] = min(confs.get(ch, sc), sc)

        duplicates = [ch for ch, n in counts.items() if n >= 2]
        if len(duplicates) == 1:
            return _match_unique_candidate(duplicates[0], candidate_labels, confs[duplicates[0]])

    # 若既没有命中，且完全因为无效/低置信度导致无有效计票，直接维持原错误语义
    if len(merged) >= 2 and not counts and (saw_invalid_conf or saw_low_conf):
        if saw_invalid_conf:
            raise OCRError("InvalidConfidence")
        raise OCRError("LowConfidence")

    # 2. 第二级：对倾斜/被细线遮挡的切分块先试去细线切片，再试 ±10° 微旋与单视图投票兜底
    if len(segment_crops) >= 2:
        vote_counts: dict[str, int] = {}
        vote_confs: dict[str, float] = {}
        for idx, crop in enumerate(segment_crops):
            best = segment_best[idx]
            if best is None:
                left, right = merged[idx]
                denoised_crop = _tight_crop_with_padding(
                    denoised, left, right, threshold=max(150, used_threshold + 20)
                )
                fallback_views = (
                    denoised_crop,
                    crop.rotate(-10, resample=Image.Resampling.BICUBIC, fillcolor=(255, 255, 255)),
                    crop.rotate(10, resample=Image.Resampling.BICUBIC, fillcolor=(255, 255, 255)),
                )
                for fv in fallback_views:
                    reading = _safe_classify(_to_png_bytes(fv), engine)
                    if reading is None:
                        continue
                    t, s = normalize_text(reading[0]), reading[1]
                    if t and t[0] in candidate_set and s is not None and math.isfinite(s) and OCR_MIN_CONFIDENCE <= s <= 1:
                        if best is None or s > best[1]:
                            best = (t[0], s)
                        if s >= 0.75:
                            break
            if best is not None:
                ch, sc = best
                vote_counts[ch] = vote_counts.get(ch, 0) + 1
                vote_confs[ch] = min(vote_confs.get(ch, sc), sc)
        vote_dups = [ch for ch, n in vote_counts.items() if n >= 2]
        if len(vote_dups) == 1:
            return _match_unique_candidate(vote_dups[0], candidate_labels, vote_confs[vote_dups[0]])

    # 3. 第三级：整行直接识别兜底（应对轻度粘连或投影切分不全）
    clean_band = denoised.point(lambda v: 0 if v <= 140 else 255).convert("RGB")
    line_views = (
        ImageOps.expand(clean_band, border=10, fill=(255, 255, 255)),
        ImageOps.expand(band.convert("RGB"), border=10, fill=(255, 255, 255)),
    )
    for lv in line_views:
        reading = _safe_classify(_to_png_bytes(lv), engine)
        if reading is None:
            continue
        txt, sc = normalize_text(reading[0]), reading[1]
        if not _valid(sc) or sc < OCR_MIN_CONFIDENCE:
            continue
        line_counts: dict[str, int] = {}
        for ch in txt:
            if ch in candidate_set:
                line_counts[ch] = line_counts.get(ch, 0) + 1
        line_dups = [ch for ch, n in line_counts.items() if n >= 2]
        if len(line_dups) == 1:
            return _match_unique_candidate(line_dups[0], candidate_labels, sc)

    # 4. 第四级：概率求和投票（不依赖 argmax 文本，抗噪更强）
    #    前三级都要求「字面完全一致」，这里改成「每块字概率累加取最大」，
    #    对低质量图（轻微模糊/压缩噪点）往往还能捞回来。
    if len(segment_crops) >= 2:
        agg_counts: dict[str, int] = {}
        agg_scores: dict[str, float] = {}
        for idx, crop in enumerate(segment_crops):
            views = segment_bytes[idx] if idx < len(segment_bytes) else []
            best_char: str | None = None
            best_score = 0.0
            for vb in views or [_to_png_bytes(crop)]:
                agg = _safe_posterior(vb, engine, candidate_set)
                if not agg:
                    continue
                ch, score = max(agg.items(), key=lambda kv: kv[1])
                if score > best_score:
                    best_char, best_score = ch, score
            if best_char is None:
                continue
            agg_counts[best_char] = agg_counts.get(best_char, 0) + 1
            agg_scores[best_char] = agg_scores.get(best_char, 0.0) + best_score
        top = sorted(agg_counts.items(), key=lambda kv: kv[1], reverse=True)
        if top and top[0][1] >= 2:
            runner = top[1][1] if len(top) > 1 else 0
            if top[0][1] > runner:
                ch = top[0][0]
                conf = min(0.99, agg_scores[ch] / max(1, agg_counts[ch]))
                return _match_unique_candidate(ch, candidate_labels, conf)

    if len(merged) < 2:
        raise OCRError("SegmentationFailed")
    raise OCRError("RecognitionDisagreement")


# ---------------------------------------------------------------- 服务封装

def _debug_dump(image_bytes: bytes, candidate_labels: list[str], code: str) -> None:
    target = os.environ.get(DEBUG_DIR_ENV)
    if not target:
        return
    try:
        root = Path(target)
        root.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(image_bytes).hexdigest()[:16]
        stamp = int(time.time())
        (root / f"{stamp}_{code}_{digest}.png").write_bytes(image_bytes)
        (root / f"{stamp}_{code}_{digest}.json").write_text(
            json.dumps({"code": code, "labels": candidate_labels, "ts": stamp}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        log.debug("OCR 调试样本落盘失败", exc_info=True)


class OCRService:
    def __init__(
        self,
        timeout: float = 20.0,
        engine_factory=None,
        queue_timeout: float | None = None,
    ):
        self.timeout = timeout
        self.queue_timeout = queue_timeout if queue_timeout is not None else timeout
        self._engine_factory = engine_factory or _default_engine_factory
        self._engine = None
        self._engine_stale = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ocr-worker")
        self._lock = asyncio.Lock()
        self._pending: asyncio.Future | None = None
        self._closed = False
        self._stats = {"ok": 0, "error": 0, "busy": 0, "timeout": 0, "engine_reload": 0}

    @property
    def stats(self) -> dict[str, int]:
        return dict(self._stats)

    def _run_sync(self, image_bytes: bytes, candidate_labels: list[str]):
        # 超时过一次视为引擎可能卡死，下次调用前重建（onnx session 无法外部中断）
        if self._engine is None or self._engine_stale:
            self._engine = self._engine_factory()
            self._engine_stale = False
            self._stats["engine_reload"] += 1
        try:
            result = recognize_duplicate_char_sync(image_bytes, candidate_labels, self._engine)
        except OCRError as exc:
            self._stats["error"] += 1
            _debug_dump(image_bytes, candidate_labels, exc.code)
            raise
        self._stats["ok"] += 1
        return result

    def _release_pending(self, fut: asyncio.Future) -> None:
        if self._pending is fut:
            self._pending = None
        if not fut.cancelled():
            fut.exception()  # 吞掉未取回的异常，避免 "exception was never retrieved"

    async def recognize_captcha(
        self, image_bytes: bytes, candidate_labels: list[str]
    ) -> tuple[int, str, float]:
        if self._closed:
            raise OCRError("OCRBusyOrClosed")
        # 忙时排队等待（旧实现直接 OCRBusyOrClosed，多账号并发预验会静默失败）
        try:
            await asyncio.wait_for(self._lock.acquire(), self.queue_timeout)
        except TimeoutError:
            self._stats["busy"] += 1
            raise OCRError("OCRBusyOrClosed") from None
        try:
            if self._closed:
                raise OCRError("OCRBusyOrClosed")
            loop = asyncio.get_running_loop()
            fut = loop.run_in_executor(self._executor, self._run_sync, image_bytes, candidate_labels)
            self._pending = fut
            fut.add_done_callback(self._release_pending)
            try:
                return await asyncio.wait_for(asyncio.shield(fut), self.timeout)
            except TimeoutError:
                self._stats["timeout"] += 1
                self._engine_stale = True
                log.warning("OCR 识别超时（%.1fs），标记引擎待重建", self.timeout)
                raise OCRError("TimeoutError") from None
        finally:
            self._lock.release()

    async def close(self) -> None:
        self._closed = True
        if self._pending and not self._pending.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._pending), self.timeout)
            except Exception:
                pass
        self._executor.shutdown(wait=False, cancel_futures=True)
