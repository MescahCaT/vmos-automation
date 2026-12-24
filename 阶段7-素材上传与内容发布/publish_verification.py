"""TikTok 发布状态、本人主页和图片核验。"""
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import Element, SubElement

from auto_login import profile_evidence


POST_CONFIRMATIONS = {"your post has been published", "your post has been posted", "posted successfully",
                      "post published", "your photo has been posted", "publicado correctamente", "发布成功"}
POST_FAILED = re.compile(
    r"(?:failed to (?:post|upload|publish)|(?:post|upload|posting|publishing) failed|"
    r"couldn['’]t (?:post|upload)|发布失败|上传失败)(?:\b|[，。]).*")
POST_BUSY = re.compile(
    r"(?:(?:uploading|posting|processing)(?:\b.*)|(?:正在)?(?:上传|发布|处理)中.*|\d{1,3}\s*%)")
POST_AGE = re.compile(r"(?:^|[·•]\s*|\s)(\d+)\s*(s|sec|secs|seconds?|m|min|mins|minutes?)\s+ago$")


def labels(tree, package, *, metadata=False):
    for node in tree.iter("node"):
        if node.get("package") != package or node.get("class") == "android.widget.EditText":
            continue
        if metadata and node.get("resource-id") == f"{package}:id/desc":
            continue
        for key in ("text", "content-desc"):
            value = " ".join(node.get(key, "").split())
            if value:
                yield node, value


def post_state(tree, package, caption=None):
    values = {value.casefold().rstrip(".!。！") for _, value in labels(tree, package, metadata=True)}
    if any(POST_FAILED.fullmatch(value) for value in values):
        return "failed"
    if any(POST_BUSY.fullmatch(value) for value in values):
        return "busy"
    if caption:
        values.discard(" ".join(caption.split()).casefold().rstrip(".!。！"))
    return "posted" if POST_CONFIRMATIONS.intersection(values) else None


def recent_photo(tree, package, submitted_at, now):
    """要求同一作品上只有一条 Photo 标记和一条与提交时间相符的相对时间。"""
    photos, ages = set(), set()
    for node, value in labels(tree, package, metadata=True):
        key = node.get("bounds") or id(node)
        if re.search(r"(?:^|\s)Photo(?:\s*[·•]|$)", value):
            photos.add(key)
        value = value.casefold()
        if re.search(r"(?:^|[·•]\s*|\s)just now$", value):
            ages.add((key, 0))
        else:
            match = POST_AGE.search(value)
            if match:
                ages.add((key, int(match[1]) * (60 if match[2].startswith("m") else 1)))
    return len(photos) == len(ages) == 1 and now - next(iter(ages))[1] >= submitted_at - 5


def matching_caption(tree, package, caption):
    if not caption:
        return True
    expected = " ".join(caption.split())
    values = list(labels(tree, package))
    descriptions = {value for node, value in values if node.get("resource-id") == f"{package}:id/desc"}
    if descriptions:
        return expected in descriptions
    if expected.casefold() in {"photo", "get more views", "just now"} or POST_AGE.fullmatch(expected.casefold()):
        return False
    return any(value == expected for _, value in values)


def own_profile(tree, package):
    page = Element("hierarchy")
    for node in tree.iter("node"):
        if node.get("package") == package:
            SubElement(page, "node", node.attrib)
    return profile_evidence(page)


def visible_bounds(node):
    match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
    if match:
        left, top, right, bottom = map(int, match.groups())
        if right > left and bottom > top:
            return left, top, right, bottom
    return None


def bounds(node):
    box = visible_bounds(node)
    if not box:
        raise ValueError("图片或导航控件缺少有效边界")
    return box


def caption_more(tree, package, caption):
    """只展开与截断文案同行、同容器的 more。"""
    descriptions = [node for node in tree.iter("node") if node.get("package") == package
                    and node.get("resource-id") == f"{package}:id/desc"]
    if len(descriptions) != 1:
        return None
    desc = descriptions[0]
    text = " ".join(desc.get("text", "").split())
    if not text.endswith("…") or len(text) < 2 or not " ".join(caption.split()).startswith(text[:-1]):
        return None
    left, top, right, bottom = bounds(desc)
    parents = {child: parent for parent in tree.iter() for child in parent}
    container = desc
    for _ in range(3):
        container = parents.get(container)
        if container is None or container.get("package") != package:
            break
        buttons = [node for node in container.iter("node") if node.get("package") == package
                   and node.get("text", "").strip().casefold() == "more"
                   and node.get("clickable") == node.get("enabled") == "true"]
        if len(buttons) > 1:
            break
        if buttons:
            x1, y1, x2, y2 = bounds(buttons[0])
            if left + right <= x1 + x2 <= right * 2 and top * 2 <= y1 + y2 <= bottom * 2:
                return buttons[0]
            break
    return None


