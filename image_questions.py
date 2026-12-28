"""OCS 图片题：只接受内嵌图片，不从题干、选项或图片字段下载外链。"""
import base64
import hashlib
from io import BytesIO
import json
import re

from PIL import Image, ImageOps

from utils import parse_question_and_options


MAX_IMAGES = 16
MAX_BYTES = 12 * 1024 * 1024
MAX_PIXELS = 12_000_000
MAX_OUTPUT_CHARS = 32 * 1024 * 1024
IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP")
# 图像预处理、提示词或选项映射发生变化时同步更新版本。
IMAGE_CACHE_VERSION = "ocs-image-v1"


def images_from_request(data):
    """按优先级选择一个非空字段。不同位置可以使用相同图片，不按内容去重。"""
    for field in ("images", "image", "img", "image_url", "image_base64"):
        value = data.get(field)
        if value not in (None, "", []):
            images = parse_images(value, allow_bare=field == "image_base64")
            if images:
                return images
    return []


def parse_images(value, *, allow_bare=False):
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return []
        if value.startswith("["):
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                raise ValueError("图片数组格式无效") from None
        else:
            # OCS 的模板插值将数组拼为逗号串，不能拆开 data URL 内部的逗号。
            value = re.split(r"[,#\n]\s*(?=data:image/)", value, maxsplit=MAX_IMAGES)
    if not isinstance(value, list) or len(value) > MAX_IMAGES:
        raise ValueError(f"images 必须是最多 {MAX_IMAGES} 张图片的数组")

    images = []
    total = 0
    for item in value:
        if not isinstance(item, str):
            raise ValueError("图片必须是内嵌图片字符串")
        item = item.strip()
        header, separator, payload = item.partition(",")
        if not separator and allow_bare:
            payload = item
        elif not re.fullmatch(r"data:image/(png|jpeg|gif|webp);base64", header):
            raise ValueError("仅支持 PNG、JPEG、GIF、WebP 的 base64 data URL")
        if len(payload) > 4 * ((MAX_BYTES - total + 2) // 3):
            raise ValueError("图片总大小不能超过 12 MiB")
        try:
            raw = base64.b64decode(payload, validate=True)
        except ValueError:
            raise ValueError("图片 base64 编码无效") from None
        total += len(raw)
        if total > MAX_BYTES:
            raise ValueError("图片总大小不能超过 12 MiB")
        try:
            with Image.open(BytesIO(raw), formats=IMAGE_FORMATS) as source:
                if source.width * source.height > MAX_PIXELS or max(source.size) > 12000:
                    raise ValueError("图片像素超出限制")
                prefix = f"data:image/{source.format.lower()};base64"
                if separator and prefix != header:
                    raise ValueError("图片类型与数据不符")
        except (Image.DecompressionBombError, OSError, SyntaxError) as exc:
            raise ValueError("图片无法安全解码") from exc
        images.append(prefix + "," + payload)
    return images


def image_cache_key(title, options, question_type, images, original_options, model):
    """返回供 SimpleCache 使用的键，不保存图片或链接原文。"""
    fingerprints = [
        hashlib.sha256(base64.b64decode(url.partition(",")[2], validate=True)).hexdigest()
        for url in images
    ]
    fields = [IMAGE_CACHE_VERSION, model, question_type, title, options,
              original_options, fingerprints]
    return "image:" + hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def option_text(value):
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return "\n".join(value)
    if not isinstance(value, str):
        raise ValueError("选项格式无效")
    return value


def grouped_options(text):
    """OCS may put the option letter alone above several lines of content."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if re.fullmatch("[A-Z]", line.strip())]
    if len(starts) < 2 or starts[0] != 0:
        return []
    if any(lines[pos].strip() != chr(65 + i) for i, pos in enumerate(starts)):
        return []
    return ["\n".join(lines[a:b]).strip() for a, b in zip(starts, starts[1:] + [len(lines)])]


def prepare_image(url):
    """Flatten transparency before resizing so black math glyphs stay visible."""
    raw = base64.b64decode(url.partition(",")[2], validate=True)
    try:
        with Image.open(BytesIO(raw), formats=IMAGE_FORMATS) as source:
            if source.width * source.height > MAX_PIXELS or max(source.size) > 12000:
                raise ValueError("图片像素超出限制")
            rgba = ImageOps.exif_transpose(source).convert("RGBA")
            canvas = Image.new("RGB", rgba.size, "white")
            canvas.paste(rgba, mask=rgba.getchannel("A"))
    except (Image.DecompressionBombError, OSError, SyntaxError) as exc:
        raise ValueError("图片无法安全解码") from exc
    scale = min(6, 1536 / max(canvas.size), max(1, 160 / min(canvas.size)))
    if scale != 1:
        canvas = canvas.resize(tuple(max(1, round(n * scale)) for n in canvas.size),
                               Image.Resampling.LANCZOS)
    output = BytesIO()
    ImageOps.expand(canvas, border=24, fill="white").save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def image_prompt(title, options, question_type, images, original_options):
    groups = grouped_options(options)
    choices = groups or options.splitlines()
    originals = [chr(65 + i) for i in range(len(groups))] if groups else original_options.splitlines()
    mapping = []
    if question_type in ("single", "multiple") and 0 < len(choices) <= 26 and len(choices) == len(originals):
        mapping = list(zip(choices, originals))
        bodies = [choice.partition("\n")[2] or choice for choice in choices] if groups else choices
        options = "\n".join(f"选项 {chr(65 + i)}：{body}" for i, body in enumerate(bodies))
    text = parse_question_and_options(title, options, question_type)
    if mapping:
        text += "\n只返回正确选项的字母，多选用#分隔。"
    content = []
    used = set()
    total = 0

    def attach(index):
        nonlocal total
        prepared = prepare_image(images[index - 1])
        total += len(prepared)
        if total > MAX_OUTPUT_CHARS:
            raise ValueError("处理后图片总大小超出限制")
        content.append({"type": "image_url", "image_url": {"url": prepared, "detail": "high"}})
        used.add(index)

    cursor = 0
    for match in re.finditer(r"\[图片([0-9]+)\]", text):
        index = int(match[1])
        if not 1 <= index <= len(images):
            raise ValueError("图片标记超出图片数量")
        content.append({"type": "text", "text": text[cursor:match.end()]})
        if index not in used:
            attach(index)
        cursor = match.end()
    if cursor < len(text):
        content.append({"type": "text", "text": text[cursor:]})
    for index in range(1, len(images) + 1):
        if index not in used:
            content.append({"type": "text", "text": f"附图 [图片{index}]"})
            attach(index)
    return content, mapping


def map_choices(answer, mapping, question_type=None):
    """字母或旧版数字序号映射回 OCS 选项。任何一项无效则拒绝整份答案。"""
    parts = answer.split("#")
    if question_type == "single" and len(parts) != 1:
        raise ValueError("单选题需要一个答案")
    results = []
    for part in parts:
        part = part.strip()
        if re.fullmatch(r"[1-9][0-9]?", part):
            index = int(part) - 1
        elif re.fullmatch(r"[A-Za-z]", part):
            index = ord(part.upper()) - ord("A")
        else:
            matches = [i for i, (label, _) in enumerate(mapping) if label.strip() == part]
            if not part or len(matches) != 1:
                raise ValueError("未能匹配有效选项")
            index = matches[0]
        if index >= len(mapping):
            raise ValueError("选项序号超出范围")
        raw = mapping[index][1].strip()
        if not raw or raw in results:
            raise ValueError("选项为空或重复")
        results.append(raw)
    return "#".join(results)
