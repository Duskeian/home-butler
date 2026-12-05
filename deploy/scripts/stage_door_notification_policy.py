"""Build/check the local notification candidate. Does not publish, restart or send."""
import argparse
import ast
import difflib
import hashlib
import os
from pathlib import Path
import re
import subprocess

BASE = "5015fddb5eb9e30a8a09f7016ef3f9a7c1fceac71a4888c35e7c0bcae0b27798"
HELPERS = '''_SITE_A_RESIDENTS = frozenset(("成员A", "成员B", "成员C"))
_DOOR_ALERT_SITES = frozenset(("副宅", "主宅"))
_ALERT_MOVES = ("往门口走", "离开门口", "在门口停留", "经过门口", "走进门内", "走出门外")
_ALERT_COLOURS = ("深色", "浅色", "黑色", "白色", "灰色", "蓝色", "红色", "绿色", "黄色", "棕色")
_ALERT_CLOTHES = ("外套", "上衣", "裤子", "帽子")


def _alert_33_observation(obj):
    if not isinstance(obj, dict):
        return ""
    count = obj.get("count")
    move = obj.get("move")
    colour, garment = obj.get("colour"), obj.get("garment")
    count_words = {1: "一", 2: "两", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九", 10: "十"}
    if type(count) is not int or count not in count_words:
        return ""
    sentence = f"画面可见{count_words[count]}人"
    if move in _ALERT_MOVES:
        sentence += move
    if colour in _ALERT_COLOURS and garment in _ALERT_CLOTHES:
        sentence += ("，其中一人" if count > 1 else "，") + f"穿{colour}{garment}"
    return sentence


def _alert_33_validate_summary(summary):
    move = "|".join(_ALERT_MOVES)
    colour = "|".join(_ALERT_COLOURS)
    garment = "|".join(_ALERT_CLOTHES)
    pattern = rf"画面可见[一两三四五六七八九十]人(?:{move})?(?:，(?:其中一人)?穿(?:{colour})(?:{garment}))?"
    return summary if isinstance(summary, str) and re.fullmatch(pattern, summary) else ""


def _alert_site_a_clue(result, names, evidence_frames):
    item = result.get("home_candidate")
    if not isinstance(item, dict):
        return None
    name = item.get("name")
    signals = item.get("signals")
    if (not isinstance(name, str) or name not in names or item.get("unique") is not True
            or item.get("contradiction") is not False or not isinstance(signals, list)
            or supplied_time(item.get("sec"), evidence_frames) is None):
        return None
    allowed = {"partial_face", "distinctive_glasses", "hair", "height_build"}
    if any(not isinstance(x, str) or x not in allowed for x in signals):
        return None
    cues = set(signals)
    if len(cues) < 2 or not cues.intersection({"partial_face", "distinctive_glasses"}):
        return None
    return name


def _alert_site_a_name(identity, details, count, direction):
    if count != 1 or direction not in ("进门", "出门"):
        return None
    for prefix, level, markers in (
        ("家人：", 2, ("[通知证据:脸部]", "[通知证据:回看]")),
        ("疑似家人：", 1, ("[通知证据:线索]",)),
    ):
        if isinstance(identity, str) and identity.startswith(prefix):
            name = identity[len(prefix):]
            if name in _SITE_A_RESIDENTS and any(m in (details or "") for m in markers):
                return name, level
    return None


def _alert_card_text(site, count, direction, rows, verified=None):
    if site == "副宅":
        label = "副宅门磁触发"
        observation = next((s for row in rows if (s := _alert_33_validate_summary(row["summary"]))), "")
        if not observation and count > 0 and direction in ("进门", "出门", "经过"):
            observation = f"检测到{count}人{direction}"
        text = label + "，" + (observation or "画面不足以判断")
        if verified and count == 1 and direction in ("进门", "出门"):
            name = verified[0]
            if isinstance(name, str) and re.fullmatch(r"[\\u3400-\\u9fffA-Za-z·]{1,16}", name) and name not in ("陌生人", "无法辨认", "未知"):
                text += f"。已核对：{name}{direction}"
        return label, text + "。"
    if site == "主宅":
        results = [_alert_site_a_name(r["identity"], r["details"], r["people_count"], r["direction"])
                   for r in rows if r["direction"] == direction]
        known = {item[0] for item in results if item}
        if count == 1 and len(known) == 1:
            name = next(iter(known))
            level = max(item[1] for item in results if item)
            label = f"{'疑似' if level == 1 else ''}{name}{direction}"
        elif count and direction in ("进门", "出门", "经过"):
            label = f"{'有人' if count == 1 else str(count) + '人'}{direction}"
        else:
            label = "门磁触发"
        detail = label if label != "门磁触发" else "门磁触发，画面不足以判断"
        return f"主宅 · {label}", detail + "。"
    raise ValueError("unexpected site")


'''

