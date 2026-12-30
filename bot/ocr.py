"""单线程隔离的离线 OCR 服务（形态学去线 + 旋转不变视觉自相似 + 5xK 联合解码 + 按钮精确匹配）。

针对巨人「点出现了两次的那个字」验证码的专项优化（对外接口与错误码 100% 保持兼容）：
  1) 形态学去线去噪：二值化后 3x3 暗部开运算（MaxFilter(3) -> MinFilter(3)），
     彻底抹除 1~2px 细干扰线与散点噪点，同时完整保留粗体汉字笔画。
  2) 旋转不变视觉自相似：对去线后的单字做 40x40 居中归一化，在 [-22°, +22°] 范围内
     计算两两 Dice 相似度，不依赖 OCR 即可先锁定哪两格是同一个字。
  3) 视觉对 + 5xK 概率矩阵联合解码（含排除法）：把视觉相似度、双格 OCR 概率与其余格子的
     最优一一指派融合；哪怕重复字本身被遮挡或难认，认出其余字也能靠排除法唯一确定答案。
  4) 兜底链修复：修正低置信度提前中断导致跳过微旋/整行/概率求和层的问题，以及快速路径过早校验。
"""
from __future__ import annotations

import asyncio
import hashlib
import itertools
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

# 兼容旧常量名；作为 Otsu 自适应阈值的兜底备选
SEGMENT_THRESHOLDS = (115, 140, 90)

MIN_SEG_INK_COLS = 4       # 单列墨点数的判定门槛
MIN_SEG_WIDTH = 12         # 有效切块最小宽度
SEG_MERGE_GAP = 15         # 相邻切片合并间隔
SPLIT_WIDTH_RATIO = 1.7    # 超过中位宽度 1.7 倍视为粘连，二次切分
FAST_PATH_CONFIDENCE = 0.92
MODEL_INPUT_MIN_HEIGHT = 48
DEBUG_DIR_ENV = "OCR_DEBUG_DIR"

VISUAL_GLYPH_SIZE = 40
VISUAL_ANGLES = tuple(range(-22, 23, 2))
VISUAL_PAIR_MIN_SIM = 0.78
VISUAL_PAIR_STRONG_SIM = 0.82
VISUAL_PAIR_MIN_MARGIN = 0.06
VISUAL_PAIR_STRONG_MARGIN = 0.08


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

    only_callback=True 时只保留 KeyboardButtonCallback（不含需要密码的按钮），
    避免把 URL / 广告 / 切页按钮算进索引，导致 OCR 选中的下标点不到东西或空等超时。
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


# ---------------------------------------------------------------- 图像预处理与形态学去线

def _ink_bbox(img: Image.Image, threshold: int):
    """返回墨迹包围盒（C 级实现），threshold 以下的像素视为墨迹。"""
    mask = img.point(lambda v: 255 if v <= threshold else 0)
    return mask.getbbox()


def _col_ink_counts(binary: Image.Image) -> list[int]:
    """按列统计墨点数量。binary 为 mode=L 的二值图（墨=0，底=255）。"""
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


def _morph_clean_binary(gray_band: Image.Image, threshold: int) -> Image.Image:
    """对暗墨迹做 3x3 形态学开运算（MaxFilter -> MinFilter），擦除 1~2px 细干扰线与噪点。

    若开运算后残余墨量过低（极细笔画字体），自动退回原始二值图避免笔画丢失。
    """
    bw = gray_band.point(lambda v: 0 if v <= threshold else 255)
    raw_ink = bw.tobytes().count(0)
    if raw_ink == 0:
        return bw
    cleaned = bw.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.MinFilter(3))
    clean_ink = cleaned.tobytes().count(0)
    if clean_ink < max(30, int(raw_ink * 0.40)):
        return bw
    return cleaned


def _segment_binary(bw: Image.Image) -> list[list[int]]:
    bw_w, _bw_h = bw.size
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


def _segment_band(denoised: Image.Image, threshold: int) -> list[list[int]]:
    bw = denoised.point(lambda v: 0 if v <= threshold else 255)
    return _segment_binary(bw)


