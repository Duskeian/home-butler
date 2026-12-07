"""Offline validation for structured captions. Does not contact model or send notifications."""
import json

COLORS = {
    "深色", "浅色", "黑色", "白色", "灰色", "红色", "橙色", "黄色",
    "绿色", "蓝色", "深蓝色", "粉色", "紫色", "蓝紫色", "棕色", "米色",
}
KINDS = {"上衣", "外套", "内搭", "帽子", "裤子", "裙子"}
ITEMS = {"袋子", "塑料袋", "手提包", "双肩包", "雨伞", "箱子", "提袋", "背包"}
FIELDS = {"outer", "inner", "bottom", "item"}


def phrase(value, nouns):
    if type(value) is not list or len(value) != 2:
        return None
    color, kind = value
    if type(color) is not str or type(kind) is not str:
        return None
    if color not in COLORS | {""} or kind not in nouns:
        return None
    return color + kind


def caption(local_count, presence_verified, raw):
    fallback = "画面中有人" if presence_verified is True else None
    if type(local_count) is not int or not 1 <= local_count <= 8:
        return fallback
    if presence_verified is not True:
        return None
    if not isinstance(raw, str) or not 1 <= len(raw) <= 1500:
        return fallback
    try:
        def unique(entries):
            d = {}
            for k, v in entries:
                if k in d:
                    raise ValueError("duplicate field")
                d[k] = v
            return d

        r = json.loads(raw, object_pairs_hook=unique)
        if set(r) != {"count", "people"} or type(r["count"]) is not int or r["count"] != local_count:
            return fallback
        people = r["people"]
        if type(people) is not list or len(people) != local_count:
            return fallback
        descriptions = []
        for p in people:
            if type(p) is not dict or set(p) - FIELDS:
                return fallback
            bits = []
            for name in ("outer", "inner", "bottom", "item"):
                if name not in p:
                    continue
                v = phrase(p[name], ITEMS if name == "item" else KINDS)
                if v is None:
                    return fallback
                bits.append(("携带" if name == "item" else "穿") + v)
            if bits:
                descriptions.append("一人" + "、".join(bits))
        result = f"画面同一时刻可见{local_count}人"
        return result + ("：" + "；".join(descriptions) if descriptions else "")
    except (TypeError, ValueError, KeyError, RecursionError):
        return fallback


def test():
    def j(c, p):
        return json.dumps({"count": c, "people": p}, ensure_ascii=False)

    example = j(3, [
        {"outer": ["深蓝色", "上衣"], "item": ["白色", "塑料袋"]},
        {"outer": ["黑色", "外套"], "inner": ["白色", "内搭"]},
        {"outer": ["蓝紫色", "外套"]},
    ])
    assert caption(3, True, example) == "画面同一时刻可见3人：一人穿深蓝色上衣、携带白色塑料袋；一人穿黑色外套、穿白色内搭；一人穿蓝紫色外套"
    assert caption(2, True, example) == "画面中有人"
    assert caption(None, False, example) is None
    assert caption(3, False, example) is None
    assert caption(3, True, j(3, [{}, {}, {"identity": "Alice"}])) == "画面中有人"
    assert caption(1, True, j(True, [{}])) == "画面中有人"
    assert caption(1, True, '{"count":1,"count":2,"people":[{}]}') == "画面中有人"
    assert caption(1, True, j(1, [{"item": ["凭据", "手提包"]}])) == "画面中有人"
    assert caption(1, True, j(1, [{}])) == "画面同一时刻可见1人"
    return True


if __name__ == "__main__":
    test()
    print("9 caption checks passed")