OBS_PROMPT = '''    if site == "副宅":
        stage2_prompt += (
            "额外输出 door_observation 对象，独立于身份："
            '{"count":清楚看见的实际人数或null,"move":"往门口走|离开门口|在门口停留|经过门口|走进门内|走出门外"之一或null,'
            '"colour":"深色|浅色|黑色|白色|灰色|蓝色|红色|绿色|黄色|棕色"之一或null,'
            '"garment":"外套|上衣|裤子|帽子"之一或null}。'
            "只填有画面证据的项。move 只描述上述人当时的可见动作，不把靠近写成已进门。"
            "colour 和 garment 必须来自可见的同一人。不要描述姓名、亲属关系、性别或年龄。"
        )
'''
SITE_A_PROMPT = '''    if site == "主宅":
        stage2_prompt += (
            "主宅候选优先看提供的三位住户；住址本身不构成身份佐证，不强行三选一。"
            "仅单人明确进门或出门时评估身份。确认须有清楚正脸/侧脸与参考照吻合；"
            "返回 clear_face 和 face_sec，秒数须从已给截图取。"
            "尚不足确认但有可区分的独立线索时另填 home_candidate："
            '{"name":参考姓名或null,"unique":true或false,"contradiction":true或false,'
            '"signals":["partial_face"、"distinctive_glasses"、"hair"、"height_build"中的独立线索],'
            '"sec":有证据的截图秒数或null}。'
            "只在同一进出者至少有两类相互独立线索且其中有部分脸部或可区分眼镜时填候选。"
            "仅衣服颜色、地点、性别、年龄、推测、重叠遮挡、多人混淆、参考人差距不明显均应填 null。"
        )
'''
YJY_RESULT = '''    if site == "副宅":
        result["summary"] = _alert_33_observation(result.get("door_observation"))
    if site == "主宅":
        names = {entry.split("(", 1)[0] for entry in face_names} & _SITE_A_RESIDENTS
        detail = re.sub(r"\\[通知证据:[^\\]]*\\]", "", str(result.get("details") or ""))
        ident = result.get("identity")
        face_time = supplied_time(result.get("face_sec"), evidence_frames)
        result["identity"] = "无法辨认"
        count = result.get("people_count")
        if type(count) is int and count == 1 and direction in ("进门", "出门"):
            confirmed = (ident[3:] if isinstance(ident, str) and ident.startswith("家人：")
                         and ident[3:] in names and result.get("clear_face") is True
                         and face_time is not None else None)
            if confirmed:
                result["evidence_image"] = dict(evidence_frames)[face_time]
                result["identity"] = f"家人：{confirmed}"
                detail += f" [身份截图：原片第 {face_time:g} 秒] [通知证据:脸部]"
            else:
                suspected = _alert_site_a_clue(result, names, evidence_frames)
                match = None
                if direction == "出门" and names:
                    try:
                        match = await asyncio.wait_for(
                            review_yjy_exit(opened_at, names, face_parts, scene_note), timeout=35)
                    except Exception as exc:
                        print(f"[yjy-nas] opened_at={opened_at} review unavailable: {type(exc).__name__}", flush=True)
                if match and match[0] in names:
                    name, ts, _ = match
                    result["identity"] = f"家人：{name}"
                    detail += f" NAS 回看核对时刻 {datetime.fromtimestamp(ts):%H:%M:%S}。 [通知证据:回看]"
                elif suspected:
                    result["identity"] = f"疑似家人：{suspected}"
                    detail += " [通知证据:线索]"
        result["details"] = detail.strip()
        row = dict(identity=result["identity"], details=result["details"], people_count=count, direction=direction)
        _, line = _alert_card_text(site, count if type(count) is int and count > 0 else 0, direction, [row])
        result["summary"] = line.rstrip("。")
'''