def _segment_with_fallback(band: Image.Image, denoised: Image.Image) -> tuple[list[list[int]], int, Image.Image]:
    """优先使用形态学去线后的二值图切分，失败时回退到中值滤波切分。"""
    candidates = _threshold_candidates(band)
    best_merged: list[list[int]] = []
    best_threshold = candidates[0] if candidates else SEGMENT_THRESHOLDS[0]
    best_clean = _morph_clean_binary(band, best_threshold)

    for threshold in candidates:
        clean_bw = _morph_clean_binary(band, threshold)
        merged = _segment_binary(clean_bw)
        if len(merged) >= 2:
            return merged, threshold, clean_bw
        if len(merged) > len(best_merged):
            best_merged, best_threshold, best_clean = merged, threshold, clean_bw

    for threshold in _threshold_candidates(denoised):
        merged = _segment_band(denoised, threshold)
        if len(merged) >= 2:
            return merged, threshold, _morph_clean_binary(band, threshold)
    return best_merged, best_threshold, best_clean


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


# ---------------------------------------------------------------- 旋转不变视觉自相似

def _normalize_glyph_bitmap(clean_bw: Image.Image, left: int, right: int) -> Image.Image | None:
    """从去线二值图提取紧致居中的 40x40 单字位图，用于旋转不变相似度比对。"""
    sub = clean_bw.crop((left, 0, right, clean_bw.size[1]))
    bbox = _ink_bbox(sub, 127)
    if not bbox:
        return None
    glyph = sub.crop(bbox)
    gw, gh = glyph.size
    if gw < 4 or gh < 4:
        return None
    side = max(gw, gh)
    sq = Image.new("L", (side, side), 255)
    sq.paste(glyph, ((side - gw) // 2, (side - gh) // 2))
    return sq.resize((VISUAL_GLYPH_SIZE, VISUAL_GLYPH_SIZE), Image.Resampling.BILINEAR)


def _best_rotated_dice(img_a: Image.Image, img_b: Image.Image) -> float:
    """计算两张 40x40 二值单字在 [-22°, +22°] 内的最大 Dice 相似度。"""
    ba = img_a.tobytes()
    mask_a = [v < 128 for v in ba]
    sum_a = sum(mask_a)
    if sum_a == 0:
        return 0.0
    best = 0.0
    for angle in VISUAL_ANGLES:
        rb = (
            img_b.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=255)
            if angle
            else img_b
        )
        bb = rb.tobytes()
        inter = 0
        sum_b = 0
        for ia, vb in zip(mask_a, bb):
            if vb < 128:
                sum_b += 1
                if ia:
                    inter += 1
        denom = sum_a + sum_b
        if denom:
            score = (2.0 * inter) / denom
            if score > best:
                best = score
    return best


def _visual_pair_scores(clean_bw: Image.Image, segments: list[list[int]]) -> list[tuple[float, int, int]]:
    """计算所有切片两两之间的视觉相似度，按降序返回 [(sim, i, j), ...]。"""
    if len(segments) < 2 or len(segments) > 8:
        return []
    glyphs = [_normalize_glyph_bitmap(clean_bw, left, right) for left, right in segments]
    if any(g is None for g in glyphs):
        return []
    scores: list[tuple[float, int, int]] = []
    for i in range(len(glyphs)):
        for j in range(i + 1, len(glyphs)):
            sim = _best_rotated_dice(glyphs[i], glyphs[j])
            scores.append((sim, i, j))
    scores.sort(key=lambda item: item[0], reverse=True)
    return scores


# ---------------------------------------------------------------- 引擎交互

def _decode_charsets(result) -> tuple[str, float | None] | None:
    """把 ddddocr probability 输出解码成文本。"""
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


def _posterior_scores(result, allowed: set[str]) -> dict[str, float] | None:
    """把整段字符概率按时步 top-k 求和并归一化到 [0, 1]，保留每个候选字的得分。"""
    charsets = result.get("charsets") or []
    probs = result.get("probability") or []
    if not charsets or not probs:
        return None
    agg: dict[str, float] = {}
    steps = 0
    for row in probs:
        if not row:
            continue
        ranked = sorted(range(len(row)), key=row.__getitem__, reverse=True)[:4]
        step_hit = False
        for idx in ranked:
            value = row[idx]
            if not math.isfinite(value) or value <= 0:
                continue
            ch = charsets[idx] if idx < len(charsets) else ""
            if ch and ch in allowed:
                agg[ch] = agg.get(ch, 0.0) + float(value)
                step_hit = True
        if step_hit:
            steps += 1
    if not agg:
        return None
    if steps > 1:
        # 归一化为单格尺度（避免多时间步重复累加把得分放大超过 1.0）
        return {ch: min(1.0, val / steps) for ch, val in agg.items()}
    return {ch: min(1.0, val) for ch, val in agg.items()}


def _classify_with_details(
    image_bytes: bytes, engine, allowed: set[str]
) -> tuple[str, float | None, dict[str, float]]:
    """单次引擎推理同时返回 (text, confidence, candidate_posterior)，避免重复推理。"""
    result = engine.classification(image_bytes, probability=True, png_fix=True)
    if isinstance(result, str):
        norm = normalize_text(result)
        post = {norm[0]: 0.5} if norm and norm[0] in allowed else {}
        return result, None, post
    if result.get("text") is not None:
        raw_text = str(result.get("text") or "")
        conf = result.get("confidence")
        conf_val = float(conf) if conf is not None else None
        norm = normalize_text(raw_text)
        post: dict[str, float] = {}
        if norm and norm[0] in allowed and _valid(conf_val):
            post[norm[0]] = float(conf_val)
        return raw_text, conf_val, post
    decoded = _decode_charsets(result)
    post = _posterior_scores(result, allowed) or {}
    if decoded is None:
        return "", None, post
    return decoded[0], decoded[1], post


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


def _safe_classify_details(
    image_bytes: bytes, engine, allowed: set[str]
) -> tuple[str, float | None, dict[str, float]] | None:
    try:
        return _classify_with_details(image_bytes, engine, allowed)
    except (StopIteration, RuntimeError):
        return None


def _safe_classify(image_bytes: bytes, engine) -> tuple[str, float | None] | None:
    try:
        return _classify_with_confidence(image_bytes, engine)
    except (StopIteration, RuntimeError):
        return None


def _tight_crop_with_padding(
    band: Image.Image, left: int, right: int, *, threshold: int = 160, border: int = 12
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


def _merge_posterior(dst: dict[str, float], src: dict[str, float]) -> None:
    for ch, val in src.items():
        if val > dst.get(ch, 0.0):
            dst[ch] = val


def _match_unique_candidate(target_char: str, candidate_labels: list[str], conf: float) -> tuple[int, str, float]:
    matched_indices = [i for i, label in enumerate(candidate_labels) if label == target_char]
    if len(matched_indices) != 1:
        raise OCRError("NonUniqueCandidateMatch")
    return matched_indices[0], target_char, conf


def _valid(score: float | None) -> bool:
    return score is not None and math.isfinite(score) and 0 <= score <= 1


def _best_other_assignment(
    other_slots: list[int],
    other_labels: list[str],
    slot_probs: list[dict[str, float]],
) -> float:
    """把其余 N-2 格一一映射到其余 K-1 个候选字，返回最大总概率（排除法核心）。"""
    m = len(other_slots)
    if m == 0 or len(other_labels) < m or m > 5 or len(other_labels) > 8:
        return 0.0
    best = 0.0
    for perm in itertools.permutations(other_labels, m):
        total = 0.0
        for slot_idx, lbl in zip(other_slots, perm):
            total += slot_probs[slot_idx].get(lbl, 0.0)
        if total > best:
            best = total
    return best


def _solve_visual_joint(
    pair_scores: list[tuple[float, int, int]],
    slot_probs: list[dict[str, float]],
    candidate_labels: list[str],
    num_slots: int,
) -> tuple[int, str, float] | None:
    """结合「视觉自相似对 + 双格 OCR 概率 + 其余格排除法指派」做联合判决。"""
    if not pair_scores or num_slots < 4:
        return None
    top_sim, top_i, top_j = pair_scores[0]
    second_sim = pair_scores[1][0] if len(pair_scores) > 1 else 0.0
    sim_margin = top_sim - second_sim

    # 若视觉上没有任何显著重复对（例如合成测试里的相同黑块），跳过联合求解
    if top_sim < VISUAL_PAIR_MIN_SIM or sim_margin < VISUAL_PAIR_MIN_MARGIN:
        return None

    # 仅保留唯一单字按钮标签参与排除法指派
    label_counts: dict[str, int] = {}
    for lbl in candidate_labels:
        label_counts[lbl] = label_counts.get(lbl, 0) + 1
    unique_single_labels = [lbl for lbl, cnt in label_counts.items() if cnt == 1 and len(lbl) == 1]
    if len(unique_single_labels) < 2:
        return None

    # 取所有接近最高相似度的候选对（强锁定时只看第一对）
    strong_visual = top_sim >= VISUAL_PAIR_STRONG_SIM and sim_margin >= VISUAL_PAIR_STRONG_MARGIN
    candidate_pairs = (
        [(top_sim, top_i, top_j)]
        if strong_visual
        else [p for p in pair_scores[:3] if p[0] >= max(VISUAL_PAIR_MIN_SIM, top_sim - 0.08)]
    )

    best_by_char: dict[str, tuple[float, float, float, float]] = {}
    # value: (total_score, pair_sim, pair_ocr, elim_avg)
    for sim, i, j in candidate_pairs:
        other_slots = [k for k in range(num_slots) if k != i and k != j]
        for ch in unique_single_labels:
            pair_ocr = slot_probs[i].get(ch, 0.0) + slot_probs[j].get(ch, 0.0)
            other_labels = [lbl for lbl in unique_single_labels if lbl != ch]
            elim_sum = _best_other_assignment(other_slots, other_labels, slot_probs)
            elim_avg = elim_sum / max(1, len(other_slots))
            total = (2.0 * sim) + pair_ocr + (0.75 * elim_sum)
            prev = best_by_char.get(ch)
            if prev is None or total > prev[0]:
                best_by_char[ch] = (total, sim, pair_ocr, elim_avg)

    ranked = sorted(best_by_char.items(), key=lambda kv: kv[1][0], reverse=True)
    if not ranked:
        return None

    best_ch, (best_total, best_sim, best_pair_ocr, best_elim_avg) = ranked[0]
    runner_total = ranked[1][1][0] if len(ranked) > 1 else 0.0
    score_gap = best_total - runner_total

    # 两种可信放行条件：
    # 1) 重复对本身有清晰 OCR 支撑（双格之和 >= 0.30），且显著领先第二名候选字
    # 2) 强视觉锁定 + 其余格排除法高置信（平均 >= 0.55），即使重复字本身难认也能唯一推出
    direct_ok = best_pair_ocr >= 0.30 and score_gap >= 0.12
    elim_ok = strong_visual and best_elim_avg >= 0.55 and score_gap >= 0.15
    if not (direct_ok or elim_ok):
        return None

    conf = min(0.99, max(OCR_MIN_CONFIDENCE, 0.5 * best_sim + 0.25 * min(2.0, best_pair_ocr)))
    return _match_unique_candidate(best_ch, candidate_labels, conf)


# ---------------------------------------------------------------- 主流程

def recognize_duplicate_char_sync(
    image_bytes: bytes,
    candidate_labels: list[str],
    engine,
) -> tuple[int, str, float]:
    """识别「点击图中出现两次的字」验证码（形态学去线 + 视觉自相似 + 联合解码 + 多级兜底）。"""
    if not candidate_labels:
        raise OCRError("InvalidCandidates")

    with Image.open(BytesIO(image_bytes)) as src:
        image = src.convert("RGB")

    width, height = image.size
    if width < 100 or height < 80:
        raise OCRError("InvalidImageSize")

    gray = _prepare_gray(image)
    band = gray.crop((0, int(height * 0.35), width, int(height * 0.92)))
    denoised = band.filter(ImageFilter.MedianFilter(size=3))
    merged, used_threshold, clean_bw = _segment_with_fallback(band, denoised)

    # 固定比例带切不出东西时，改用整图墨迹包围盒重试
    if len(merged) < 2:
        alt = _ink_band(gray, width, height)
        if alt is not None and alt.size != band.size:
            alt_denoised = alt.filter(ImageFilter.MedianFilter(size=3))
            alt_merged, alt_threshold, alt_clean = _segment_with_fallback(alt, alt_denoised)
            if len(alt_merged) > len(merged):
                band, denoised = alt, alt_denoised
                merged, used_threshold, clean_bw = alt_merged, alt_threshold, alt_clean

    merged = _split_wide_segments(merged)

    charset = "".join(dict.fromkeys(ch for label in candidate_labels for ch in label))
    candidate_set = set(candidate_labels)
    engine.set_ranges(charset)

    # 预先计算视觉自相似矩阵（仅 ~12ms，纯 Pillow，零额外推理）
    pair_scores = _visual_pair_scores(clean_bw, merged)
    strong_visual_pair: tuple[int, int] | None = None
    if (
        len(pair_scores) >= 2
        and pair_scores[0][0] >= VISUAL_PAIR_STRONG_SIM
        and (pair_scores[0][0] - pair_scores[1][0]) >= VISUAL_PAIR_STRONG_MARGIN
    ):
        strong_visual_pair = (pair_scores[0][1], pair_scores[0][2])

    counts: dict[str, int] = {}
    confs: dict[str, float] = {}
    char_slots: dict[str, list[int]] = {}
    saw_invalid_conf = False
    saw_low_conf = False
    segment_crops: list[Image.Image] = []
    segment_bytes: list[list[bytes]] = []
    segment_best: list[tuple[str, float] | None] = []
    slot_probs: list[dict[str, float]] = []

    # 1. 第一级：去线单字 + 双视图一致校验（同步采集每格概率分布，零额外调用）
    if len(merged) >= 2:
        for slot_idx, (left, right) in enumerate(merged):
            clean_crop = _tight_crop_with_padding(clean_bw, left, right, threshold=127)
            gray_crop = _tight_crop_with_padding(
                denoised, left, right, threshold=max(150, used_threshold + 20)
            )
            segment_crops.append(clean_crop)
            slot_post: dict[str, float] = {}

            view0_bytes = _to_png_bytes(clean_crop)
            view_bytes = [view0_bytes]
            t0, s0, p0 = _classify_with_details(view0_bytes, engine, candidate_set)
            _merge_posterior(slot_post, p0)

            first_text = normalize_text(t0)
            first_conf = s0
            if (
                first_text
                and first_text[0] in candidate_set
                and _valid(first_conf)
                and first_conf >= FAST_PATH_CONFIDENCE
            ):
                ch = first_text[0]
                counts[ch] = counts.get(ch, 0) + 1
                confs[ch] = min(confs.get(ch, float(first_conf)), float(first_conf))
                char_slots.setdefault(ch, []).append(slot_idx)
                segment_best.append((ch, float(first_conf)))
                segment_bytes.append(view_bytes)
                slot_probs.append(slot_post)
                if (
                    len(counts) == 1
                    and counts[ch] >= 2
                    and (
                        strong_visual_pair is None
                        or tuple(sorted(char_slots[ch][:2])) == strong_visual_pair
                    )
                ):
                    return _match_unique_candidate(ch, candidate_labels, confs[ch])
                continue

            view1 = ImageOps.autocontrast(ImageOps.grayscale(gray_crop)).convert("RGB")
            view1_bytes = _to_png_bytes(view1)
            view_bytes.append(view1_bytes)
            t1, s1, p1 = _classify_with_details(view1_bytes, engine, candidate_set)
            _merge_posterior(slot_post, p1)
            segment_bytes.append(view_bytes)
            slot_probs.append(slot_post)

            texts = [first_text, normalize_text(t1)]
            scores = [s0, s1]

            # 双视图文字一致但置信度异常/过低时，不写入单视图兜底（保持原错误语义）
            agreed_bad_conf = bool(
                texts[0]
                and texts[0] == texts[1]
                and (
                    any(not _valid(s) for s in scores)
                    or min(scores) < OCR_MIN_CONFIDENCE
                )
            )
            best_single: tuple[str, float] | None = None
            if not agreed_bad_conf:
                for t, s in zip(texts, scores):
                    if t and t[0] in candidate_set and _valid(s) and s >= OCR_MIN_CONFIDENCE:
                        if best_single is None or s > best_single[1]:
                            best_single = (t[0], float(s))
            segment_best.append(best_single)

            if not texts[0] or texts[0] != texts[1]:
                continue
            if any(not _valid(s) for s in scores):
                saw_invalid_conf = True
                continue
            sc = float(min(scores))
            if sc < OCR_MIN_CONFIDENCE:
                saw_low_conf = True
                continue
            ch = texts[0][0]
            counts[ch] = counts.get(ch, 0) + 1
            confs[ch] = min(confs.get(ch, sc), sc)
            char_slots.setdefault(ch, []).append(slot_idx)

        duplicates = [ch for ch, n in counts.items() if n >= 2]
        if len(duplicates) == 1:
            dup_ch = duplicates[0]
            # 若视觉强锁定了另一对，则交由联合解码二次裁决，防止 OCR 误报
            if (
                strong_visual_pair is None
                or tuple(sorted(char_slots.get(dup_ch, [])[:2])) == strong_visual_pair
            ):
                return _match_unique_candidate(dup_ch, candidate_labels, confs[dup_ch])

    # 1.5 视觉自相似 + 5xK 联合指派（含微旋补强与排除法）
    if (
        len(segment_crops) >= 4
        and len(pair_scores) >= 2
        and pair_scores[0][0] >= VISUAL_PAIR_MIN_SIM
        and (pair_scores[0][0] - pair_scores[1][0]) >= VISUAL_PAIR_MIN_MARGIN
    ):
        # 对视觉锁定对及低置信格补测 ±10° 去线微旋，显著提升歪字概率
        focus_slots = {pair_scores[0][1], pair_scores[0][2]}
        for idx, crop in enumerate(segment_crops):
            max_p = max(slot_probs[idx].values(), default=0.0)
            if max_p < 0.65 or (idx in focus_slots and max_p < 0.80):
                for angle in (-10, 10):
                    rot = crop.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=(255, 255, 255))
                    detail = _safe_classify_details(_to_png_bytes(rot), engine, candidate_set)
                    if detail is None:
                        continue
                    _rt, _rs, rpost = detail
                    _merge_posterior(slot_probs[idx], rpost)
                    if max(slot_probs[idx].values(), default=0.0) >= 0.85:
                        break
        joint_hit = _solve_visual_joint(pair_scores, slot_probs, candidate_labels, len(segment_crops))
        if joint_hit is not None:
            return joint_hit

    # 2. 第二级：对倾斜/被遮挡的切分块试去细线切片与 ±10° 微旋单视图投票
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
                    detail = _safe_classify_details(_to_png_bytes(fv), engine, candidate_set)
                    if detail is None:
                        continue
                    raw_t, s, fpost = detail
                    _merge_posterior(slot_probs[idx], fpost)
                    t = normalize_text(raw_t)
                    if t and t[0] in candidate_set and _valid(s) and s >= OCR_MIN_CONFIDENCE:
                        if best is None or s > best[1]:
                            best = (t[0], float(s))
                        if s >= 0.75:
                            break
            if best is not None:
                ch, sc = best
                vote_counts[ch] = vote_counts.get(ch, 0) + 1
                vote_confs[ch] = min(vote_confs.get(ch, sc), sc)
        vote_dups = [ch for ch, n in vote_counts.items() if n >= 2]
        if len(vote_dups) == 1:
            return _match_unique_candidate(vote_dups[0], candidate_labels, vote_confs[vote_dups[0]])

    # 3. 第三级：整行直接识别兜底（优先使用形态学去线后的整行，并复用自适应阈值）
    clean_band_rgb = clean_bw.convert("RGB")
    thresh_band_rgb = denoised.point(lambda v: 0 if v <= used_threshold else 255).convert("RGB")
    line_views = (
        ImageOps.expand(clean_band_rgb, border=10, fill=(255, 255, 255)),
        ImageOps.expand(thresh_band_rgb, border=10, fill=(255, 255, 255)),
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
            return _match_unique_candidate(line_dups[0], candidate_labels, float(sc))

    # 4. 第四级：利用已采集的概率分布按格投票（无冗余推理，且仅在未触发显式无效/低置信错时放行）
    if len(segment_crops) >= 2 and not (not counts and (saw_invalid_conf or saw_low_conf)):
        agg_counts: dict[str, int] = {}
        agg_scores: dict[str, float] = {}
        for post in slot_probs:
            if not post:
                continue
            ch, score = max(post.items(), key=lambda kv: kv[1])
            if score < 0.15:
                continue
            agg_counts[ch] = agg_counts.get(ch, 0) + 1
            agg_scores[ch] = agg_scores.get(ch, 0.0) + score
        top = sorted(agg_counts.items(), key=lambda kv: kv[1], reverse=True)
        if top and top[0][1] >= 2:
            runner = top[1][1] if len(top) > 1 else 0
            if top[0][1] > runner:
                ch = top[0][0]
                conf = min(0.99, agg_scores[ch] / max(1, agg_counts[ch]))
                return _match_unique_candidate(ch, candidate_labels, conf)

    if len(merged) >= 2 and not counts and (saw_invalid_conf or saw_low_conf):
        if saw_invalid_conf:
            raise OCRError("InvalidConfidence")
        raise OCRError("LowConfidence")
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
