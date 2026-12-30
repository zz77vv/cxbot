from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from bot.ocr import OCRError, OCRService, extract_captcha_candidates, recognize_duplicate_char_sync


def make_captcha_image(num_glyphs: int = 4) -> bytes:
    """生成带 4 个清晰黑色竖块的合成测试图，确保垂直投影能切出 4 段。"""
    img = Image.new("RGB", (320, 120), "white")
    draw = ImageDraw.Draw(img)
    for i in range(num_glyphs):
        x0 = 20 + i * 70
        draw.rectangle((x0, 55, x0 + 30, 100), fill="black")
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class FakeEngine:
    def __init__(self, readings):
        self._readings = iter(readings)
        self.ranges = None

    def set_ranges(self, charset):
        self.ranges = charset

    def classification(self, image_bytes, probability=True, png_fix=True):
        text, conf = next(self._readings)
        return {"text": text, "confidence": conf}


def test_ocr_duplicate_char_matches_exact_button_index_even_with_multichar_labels():
    # 4 glyphs, 2 views each = 8 calls. '字' appears twice (glyph 0 and glyph 2).
    readings = [
        ("字", 0.8), ("字", 0.85),
        ("文", 0.9), ("文", 0.9),
        ("字", 0.75), ("字", 0.8),
        ("天", 0.9), ("天", 0.9),
    ]
    engine = FakeEngine(readings)
    # 第一个按钮是双字符 "甲乙"，验证不会因为字符集偏移导致索引错位
    idx, ch, conf = recognize_duplicate_char_sync(
        make_captcha_image(4), ["甲乙", "文", "字", "天"], engine
    )
    assert idx == 2
    assert ch == "字"
    assert conf == pytest.approx(0.75)


def test_ocr_reports_invalid_confidence_and_low_confidence():
    bad_conf = FakeEngine([("字", 0.9), ("字", float("nan"))] * 4)
    with pytest.raises(OCRError) as exc1:
        recognize_duplicate_char_sync(make_captcha_image(4), ["字", "文", "天", "地"], bad_conf)
    assert exc1.value.code == "InvalidConfidence"

    low_conf = FakeEngine([("字", 0.9), ("字", 0.1)] * 4)
    with pytest.raises(OCRError) as exc2:
        recognize_duplicate_char_sync(make_captcha_image(4), ["字", "文", "天", "地"], low_conf)
    assert exc2.value.code == "LowConfidence"


async def test_ocr_service_async_wrapper():
    readings = [("字", 0.8), ("字", 0.8), ("文", 0.9), ("文", 0.9), ("字", 0.7), ("字", 0.7), ("天", 0.9), ("天", 0.9)]
    svc = OCRService(timeout=5, engine_factory=lambda: FakeEngine(readings))
    try:
        idx, ch, conf = await svc.recognize_captcha(make_captcha_image(4), ["文", "字", "天"])
        assert (idx, ch) == (1, "字")
        assert conf == pytest.approx(0.7)
    finally:
        await svc.close()


def test_extract_captcha_candidates_ignores_control_buttons():
    msg = SimpleNamespace(
        buttons=[
            [SimpleNamespace(text="字"), SimpleNamespace(text="刷新"), SimpleNamespace(text="下一页")],
            [SimpleNamespace(text="文"), SimpleNamespace(text="导出数据")],
        ]
    )
    cands = extract_captcha_candidates(msg)
    assert [c.label for c in cands] == ["字", "文"]


def test_ocr_rotated_fallback_recovers_when_single_view_fails():
    # 4 个切片：第 1 个双视图识别一致('字')；第 3 个双视图分歧('天'/'地')，但在微旋兜底时识别出 '字'
    readings = [
        ("字", 0.9), ("字", 0.9),  # slice 0: strict hit '字'
        ("文", 0.9), ("文", 0.9),  # slice 1: strict hit '文'
        ("天", 0.3), ("地", 0.3),  # slice 2: disagreement and below 0.35
        ("天", 0.9), ("天", 0.9),  # slice 3: strict hit '天'
        # 第二级兜底对 slice 2 尝试 -10° / +10° 微旋
        ("字", 0.75),
    ]
    idx, ch, conf = recognize_duplicate_char_sync(
        make_captcha_image(4), ["文", "字", "天", "地"], FakeEngine(readings)
    )
    assert (idx, ch) == (1, "字")
    assert conf == pytest.approx(0.75)


def test_ocr_whole_line_fallback_when_segmentation_fails():
    from io import BytesIO
    from PIL import Image

    # 纯白无明显竖条的图片，导致切分失败，触发第三级整行识别兜底
    img = Image.new("RGB", (320, 120), "white")
    buf = BytesIO()
    img.save(buf, format="PNG")

    idx, ch, conf = recognize_duplicate_char_sync(
        buf.getvalue(), ["飞", "月", "见", "牛"], FakeEngine([("月牛牛飞见", 0.88)])
    )
    assert (idx, ch) == (3, "牛")
    assert conf == pytest.approx(0.88)