def once(s, old, new):
    if s.count(old) != 1:
        raise ValueError(f"expected exactly one anchor: {old[:80]!r}")
    return s.replace(old, new, 1)


def span(s, first, last, new):
    if s.count(first) != 1 or s.count(last) != 1:
        raise ValueError(f"invalid span anchors: {first[:70]!r}")
    a, b = s.index(first), s.index(last)
    if b <= a:
        raise ValueError("anchors out of order")
    return s[:a] + new + s[b:]


def source_functions(s):
    return {n.name: ast.get_source_segment(s, n) for n in ast.parse(s).body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def build(source):
    f = source_functions(source)
    analyse = f["analyze_with_gemini"]
    updated = once(analyse, '                name = img.stem\n', '                name = img.stem\n'
                   '                if site == "主宅" and name not in _SITE_A_RESIDENTS:\n                    continue\n')
    updated = span(updated, '    strict_yjy_exit = ', '    result = await ai_call([*identity_media,', OBS_PROMPT + SITE_A_PROMPT)
    updated = span(updated, '    if strict_yjy_exit and direction == ', '    if face is not None or body is not None:', YJY_RESULT)
    result = once(source, analyse, HELPERS + updated)

    single = f["send_feishu_sync"]
    single_new = once(single, '    if FEISHU_ONLY_PERSON and people_count <= 0',
                      '    if site != "副宅" and FEISHU_ONLY_PERSON and people_count <= 0')
    single_new = once(single_new, '    details = (details or "").replace(',
        '''    if site in _DOOR_ALERT_SITES:
        event_row = dict(identity=identity, details=details, people_count=people_count,
                         direction=direction, summary=summary)
        title, body = _alert_card_text(site, people_count, direction, [event_row])
        return send_door_video_post(site, f"🚪 {title}", f"时间：{stamp}\\n{body}", rows, push_key)
    details = (details or "").replace(''')
    result = once(result, single, single_new)

    batch = f["send_batch_feishu_sync"]
    batch_new = once(batch, '    if FEISHU_ONLY_PERSON and not person_rows:',
                     '    if site != "副宅" and FEISHU_ONLY_PERSON and not person_rows:')
    batch_new = once(batch_new, '    cross_view = site == "副宅" and max_people > 0',
        '''    if site in _DOOR_ALERT_SITES:
        video = door_video_row(site, active)
        ordered = ([video] + [row for row in active if row is not video]) if video is not None else active
        stamp = datetime.fromtimestamp(opened_at).strftime("%Y-%m-%d %H:%M:%S")
        title, body = _alert_card_text(site, max_people, direction, ordered, verified_identity)
        result = send_door_video_post(site, f"🚪 {title}", f"时间：{stamp}\\n{body}", rows, push_key)
        return {**result, "views": len(active)}

    cross_view = site == "副宅" and max_people > 0''')
    result = once(result, batch, batch_new)

    incomplete = f["send_incomplete_door_card"]
    incomplete_new = once(incomplete, '    analyzed = sum(',
        '''    if job["site"] in _DOOR_ALERT_SITES:
        title, body = _alert_card_text(job["site"], 0, None, [])
        return send_door_video_post(job["site"], f"🚪 {title}", f"时间：{stamp}\\n{body}", rows, job["push_key"])
    analyzed = sum(''')
    result = once(result, incomplete, incomplete_new)
    compile(result, "<candidate>", "exec")
    return result



def check(source, candidate):
    import asyncio
    import base64
    from datetime import datetime
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock

    old, new = source_functions(source), source_functions(candidate)
    for fn in ("door_video_row", "send_door_video_post", "deliver_door_job", "verify_batch_identity", "review_yjy_exit"):
        assert old[fn] == new[fn], fn

    tree = ast.parse(candidate)
    names = {"send_feishu_sync", "send_batch_feishu_sync", "send_incomplete_door_card",
             "analyze_with_gemini", "door_video_row", "send_door_video_post"}
    select = [n for n in tree.body if getattr(n, "name", "") in names
              or getattr(n, "name", "").startswith("_alert_")
              or isinstance(n, ast.Assign) and any(
                  isinstance(t, ast.Name) and (t.id.startswith("_ALERT_") or t.id in
                  {"_DOOR_ALERT_SITES", "_SITE_A_RESIDENTS"}) for t in n.targets)]
    posted = Mock(return_value={"ok": True})
    rows = []
    ns = dict(re=re, datetime=datetime, asyncio=asyncio, base64=base64, Path=Path,
              FEISHU_APP_ID="test", FEISHU_APP_SECRET="test", FEISHU_OPEN_ID="test",
              FEISHU_ONLY_PERSON=True, ZHIPU_API_KEY="test",
              db_exec=lambda *args, **kw: rows, primary_identity_cameras=lambda: {"04", "外墙"},
              WATCHED_DOORS={"a": {"site": "副宅", "cameras": [
                  {"door_name": "04", "source": "rtsp", "channel": "401"},
                  {"door_name": "外墙", "source": "cloud", "channel": "other"}]},
                  "b": {"site": "主宅", "cameras": [{"door_name": "NAS", "source": "nas"}]}})
    exec(compile(ast.Module(body=select, type_ignores=[]), "<notification-contract>", "exec"), ns)

    checks = []
    def passed(label, outcome):
        assert outcome, label
        checks.append(label)

    row = dict(status="done", people_count=2, direction="进门", identity="家人：未核对人",
               summary="画面可见两人往门口走，其中一人穿深色外套", details="疑似陌生男子，35岁",
               door_name="04", clip_path="clips/04.mp4")
    ns["send_door_video_post"] = posted
    def single(site, item):
        rows[:] = [item]
        ns["send_feishu_sync"](1, site, item["door_name"], 0, item["people_count"], item["direction"],
                               item["identity"], item["summary"], item["details"], None, "idempotent")
        return posted.call_args.args

    def batch(site, items, verified=None):
        rows[:] = items
        ns["send_batch_feishu_sync"](site, 0, list(range(len(items))), verified, "idempotent")
        return posted.call_args.args

    a = single("副宅", row)
    passed("33 单路可见描述、去除身份/性别/年龄、保留录像输入和去重键",
           row["summary"] in a[2] and "\n" in a[2] and "身份" not in a[1]+a[2] and "35岁" not in a[2]
           and a[3][0]["clip_path"] == row["clip_path"] and a[4] == "idempotent")
    a = batch("副宅", [dict(row, door_name="外墙", summary="画面可见一人经过门口"), row])
    passed("33 批量优先用海康 04 的可见描述", row["summary"] in a[2] and "一人经过" not in a[2])
    a = batch("副宅", [dict(row, summary="疑似爸爸和陌生人", identity="家人：爸爸")])
    passed("33 旧摘要和单机位姓名不会漏出", all(t not in a[1]+a[2] for t in ("爸爸", "陌生人", "疑似")))
    a = batch("副宅", [dict(row, people_count=1, summary="画面可见一人往门口走")], ("爸爸", "04", 1, b""))
    passed("33 仅已复核单人可带姓名", "已核对：爸爸进门" in a[2])
    a = single("副宅", dict(row, people_count=0, direction="无人", summary="无", identity="无人"))
    passed("33 无明确人员依然通知", "门磁触发" in a[2] and "画面不足以判断" in a[2])
    a = batch("副宅", [dict(row, people_count=0, direction="无人", summary="无", identity="无人")])
    passed("33 批量无人依然通知", "门磁触发" in a[2])
    ns["send_incomplete_door_card"]({"site":"副宅", "opened_at":0, "push_key":"idempotent"}, [])
    a = posted.call_args.args
    passed("分析不全的通知不带身份", "画面不足以判断" in a[2] and "身份" not in a[2])

    y = dict(row, people_count=1, door_name="NAS", clip_path="clips/nas.mp4", direction="出门",
             summary="旧摘要含姓名", details=" [通知证据:脸部]", identity="家人：成员C")
    passed("主宅确认姓名", "成员C出门" in single("主宅", y)[2] and "疑似" not in posted.call_args.args[2])
    passed("主宅疑似姓名", "疑似成员B出门" in single("主宅",
           dict(y, identity="疑似家人：成员B", details="[通知证据:线索]"))[2])
    passed("主宅旧姓名无证据不显示", "有人出门" in single("主宅", dict(y, details="旧资料"))[2]
           and "成员C" not in posted.call_args.args[1] + posted.call_args.args[2])
    passed("主宅候选名单之外不报姓名", "有人出门" in single("主宅", dict(y, identity="家人：不在名单"))[2])
    passed("主宅多人不沿用单人姓名", "2人出门" in single("主宅", dict(y, people_count=2))[2])
    passed("主宅跨路身份冲突不报姓名", "有人出门" in batch("主宅", [y, dict(y, identity="家人：成员B")])[2])
    passed("主宅未知方向不报姓名", "成员C" not in single("主宅", dict(y, direction="方向不明"))[2])

    with TemporaryDirectory(prefix="local-door-tests-") as d:
        base = Path(d)
        ns["DATA_DIR"], ns["CLIPS_DIR"] = base, base / "clips"
        ns["CLIPS_DIR"].mkdir()
        (ns["CLIPS_DIR"] / "04.mp4").write_bytes(b"synthetic placeholder")
        card = Mock(return_value={"ok": True})
        ns.update(_feishu_token_sync=lambda: "stub-token", post_door_card=card,
                  upload_door_video=Mock(return_value="stub-file"))
        real_post = next(n for n in select if getattr(n, "name", "") == "send_door_video_post")
        exec(compile(ast.Module(body=[real_post], type_ignores=[]), "<video-post>", "exec"), ns)
        ns["send_door_video_post"]("副宅", "title", "body", [row], "key")
        blocks = card.call_args.args[1]["zh_cn"]["content"]
        passed("录像可用时挂媒体附件", blocks[-1][0]["tag"] == "media")
        ns["upload_door_video"].side_effect = RuntimeError("simulated")
        ns["send_door_video_post"]("副宅", "title", "body", [row], "key")
        blocks = card.call_args.args[1]["zh_cn"]["content"]
        passed("录像上传失败仍保留文字通知", blocks[0][0]["text"] == "body" and "未能附上" in blocks[-1][0]["text"])

        ns["FACES_DIR"] = base / "refs"
        ns["FACES_DIR"].mkdir()
        for name in ("我", "成员C", "成员B", "非住户"):
            (ns["FACES_DIR"] / f"{name}.jpg").write_bytes(b"synthetic reference")
        frames = [(1.0, b"first"), (2.0, b"second")]
        ns.update(extract_keyframes_sync=lambda *a: frames, frame_parts=lambda a: [],
                  supplied_time=lambda t, f: t if type(t) in (int, float) and t in dict(f) else None)

        def analyse(site, verdict, direction="出门", match=None):
            answers = iter([dict(has_person=True), dict(verdict)])
            async def ai(parts):
                assert site != "主宅" or not any("非住户" in p.get("text", "") for p in parts)
                return next(answers)
            async def direction_check(*a):
                return direction, 1.0, 2.0, frames
            async def review(*a):
                return match
            ns.update(ai_call=ai, confirm_direction=direction_check, review_yjy_exit=review)
            return asyncio.run(ns["analyze_with_gemini"](Path("fake.mp4"), site, "门口", 0))

        weak = dict(people_count=1, direction="出门", home_candidate=dict(
                    name="成员C", unique=True, contradiction=False, signals=["partial_face", "hair"], sec=1))
        strong = dict(weak, identity="家人：我", clear_face=True, face_sec=1)
        p = analyse("主宅", strong)
        passed("主宅证据清楚确认，住户参考照范围受限", p["identity"] == "家人：我" and "[通知证据:脸部]" in p["details"])
        p = analyse("主宅", weak)
        passed("主宅两类独立线索只给疑似", p["identity"] == "疑似家人：成员C")
        p = analyse("主宅", weak, match=("成员B", 1, b"fake"))
        passed("NAS 明确结果覆盖疑似候选", p["identity"] == "家人：成员B" and "[通知证据:回看]" in p["details"])
        for tag, frag in (
            ("只有衣色", dict(signals=["clothing", "hair"])), ("重复单一线索", dict(signals=["partial_face", "partial_face"])),
            ("候选冲突", dict(contradiction=True)), ("非唯一", dict(unique=False)),
            ("引用不存在画面时间", dict(sec=99)), ("不在参考名单", dict(name="非住户")),
        ):
            r = analyse("主宅", dict(weak, home_candidate=dict(weak["home_candidate"], **frag)))
            passed(f"主宅拒绝证据不足：{tag}", r["identity"] == "无法辨认")
        p = analyse("主宅", dict(strong, details="[通知证据:脸部]", face_sec=99, home_candidate=None))
        passed("无效脸部时间无法伪造确认标记", p["identity"] == "无法辨认" and "[通知证据:" not in p["details"])
        p = analyse("主宅", dict(strong, direction="进门"), direction="进门")
        passed("主宅进门和出门都使用证据分级", p["identity"] == "家人：我")
        p = analyse("副宅", dict(weak, people_count=2,
                    door_observation=dict(count=2, move="往门口走", colour="深色", garment="外套")))
        passed("33 分析生成结构化客观摘要", p["summary"] == row["summary"])
        p = analyse("副宅", dict(weak, summary="猜测姓名和年龄",
                    door_observation=dict(count=2, move="可能是某人", colour="未知", garment="外套")))
        passed("33 分析只渲染白名单可见字段", p["summary"] == "画面可见两人")

    for label in checks:
        print("PASS:", label)
    return len(checks)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    src = cli.add_mutually_exclusive_group(required=True)
    src.add_argument("--source", type=Path, help="exact read-only app.py baseline")
    src.add_argument("--read-approved-local-router", action="store_true",
                     help="read only the current app.py using the existing local SSH connection")
    cli.add_argument("--patch", type=Path, help="write a local review patch; never modify app.py")
    cli.add_argument("--work-log", type=Path, help="append a verified local changelog after all checks pass")
    args = cli.parse_args()
    if args.source:
        raw = args.source.read_bytes()
    else:
        raw = subprocess.check_output(
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5",
             "root@192.168.1.2", "docker exec door-monitor cat /app/app.py"], timeout=15)
    actual = hashlib.sha256(raw).hexdigest()
    if actual != BASE:
        raise SystemExit(f"Source has changed: {actual}; rebase and retest before preparing any release.")
    source = raw.decode("utf-8")
    candidate = build(source)
    tests = check(source, candidate)
    after = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    print(f"PASS: {tests} local scenarios; candidate sha256={after}; production not changed")
    if args.patch:
        if args.patch.suffix != ".patch" or args.patch.resolve() == (args.source or Path("app.py")).resolve():
            raise SystemExit("Output must be a separate .patch path")
        patch = "".join(difflib.unified_diff(source.splitlines(keepends=True), candidate.splitlines(keepends=True),
                                            fromfile="a/app.py", tofile="b/app.py", n=2))
        with args.patch.open("x", encoding="utf-8", newline="\n") as f:
            f.write(patch)
    if args.work_log:
        entry = f"""
## 2026-12-03｜两处门禁通知规则（本地候选，未上线）

- **副宅**：单路、批量、分析不全都保留门磁事件。用人数、可见动作、衣着等固定字段拼通知；无确认身份时完全省略，不在标题或正文显示单机位猜测、性别或年龄。已有跨镜头核对的单人姓名才可显示。保留海康 04 录像选择，缺片或上传失败仍发文字。
- **主宅**：参考范围限三位住户，地址和衣服不作为身份依据。对方向已确认的单人进出实现三档：清晰脸部/已确认 NAS 回看直报；时间有效、唯一且无冲突的至少两类线索只报疑似；其余不报姓名。多人、方向不明或跨路冲突不硬配姓名。保留进出判断、录像选择、发送重试和去重逻辑。
- **本地文件**：`部署/stage_door_notification_policy.py` 与 `部署/door_notification_policy_20261203.patch`。基线 SHA-256：`{actual}`；候选 SHA-256：`{after}`。
- **验收**：从只读 SSH 读取当前基线，在 Windows 本地内存构造候选，整文件编译通过。提取实际分析、单路、批量、分析不全及录像发送入口，使用合成数据与模拟模型/发送验证 {tests} 个场景；未读取或发送真实录像、未发飞书、未写旁路由或重启容器。
- **上线与回滚**：尚未部署，不需回滚生产。若后续获授权上线，先重新校验活动源码、合并任何并行候选，备份当前 `app.py` 后再应用；首条自然事件须分别核对两处文案、附件和疑似门槛。异常时恢复该备份并回读验证。若需撤销本地候选，只移除上述两个候选文件，此条日志保留。
"""
        with args.work_log.open("a", encoding="utf-8", newline="") as f:
            f.write(entry)


if __name__ == "__main__":
    main()