def grid_tiles(tree, package):
    """只有多列图片网格内的纯数字才可作为浏览量。"""
    for grid in tree.iter("node"):
        if grid.get("package") != package or not grid.get("class", "").endswith(("GridView", "RecyclerView")):
            continue
        rows = {}
        for tile in grid:
            box = visible_bounds(tile)
            if tile.get("package") != package or not box:
                continue
            left, top, right, bottom = box
            rows.setdefault((top, right - left, bottom - top), {})[left] = tile
        for row in rows.values():
            if len(row) >= 2:
                yield from row.values()


def latest_post_tile(tree, package):
    """按视觉顺序选首个非草稿、非置顶的作品。"""
    tiles = {}
    grid = set(grid_tiles(tree, package))
    for node in tree.iter("node"):
        if (node.get("package") != package or node.get("clickable") != "true"
                or node.get("enabled") != "true" or not (box := visible_bounds(node))):
            continue
        text = " ".join(value for _, value in labels(node, package)).casefold()
        if re.search(r"\b(?:drafts?|pinned)\b|草稿|置顶", text):
            continue
        if not (re.search(r"\b(?:photo|video|views?)\b|图文|次播放", text)
                or (node in grid and re.fullmatch(r"[\d,.]+[kmb]?", text))):
            continue
        left, top, right, bottom = box
        if 0.8 <= (bottom - top) / (right - left) <= 1.9:
            tiles.setdefault((top, left), node)
    if not tiles:
        raise ValueError("个人主页未找到可核对的新作品")
    return tiles[min(tiles)]


def capture_tile(ui, tile):
    """仅保留目标缩略图，截图用后即删。"""
    try:
        from PIL import Image, ImageStat
    except ImportError as error:
        raise ValueError("图片核验需要安装 Pillow，未发布") from error
    box = bounds(tile)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "screen.png"
        ui.screenshot(path)
        with Image.open(path) as screen:
            if box[2] > screen.width or box[3] > screen.height:
                raise ValueError("图片控件超出截图范围")
            photo = screen.crop(box).convert("RGB")
    if max(ImageStat.Stat(center_crop(photo)).stddev) < 5:
        raise ValueError("缩略图尚未加载或缺少可辨识内容")
    return photo


def center_crop(photo, scale=1):
    # 去掉边角处的选图标识和播放量，统一正方形中心视野。
    side = round(min(photo.size) * 0.72 * scale)
    x, y = (photo.width - side) // 2, (photo.height - side) // 2
    return photo.crop((x, y, x + side, y + side)).resize((32, 32))


def matching_photo(expected, actual):
    from PIL import ImageChops, ImageStat

    # 同一原图在方形相册与竖版作品格内均居中铺满，缩放差不会超过格子宽高比差。
    wider, narrower = sorted((expected, actual), key=lambda im: im.width / im.height, reverse=True)
    ratio = (narrower.width * wider.height) / (narrower.height * wider.width)
    reference = center_crop(narrower)
    contrast = max(ImageStat.Stat(reference).stddev)
    if contrast < 5:
        return False
    steps = round((1 - ratio) * 24)
    for step in range(steps + 1):
        sample = center_crop(wider, 1 - step * (1 - ratio) / max(steps, 1))
        difference = ImageStat.Stat(ImageChops.difference(reference, sample))
        if max(difference.rms) <= min(24, contrast * 0.55):
            return True
    return False


def matching_visible_photo(expected, actual):
    """匹配至少半幅原图，允许上下裁剪；不接受低信息画面。"""
    from PIL import ImageChops, ImageStat

    reference = actual.resize((48, 48)).convert("RGB")
    if min(ImageStat.Stat(reference).stddev) < 12:
        return False
    ratio = actual.width / actual.height
    for fraction in (1, 0.9, 0.8, 0.7, 0.6, 0.5):
        width = min(expected.width, expected.height * ratio) * fraction
        height = width / ratio
        for x in (0, 0.25, 0.5, 0.75, 1):
            for y in (0, 0.125, 0.25, 0.375, 0.5, 0.625, 0.75, 0.875, 1):
                left, top = (expected.width - width) * x, (expected.height - height) * y
                sample = expected.crop((left, top, left + width, top + height)).resize((48, 48)).convert("RGB")
                difference = ImageStat.Stat(ImageChops.difference(reference, sample))
                if max(difference.rms) <= 12:
                    return True
    return False