def _make_distinct_5_glyph_captcha(dup_pair: tuple[int, int] = (1, 4)) -> bytes:
    """生成 5 个形状截然不同、但 dup_pair 两格图案相同且带 1px 干扰线的合成验证码。"""
    img = Image.new("RGB", (720, 230), (248, 248, 242))
    draw = ImageDraw.Draw(img)

    def _draw_shape(kind: int, cx: int, cy: int):
        if kind == 0:  # 空心方框（类似 口/日）
            draw.rectangle((cx - 26, cy - 28, cx + 26, cy + 28), fill=(15, 18, 15))
            draw.rectangle((cx - 14, cy - 16, cx + 14, cy + 16), fill=(248, 248, 242))
        elif kind == 1:  # 粗十字（类似 十/木）
            draw.rectangle((cx - 28, cy - 8, cx + 28, cy + 8), fill=(15, 18, 15))
            draw.rectangle((cx - 8, cy - 30, cx + 8, cy + 30), fill=(15, 18, 15))
        elif kind == 2:  # 三横一竖（类似 王）
            draw.rectangle((cx - 26, cy - 28, cx + 26, cy - 16), fill=(15, 18, 15))
            draw.rectangle((cx - 20, cy - 6, cx + 20, cy + 6), fill=(15, 18, 15))
            draw.rectangle((cx - 28, cy + 16, cx + 28, cy + 28), fill=(15, 18, 15))
            draw.rectangle((cx - 7, cy - 26, cx + 7, cy + 26), fill=(15, 18, 15))
        else:  # 倒 L / 刀形
            draw.rectangle((cx - 26, cy - 28, cx + 26, cy - 14), fill=(15, 18, 15))
            draw.rectangle((cx + 10, cy - 28, cx + 26, cy + 28), fill=(15, 18, 15))
            draw.rectangle((cx - 14, cy + 12, cx + 26, cy + 28), fill=(15, 18, 15))

    centers = [148, 250, 355, 461, 565]
    shapes = [None] * 5
    shapes[dup_pair[0]] = 2
    shapes[dup_pair[1]] = 2
    other_kinds = iter([0, 1, 3])
    for i in range(5):
        if shapes[i] is None:
            shapes[i] = next(other_kinds)
        _draw_shape(shapes[i], centers[i], 150)

    # 添加贯穿全图的 1px 细斜干扰线
    draw.line((40, 110, 680, 185), fill=(30, 30, 30), width=1)
    draw.line((60, 195, 670, 95), fill=(30, 30, 30), width=1)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_ocr_visual_joint_recovers_via_elimination_when_dup_pair_unrecognized():
    # dup_pair=(1, 4) 为同一个字（假设答案是按钮 "王"），
    # 即使 OCR 对第 1、4 格完全读不出任何概率，只要认出另外 3 格（口/木/刀），排除法仍应唯一命中 "王"。
    img_bytes = _make_distinct_5_glyph_captcha((1, 4))

    class _ElimEngine:
        def __init__(self):
            self.calls = 0

        def set_ranges(self, charset):
            pass

        def classification(self, image_bytes, probability=True, png_fix=True):
            self.calls += 1
            # 前 5 格（每格 1 或 2 视图）：
            # 0 -> 口 (fast path 0.95)
            # 1 -> 空 (2 视图均空)
            # 2 -> 木 (fast path 0.95)
            # 3 -> 刀 (fast path 0.95)
            # 4 -> 空 (2 视图均空)
            # 后续对 1、4 格补测 ±10° 依然为空
            seq = [
                ("口", 0.95),
                ("", 0.0), ("", 0.0),
                ("木", 0.95),
                ("刀", 0.95),
                ("", 0.0), ("", 0.0),
            ]
            if self.calls <= len(seq):
                t, c = seq[self.calls - 1]
                return {"text": t, "confidence": c}
            return {"text": "", "confidence": 0.0}

    idx, ch, conf = recognize_duplicate_char_sync(
        img_bytes, ["口", "木", "王", "刀"], _ElimEngine()
    )
    assert (idx, ch) == (2, "王")
    assert conf >= 0.35


def test_extract_captcha_candidates_only_callback_filters_url_buttons():
    from telethon.tl.types import KeyboardButtonCallback, KeyboardButtonUrl

    msg = SimpleNamespace(
        buttons=[[
            SimpleNamespace(text="王", button=KeyboardButtonCallback(text="王", data=b"1")),
            SimpleNamespace(text="广", button=KeyboardButtonUrl(text="广", url="https://example.com")),
            SimpleNamespace(text="石", button=KeyboardButtonCallback(text="石", data=b"2")),
        ]]
    )
    cands = extract_captcha_candidates(msg, only_callback=True)
    assert [c.label for c in cands] == ["王", "石"]

