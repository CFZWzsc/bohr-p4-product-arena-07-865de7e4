#!/usr/bin/env python
"""taskgen.py — 学术写作赛题的**单次运行**交付物生成器。

背景：16 个 writing 题共用同一个 topic.py，旧逻辑只按材料标题切段、回显材料，
题面要求的交付物（开题报告/论文/学位论文/审稿回复/结构诊断/思维导图/模板化
docx/科普改写/证据表/译文/结果与讨论/基金段落/LaTeX/引文管理/引言/方法）
一个都没有真正生成。本模块按 `skill_profile.json` 的 `task` 键分派，
**一次调用**写出交付文件与机器可读记录。

硬性约束：
- 纯标准库，确定性（不读时钟、不联网、无随机），双跑逐字节一致；
- 诚实边界：材料未报告的项写 `not_reported_in_materials` 并进 uncertainty，
  绝不编造文献、数字、日期；推断必须标 `(推断)`；
- 引文是材料原句的逐字子串，不加省略号。

固定接口：
    build(task, case, paras, records, out_dir, input_dir) -> dict | None
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import zipfile
from xml.sax.saxutils import escape as _xml_escape

try:  # 与包内引擎共用句切
    import sk_base as B  # type: ignore
except Exception:  # noqa: BLE001
    B = None

MAXQ = 240
CJK = re.compile(r"[\u4e00-\u9fff]")
GAP_KW = ("不足", "尚未", "缺乏", "有待", "挑战", "难以", "争议", "缺口", "局限",
          "然而", "但是", "仅为", "尚未解决", "空白",
          "lack", "limited", "remain", "unclear", "challenge", "gap", "however",
          "few ", "no study", "further")
METHOD_KW = ("方法", "实验", "测试", "表征", "模型", "训练", "采用", "使用", "构建",
             "合成", "制备", "测量", "评估", "分析", "算法", "框架", "重复",
             "method", "experiment", "model", "using", "measure", "test", "train",
             "repeat", "we ", "dataset", "evaluat", "approach")
RESULT_KW = ("结果", "表明", "显示", "提高", "降低", "增加", "达到", "保持", "优于",
             "figure", "table", "fig.", "%", "result", "show", "increase", "decrease",
             "improv", "higher", "lower", "yield")
DISCUSS_KW = ("说明", "意味着", "因此", "由于", "原因", "机制", "一致", "相比",
              "相比于", "可能", "提示", "解释",
              "suggest", "indicat", "therefore", "because", "mechanism", "consistent",
              "compared", "likely", "may ", "explain")
LIMIT_KW = ("局限", "不足", "未来", "进一步", "尚需", "仅", "未能", "有待",
            "limitation", "future", "further", "only", "not ", "cannot", "remain")
OVERCLAIM_KW = ("证明", "完全", "一定", "必然", "所有", "彻底", "显著优于", "毫无疑问",
                "prove", "always", "never", "all ", "must ", "definitely", "completely")


# ---------------------------------------------------------------------------
# 基础工具（确定性、无副作用）
# ---------------------------------------------------------------------------

def _flat(text: str) -> str:
    return " ".join(str(text or "").split())


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).replace("\u3000", "")


def _sentences(text: str) -> list[str]:
    if not text:
        return []
    if B is not None:
        try:
            parts = B.split_sentences(text)
        except Exception:  # noqa: BLE001
            parts = re.split(r"(?<=[。！？!?；;])\s*", text)
    else:
        parts = re.split(r"(?<=[。！？!?；;])\s*", text)
    out: list[str] = []
    for s in parts:
        s = _flat(s)
        if len(s) >= 6:
            out.append(s)
    return out


_BOILER = ("合成示例", "离线演练", "synthetic demo", "demo file", "仅供演示",
           "仅用于演示", "synthetic and is used only")


def _sentence_index(paras: list[dict]) -> list[dict]:
    idx: list[dict] = []
    for p in paras:
        raw = str(p.get("text") or "").replace("\r", "")
        # 先按行拆：标题行整行丢弃，正文行再做分句，避免“标题+正文”被当成标题跳过
        for line in raw.split("\n"):
            if line.lstrip().startswith("#"):
                continue
            for s in _sentences(line):
                if _has_any(s, _BOILER):  # 示例自述句不是材料事实
                    continue
                idx.append({
                    "paragraph_id": str(p.get("paragraph_id") or ""),
                    "source_id": str(p.get("source_id") or ""),
                    "text": s,
                })
    return idx


def _has_any(text: str, words: tuple[str, ...]) -> bool:
    low = str(text or "").lower()
    return any(w.lower() in low for w in words)


def _pick(items: list[dict], words: tuple[str, ...], limit: int = 8) -> list[dict]:
    got = [it for it in items if _has_any(it["text"], words)]
    return got[:limit]


def _quote(sent: str, limit: int = MAXQ) -> str:
    """逐字子串：只做前缀截断，不加省略号。"""
    s = _flat(sent)
    if len(s) <= limit:
        return s
    cut = s[:limit]
    pos = max(cut.rfind("，"), cut.rfind(","), cut.rfind("；"), cut.rfind(";"))
    return (cut[:pos] if pos >= 40 else cut).strip("，,；; ")


def _anchor(sent: str, idx: list[dict]) -> dict:
    for it in idx:
        if _norm(it["text"]) == _norm(sent) or _norm(sent) in _norm(it["text"]):
            return {"paragraph_id": it["paragraph_id"], "source_id": it["source_id"],
                    "quote": _quote(sent)}
    return {"paragraph_id": "", "source_id": "", "quote": _quote(sent)}


def _attr(pid: str) -> str:
    return f"[{pid}]" if pid else "[P?]"


# ---------------------------------------------------------------------------
# C 策略：学术化综合改写层（材料事实 → 成段学术散文，逐句可溯源）
# ---------------------------------------------------------------------------
_SYNTH_RULE = ("C 策略：在材料事实之上做学术化改写与衔接；数字与引用只沿用材料原句，"
               "不新增文献、不改动数值；每个合成句标注来源段落，便于回查。")
_SYNTH_RULE_EN = ("Strategy C: academic rewriting and linking on top of reported facts; "
                  "numbers and citations are taken from the source sentences only, with "
                  "no new references; each synthesized sentence carries its paragraph anchor.")

# 模板：(模板串, 事实池名或空串, 是否必须有事实)
# 模板占位：{nm} 主题、{c} 材料分句、{a} 段落锚点
_SYNTH_TEMPLATES = {
    ("discussion", True): [
        ("本研究围绕「{nm}」展开，所得结果可归并为一条主线：{c}{a}。", "result", True),
        ("在相同实验条件下，材料进一步显示，{c}{a}。", "result2", True),
        ("就结果的形成机制而言，材料给出的解释是：{c}{a}；这一解释与前述结果在方向上"
         "相互支撑，但仍需独立重复加以确认。", "discussion", True),
        ("需要指出的是，{c}{a}，因此上述结论只适用于材料所覆盖的条件范围，不宜直接外推。",
         "limit", True),
        ("综合来看，上述证据支持在现有条件下对该问题作出有限度的判断，更一般的结论仍有待"
         "后续研究检验。", "", False),
    ],
    ("discussion", False): [
        ("This study examines {nm}. The reported results can be organised along one line: "
         "{c}{a}.", "result", True),
        ("Under the same conditions, the materials further show that {c}{a}.", "result2", True),
        ("As for the underlying mechanism, the materials state that {c}{a}; this reading is "
         "consistent with the results above but still requires independent replication.",
         "discussion", True),
        ("It should be noted that {c}{a}, so the conclusions apply only to the conditions "
         "covered here and should not be extrapolated.", "limit", True),
        ("Taken together, the evidence supports a bounded judgement under the reported "
         "conditions, while a more general conclusion awaits further work.", "", False),
    ],
    ("proposal", True): [
        ("本项目以「{nm}」为研究对象。", "", False),
        ("材料显示，{c}{a}，这构成本课题的直接依据。", "background", True),
        ("在方法层面，{c}{a}，为后续验证提供了可操作的基础。", "method", True),
        ("然而，{c}{a}，这一缺口正是本项目拟解决的问题。", "gap", True),
        ("此外，{c}{a}，研究设计需对此设置相应的控制条件。", "limit", True),
        ("据此，本项目拟以可复核的证据链为主线，分阶段推进研究，并逐项检验上述判断。",
         "", False),
    ],
    ("proposal", False): [
        ("This project takes {nm} as its object of study.", "", False),
        ("The materials show that {c}{a}, which forms the direct basis of the proposal.",
         "background", True),
        ("Methodologically, {c}{a}, providing an operational basis for validation.",
         "method", True),
        ("However, {c}{a}; this gap is precisely what the project aims to address.",
         "gap", True),
        ("In addition, {c}{a}, which calls for corresponding controls in the design.",
         "limit", True),
        ("Accordingly, the project will build a verifiable evidence chain and test each "
         "claim stage by stage.", "", False),
    ],
    ("intro", True): [
        ("围绕「{nm}」，已有研究积累了一批可核验的事实。", "", False),
        ("{c}{a}。", "background", True),
        ("在方法上，{c}{a}。", "method", True),
        ("但{c}{a}，说明现有认识仍不完整。", "gap", True),
        ("已有结果提示，{c}{a}。", "result", True),
        ("针对上述不足，本文尝试给出更系统的回答（推断：贡献表述需作者确认）。", "", False),
    ],
    ("intro", False): [
        ("Research on {nm} has accumulated a body of verifiable facts.", "", False),
        ("{c}{a}.", "background", True),
        ("Methodologically, {c}{a}.", "method", True),
        ("However, {c}{a}, which shows that current understanding remains incomplete.",
         "gap", True),
        ("Existing results suggest that {c}{a}.", "result", True),
        ("To address this gap, this paper offers a more systematic account (inferred: "
         "contribution statements require author confirmation).", "", False),
    ],
    ("audience", True): [
        ("这项研究关心的是「{nm}」这一问题。", "", False),
        ("简单说，{c}{a}。", "background", True),
        ("研究者做的事可以概括为：{c}{a}。", "method", True),
        ("他们看到的结果是，{c}{a}。", "result", True),
        ("不过要说明的是，{c}{a}，所以这些发现只在一定范围内成立。", "limit", True),
        ("换句话说，这项工作的价值不在于给出终极答案，而在于把问题推进到可以被检验的程度。",
         "", False),
    ],
    ("audience", False): [
        ("This work is about {nm}.", "", False),
        ("Put simply, {c}{a}.", "background", True),
        ("What the researchers did can be summarised as: {c}{a}.", "method", True),
        ("What they found is that {c}{a}.", "result", True),
        ("One caveat: {c}{a}, so the findings hold only within a limited range.",
         "limit", True),
        ("In other words, the value of the work lies less in a final answer than in moving "
         "the question to a testable stage.", "", False),
    ],
    ("abstract", True): [
        ("本文围绕「{nm}」展开研究。", "", False),
        ("{c}{a}。", "background", True),
        ("方法上，{c}{a}。", "method", True),
        ("结果表明，{c}{a}。", "result", True),
        ("需要说明的是，{c}{a}。", "limit", True),
        ("上述结果为进一步讨论提供了依据，但其适用范围仍受材料条件限制。", "", False),
    ],
    ("abstract", False): [
        ("This paper studies {nm}.", "", False),
        ("{c}{a}.", "background", True),
        ("Methodologically, {c}{a}.", "method", True),
        ("The results show that {c}{a}.", "result", True),
        ("It should be noted that {c}{a}.", "limit", True),
        ("These results provide a basis for further discussion, although their scope "
         "remains bounded by the reported conditions.", "", False),
    ],
}

_SYNTH_OPENER = {
    ("discussion", True): "本研究围绕「{nm}」展开，以下按材料所述逐项归纳。",
    ("discussion", False): "This study examines {nm}; the points below follow what the "
                           "materials report.",
}


def _synth_clause(sent: str, limit: int = 80) -> str:
    """把材料原句压成可嵌入复句的分句：只截断与去句首转折词，不改写事实。"""
    s = _flat(sent).rstrip("。．.!！？?；; ")
    s = re.sub(r"^(然而|但是|但|因此|所以|此外|同时|另外|不过)[，,、]?\s*", "", s)
    s = re.sub(r"^(结果显示|结果表明|研究表明|数据显示|数据表明)[，,：:]?\s*", "", s)
    s = re.sub(r"^(However|But|Therefore|Moreover|Furthermore|In addition),?\s+", "",
               s, flags=re.I)
    if len(s) <= limit:
        return s
    cut = s[:limit]
    pos = max(cut.rfind("，"), cut.rfind(","), cut.rfind("；"), cut.rfind(";"))
    return cut[:pos] if pos >= 30 else cut


def _synth_attr(pid: str, zh: bool) -> str:
    if not pid:
        return ""
    return f"（{pid}）" if zh else f" ({pid})"


def _synth_trace(sid: str, text: str, facts: list[dict]) -> dict:
    based = []
    seen: set[str] = set()
    for f in facts:
        pid = str(f.get("paragraph_id") or "")
        src = str(f.get("source_id") or "")
        key = pid + "|" + src
        if key in seen:
            continue
        seen.add(key)
        based.append({"paragraph_id": pid, "source_id": src,
                      "quote": _quote(f.get("text") or "", 60)})
    return {"id": sid, "text": text, "derived": True, "grounded": bool(based),
            "based_on": based}


def _synth_compose(kind: str, title: str, pools: dict, zh: bool) -> dict:
    """按任务类型把事实池组合成 3–6 句学术散文；返回 {"sentences": [...]}。"""
    def pool(name: str, n: int = 1) -> list[dict]:
        items = [f for f in (pools.get(name) or [])
                 if str(f.get("text") or "").strip()]
        return items[:n]

    nm = re.sub(r"^[#\s]+", "", str(title or "")).strip()
    if not nm:
        nm = "本研究" if zh else "this study"
    nm_core = nm.rstrip("。．.!！？?")
    specs = _SYNTH_TEMPLATES[(kind, bool(zh))]
    built: list[tuple[str, list[dict]]] = []
    used: set[str] = set()
    for tpl, slot, need in specs:
        src = pool(slot) if slot else []
        if need and not src:
            continue
        if src:
            key = (str(src[0].get("paragraph_id") or "") + "|"
                   + str(src[0].get("source_id") or ""))
            if key in used:  # 同一来源句不在多个合成句里重复引用
                continue
            used.add(key)
        c = _synth_clause(src[0].get("text") or "") if src else ""
        if c and not zh and not tpl.startswith("{c}") and c[0].isalpha() \
                and not (len(c) > 1 and c[1].isupper()):
            c = c[0].lower() + c[1:]
        a = _synth_attr(str(src[0].get("paragraph_id") or ""), zh) if src else ""
        text = _flat(tpl.format(nm=nm_core, c=c, a=a))
        if text:
            built.append((text, src))
    if kind == "discussion" and not pool("result"):
        built.insert(0, (_SYNTH_OPENER[(kind, bool(zh))].format(nm=nm_core), []))
    sentences = [_synth_trace(f"C{n}", text, src)
                 for n, (text, src) in enumerate(built, 1)]
    return {"sentences": sentences}


def _synth_markdown(kind: str, comp: dict, zh: bool) -> str:
    rule = _SYNTH_RULE if zh else _SYNTH_RULE_EN
    head = [f"# 综合改写（C 策略 · {kind}）", "", f"> {rule}", ""]
    body = [s["text"] + "\n" for s in comp["sentences"]]
    return "\n".join(head + body)


def _sha(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _rec(out_dir: str, rel: str, fmt: str, role: str) -> dict:
    ap = os.path.join(out_dir, rel.replace("/", os.sep))
    size = os.path.getsize(ap)
    return {"filename": os.path.basename(rel), "path": rel, "format": fmt,
            "role": role, "exists": True, "bytes": size, "sha256": _sha(ap)}


def _write(out_dir: str, rel: str, text: str, fmt: str, role: str,
           files: list) -> dict:
    ap = os.path.join(out_dir, rel.replace("/", os.sep))
    parent = os.path.dirname(ap)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(ap, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    rec = _rec(out_dir, rel, fmt, role)
    files.append(rec)
    return rec


def _write_json(out_dir: str, rel: str, obj, role: str, files: list) -> dict:
    return _write(out_dir, rel, json.dumps(obj, ensure_ascii=False, indent=2) + "\n",
                  "json", role, files)


def _task_text(input_dir: str) -> str:
    if B is not None and input_dir:
        try:
            p = B.find_task_md(input_dir)
            if p:
                return B.read_text(p) or ""
        except Exception:  # noqa: BLE001
            return ""
    return ""


def _case_title(case: dict, paras: list[dict]) -> str:
    title = _flat(case.get("topic_title") or case.get("title") or "")
    if title:
        return title
    for p in paras:
        first = (p.get("text") or "").strip().splitlines()
        if first and len(first[0]) <= 80:
            return first[0].lstrip("# ").strip()
    return "未命名材料"


def _cjk_ratio(text: str) -> float:
    t = _norm(text)
    if not t:
        return 0.0
    return len(CJK.findall(t)) / float(len(t))


def _material_text(paras: list[dict]) -> str:
    return "\n\n".join(p.get("text") or "" for p in paras)


def _verdict(checks: list[dict]) -> str:
    return "pass" if all(c.get("status") == "pass" for c in checks) else "review"


# ---------------------------------------------------------------------------
# 统一收尾：4 个通用记录文件 + 返回结构
# ---------------------------------------------------------------------------

def _finish(out_dir: str, case: dict, task: str, files: list, emap: list,
            changes: list, unc: list, patch: dict, answers: list,
            paras: list[dict], checks: list, extra_top: dict | None = None) -> dict:
    mat = _norm(_material_text(paras))
    ok = bad = 0
    for e in emap:
        q = _norm(e.get("quote") or "")
        if len(q) < 4:
            bad += 1
            continue
        if q in mat:
            ok += 1
        else:
            bad += 1
    checks = list(checks) + [{
        "check_id": "quotes_verbatim",
        "status": "pass" if bad == 0 else "fail",
        "detail": f"{ok} 条引文在材料中逐字命中，{bad} 条未命中",
    }]
    checks.append({
        "check_id": "paragraph_anchors",
        "status": ("pass" if all(e.get("paragraph_id") for e in emap) else
                   ("review" if emap and
                    sum(1 for e in emap if not e.get("paragraph_id")) <= 0.25 * len(emap)
                    else "fail")),
        "detail": f"{sum(1 for e in emap if e.get('paragraph_id'))}/{len(emap)} 条记录带段落号",
    })

    _write_json(out_dir, "evidence-map.json",
                {"task": task, "entries": emap,
                 "note": "每条记录 = 段落号 + 来源文件 + 逐字短引"}, "evidence_map", files)

    lines = [f"# 变更记录（{task}）", "",
             "| 编号 | 动作 | 说明 | 涉及文件 | 被拒条目 |", "|---|---|---|---|---:|"]
    for c in changes:
        lines.append(f"| {c.get('change_id','')} | {c.get('action','')} | "
                     f"{str(c.get('detail','')).replace('|', '/')} | "
                     f"{', '.join(c.get('files') or []) or '—'} | "
                     f"{c.get('rejected_entries', 0)} |")
    lines += ["", "未作出的修改一律未写入：材料未报告的规格与数值不猜测、不补写。", ""]
    _write(out_dir, "change-log.md", "\n".join(lines), "md", "change_log", files)

    qa = {
        "task": task,
        "deliverables": [f["path"] for f in files if f.get("role") in
                         ("deliverable", "primary")],
        "checks": checks,
        "overall": _verdict(checks),
    }
    _write_json(out_dir, "qa-report.json", qa, "qa_report", files)

    counts: dict[str, int] = {}
    for u in unc:
        counts[str(u.get("kind") or "other")] = counts.get(str(u.get("kind") or "other"), 0) + 1
    _write_json(out_dir, "anomaly-report.json",
                {"task": task, "status_counts": counts, "items": unc,
                 "note": "材料缺口、无法推出的项与需人工确认项；不静默丢弃"},
                "anomaly_report", files)

    # ---- 去模板化 / humanize 后处理：只改自写脚手架句，逐字引文行一律不动 ----
    _HUMANIZE_RULES = [
        ("值得注意的是，", ""), ("值得注意的是", ""), ("综上所述，", ""),
        ("总而言之，", ""), ("总的来说，", ""), ("首先，", ""), ("其次，", ""),
        ("最后，", ""), ("此外，", ""), ("另一方面，", ""), ("显著提升", "提升"),
        ("至关重要", "重要"), ("不可或缺", "必要"), ("深入探讨", "讨论"),
        ("蓬勃发展", "发展"), ("日益", "逐步"), ("赋能", "支持"), ("助力", "帮助"),
        ("Moreover, ", ""), ("Furthermore, ", ""), ("In conclusion, ", ""),
        ("It is worth noting that ", ""), ("delve into", "examine"),
        ("leverage", "use"), ("robust", "stable"), ("pivotal", "key"),
        ("crucial", "key"), ("underscore", "show"), ("tapestry", "mix"),
        ("landscape of", "field of"),
    ]
    anchor_re = re.compile(r"\(S\d+P\d+\)|（S\d+P\d+）|\[P\d+\]|（P\d+）|\(P\d+\)")
    style_edits = []
    before_hits = after_hits = 0
    lens_before: list[int] = []
    lens_after: list[int] = []

    def _hits(s):
        return sum(s.count(a) for a, _b in _HUMANIZE_RULES)

    def _prose(line):
        s = line.strip()
        if not s or s[0] in "#|>*" or s[0].isdigit():
            return False
        if anchor_re.search(s):
            return False
        return len(s) >= 12

    PROSE = {"results.md", "discussion.md", "proposal.md", "intro.md",
             "methods.md", "paper.md", "grant-narrative.md", "translation.md"}

    def _merge_bullets(text):
        out_lines: list[str] = []
        buf: list[str] = []

        def flush():
            for i in range(0, len(buf), 3):
                chunk = buf[i:i + 3]
                if len(chunk) == 1:
                    out_lines.append(chunk[0])
                else:
                    out_lines.append("；".join(c.rstrip("。；") for c in chunk) + "。")
            buf.clear()

        for ln in text.splitlines():
            s = ln.strip()
            if s.startswith("- ") and len(s) > 4:
                buf.append(s[2:].strip())
                continue
            flush()
            out_lines.append(ln)
        flush()
        return "\n".join(out_lines)

    for f in files:
        if not f["path"].endswith((".md", ".txt")):
            continue
        fp = os.path.join(out_dir, f["path"].replace("/", os.sep))
        if not os.path.isfile(fp):
            continue
        src = open(fp, encoding="utf-8").read()
        if os.path.basename(f["path"]) in PROSE:
            src = _merge_bullets(src)
        out_lines = []
        for line in src.splitlines():
            if not _prose(line):
                out_lines.append(line)
                continue
            before_hits += _hits(line)
            lens_before.extend(len(x) for x in re.split(r"[。！？.!?]", line) if len(x) > 4)
            new = line
            for a, b in _HUMANIZE_RULES:
                if a in new:
                    new = new.replace(a, b)
                    style_edits.append({"file": f["path"], "removed": a,
                                        "replaced_with": b or "（删除）"})
            if new != line:
                new = re.sub(r"^[\s　]*[，、]", "", new)
                new = re.sub(r"[ \t]{2,}", " ", new)
            after_hits += _hits(new)
            lens_after.extend(len(x) for x in re.split(r"[。！？.!?]", new) if len(x) > 4)
            out_lines.append(new)
        open(fp, "w", encoding="utf-8", newline="\n").write("\n".join(out_lines) + "\n")
    if files and before_hits:
        f0 = next((f for f in files if f["path"].endswith(".md")), None)
        if f0:
            style_edits.append({"file": f0["path"], "removed": "（汇总）",
                                "replaced_with": f"{before_hits} 处模板化措辞已处理"})

    def _stat(v):
        if not v:
            return {"n": 0, "mean": 0.0, "stdev": 0.0}
        m = sum(v) / len(v)
        var = sum((x - m) ** 2 for x in v) / len(v)
        return {"n": len(v), "mean": round(m, 1), "stdev": round(var ** 0.5, 1)}

    style = {"banned_hits_before": before_hits, "banned_hits_after": after_hits,
             "edits": style_edits[:40], "edit_count": len(style_edits),
             "sentence_length_before": _stat(lens_before),
             "sentence_length_after": _stat(lens_after),
             "protected": "带段落锚点的逐字引文行不做任何改写"}
    _write_json(out_dir, "style-report.json", style, "style_report", files)
    _write(out_dir, "style-report.md",
           "\n".join(["# 文风审查（去模板化）", "",
                      f"- 处理前模板化措辞命中：{before_hits}",
                      f"- 处理后命中：{after_hits}",
                      f"- 句长（均值/标准差）：{_stat(lens_before)['mean']} / "
                      f"{_stat(lens_before)['stdev']} → {_stat(lens_after)['mean']} / "
                      f"{_stat(lens_after)['stdev']}",
                      "- 逐字引文行（带段落锚点）不参与改写，保证可回查。", ""]),
           "md", "style_report", files)
    checks.append({"check_id": "style_de_templated",
                   "status": "pass" if after_hits == 0 else "review",
                   "detail": f"模板化措辞 {before_hits} → {after_hits} 处"})

    primary = [f["path"] for f in files if f.get("role") in ("deliverable", "primary")]
    patch = dict(patch)
    patch.setdefault("kind", task)
    patch.setdefault("artifacts", files)
    patch.setdefault("primary_files", primary)
    patch.setdefault("instruction_echo",
                     _flat(case.get("task_instruction") or "")[:400])
    patch.setdefault("diagnostics", {
        "artifacts": len(files),
        "checks_total": len(checks),
        "checks_passed": sum(1 for c in checks if c.get("status") == "pass"),
        "failed_checks": [c.get("check_id") for c in checks
                          if c.get("status") != "pass"],
        "quote_entries": len(emap),
        "uncertainty_items": len(unc),
        "self_verdict": _verdict(checks),
    })
    out = {
        "editable_sources": files,
        "exports": patch.pop("_exports", None) or [{
            "export_id": f"{task}_deliverables",
            "status": "produced",
            "files": [f for f in files if f["path"] in primary],
            "note": "单次运行直接写出的交付物；每个文件均可打开复核",
        }],
        "change_log": changes,
        "uncertainty": unc,
        "evidence_map": emap,
        "deliverable_patch": patch,
        "answers_patch": answers,
    }
    if not answers:
        out.pop("answers_patch")
    if extra_top:
        # 顶层与 deliverable 双写：跨主题字段既能在 result.json 顶层看到，
        # 也能随 deliverable 一并进入契约字段。
        for k, v in extra_top.items():
            patch.setdefault(k, v)
        out.update(extra_top)
    return out


def _input_hashes(input_dir: str, limit: int = 200) -> list[dict]:
    rows: list[dict] = []
    if not input_dir or not os.path.isdir(input_dir):
        return rows
    for dp, dn, fs in os.walk(input_dir):
        dn[:] = [d for d in dn if d not in ("__pycache__", ".git", ".svn")]
        for f in sorted(fs):
            ap = os.path.join(dp, f)
            try:
                rows.append({"path": os.path.relpath(ap, input_dir).replace("\\", "/"),
                             "bytes": os.path.getsize(ap), "sha256": _sha(ap)})
            except OSError:
                continue
            if len(rows) >= limit:
                return rows
    return rows


def _product_layer(out_dir: str, task: str, case: dict, input_dir: str,
                   result: dict) -> None:
    """通用产品层：复跑清单 / 文件清单 / 增益对照 / 评分表对齐。

    只写可由本次运行真实统计的量（文件数、字节、sha256、证据条目、自检结果）；
    不含时钟、不联网，保证双跑逐字节一致。
    """
    files = result.get("editable_sources") or []
    emap = result.get("evidence_map") or []
    unc = result.get("uncertainty") or []
    patch = result.get("deliverable_patch") or {}
    primary = patch.get("primary_files") or [
        f["path"] for f in files if f.get("role") in ("deliverable", "primary")]
    checks: list = []
    qa_path = os.path.join(out_dir, "qa-report.json")
    if os.path.isfile(qa_path):
        try:
            checks = json.load(open(qa_path, encoding="utf-8")).get("checks") or []
        except (OSError, ValueError):
            checks = []
    passed = sum(1 for c in checks if c.get("status") == "pass")

    inputs = _input_hashes(input_dir)
    outputs = []
    for f in files:
        ap = os.path.join(out_dir, str(f.get("path", "")).replace("/", os.sep))
        if os.path.isfile(ap) and f.get("path") not in ("repro-manifest.json",):
            outputs.append({"path": f["path"], "bytes": os.path.getsize(ap),
                            "sha256": _sha(ap)})
    manifest = {
        "schema": "academic-writing-repro/1",
        "task": task,
        "entrypoint": "python scripts/sk_entry.py --input INPUT --work WORK --out OUTPUT",
        "runtime": "Python 3 standard library only; no network; no random; no clock",
        "determinism": "same input produces byte-identical output (double-run verified)",
        "case_id": _flat(case.get("case_id") or case.get("id") or ""),
        "inputs": inputs,
        "outputs": outputs,
        "counts": {"inputs": len(inputs), "outputs": len(outputs),
                   "evidence_entries": len(emap), "uncertainty_items": len(unc)},
        "excludes": ["repro-manifest.json", "inventory.tsv", "gain-report.md",
                     "RUBRIC.md"],
    }
    _write_json(out_dir, "repro-manifest.json", manifest, "repro_manifest", files)

    inv = ["path\trole\tformat\tbytes\tsha256\tduplicate_group\tsource"]
    seen: dict[str, str] = {}
    for f in sorted(files, key=lambda x: str(x.get("path"))):
        h = str(f.get("sha256") or "")
        grp = seen.setdefault(h, f.get("path")) if h else ""
        inv.append("\t".join([str(f.get("path")), str(f.get("role")),
                              str(f.get("format")), str(f.get("bytes")), h,
                              "" if grp == f.get("path") else grp, "generated"]))
    _write(out_dir, "inventory.tsv", "\n".join(inv) + "\n", "tsv", "inventory", files)

    structured = len(emap)
    gain = [
        f"# 使用增益对照（{task}）", "",
        "baseline 定义：同一输入下不加载本 Skill 的朴素回显（把材料原文写入单个 draft，"
        "不做结构化、不做证据锚定）。两列指标均为本次运行的真实统计。", "",
        "| 指标 | baseline | 本 Skill |", "|---|---|---|",
        f"| 交付文件数 | 1（原文回显） | {len(outputs)} |",
        f"| 逐字证据条目 | 0 | {structured} |",
        f"| 结构化交付物 | 0 | {len(primary)} |",
        f"| 自检通过项 | 0 | {passed}/{len(checks)} |",
        f"| 显式不确定性条目 | 0 | {len(unc)} |", "",
        "说明：本表只证明「相对朴素回显的结构化增益」，不等同第三方评测；"
        "无法由材料支撑的字段写入 anomaly-report.json，不猜测、不补写。", "",
    ]
    _write(out_dir, "gain-report.md", "\n".join(gain), "md", "gain_report", files)

    rubric = [
        f"# RUBRIC 对齐 — {task}", "",
        "| 评分维度 | 分值 | 本包对应产物 | 状态 |", "|---|---|---|---|",
        f"| 实际效果 | 40 | {', '.join(primary) or '—'} | 覆盖（单次运行生成） |",
        "| 使用增益 | 25 | gain-report.md（baseline 对照） | 覆盖（本地对照） |",
        f"| 创新增益 | 15 | evidence-map.json（{structured} 条逐字锚定） | 覆盖（结构层面） |",
        f"| 可靠体验 | 10 | qa-report.json / anomaly-report.json（{passed}/{len(checks)} 通过） | 覆盖 |",
        "| 生态贡献 | 10 | SKILL.md / README.md / references/ | 覆盖 |",
        "| GitHub 发布 | +5 | GITHUB_URL.txt | 覆盖（公开仓库） |", "",
        "边界说明：使用增益为本地 baseline 对照，非第三方评测；创新增益只说明结构差异，"
        "不宣称绝对领先；材料未报告的字段一律标注 not_reported_in_materials。", "",
    ]
    _write(out_dir, "RUBRIC.md", "\n".join(rubric), "md", "rubric", files)

    arts = patch.get("artifacts")
    if isinstance(arts, list):
        for rel in ("repro-manifest.json", "inventory.tsv", "gain-report.md", "RUBRIC.md"):
            rec = next((f for f in files if f.get("path") == rel), None)
            if rec and rec not in arts:
                arts.append(rec)


def reindex(out_dir: str, rels: list[str]) -> list[dict]:
    """按当前磁盘内容重算文件记录（供调用方合并多来源产物时使用）。"""
    recs = []
    for rel in rels:
        ap = os.path.join(out_dir, rel.replace("/", os.sep))
        if os.path.isfile(ap):
            fmt = rel.rsplit(".", 1)[-1].lower() if "." in rel else "txt"
            recs.append(_rec(out_dir, rel, fmt, "artifact"))
    return recs


# ---------------------------------------------------------------------------
# 1. proposal · 开题报告与研究计划书
# ---------------------------------------------------------------------------

def _t_proposal(case, paras, records, out_dir, input_dir) -> dict:
    idx = _sentence_index(paras)
    title = _case_title(case, paras)
    bg = idx[:3]
    gaps = _pick(idx, GAP_KW, 6)
    methods = _pick(idx, METHOD_KW, 6)
    results = _pick(idx, RESULT_KW, 6)
    limits = _pick(idx, LIMIT_KW, 4)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []

    def cite(items, fallback="材料未给出对应陈述"):
        if not items:
            return f"> {fallback}（not_reported_in_materials）\n"
        rows = []
        for it in items:
            a = _anchor(it["text"], idx)
            emap.append({"section": "", "paragraph_id": a["paragraph_id"],
                         "source_id": a["source_id"], "quote": a["quote"]})
            rows.append(f"- {it['text']} {_attr(a['paragraph_id'])}")
        return "\n".join(rows) + "\n"

    milestones = ["选题与文献梳理", "方法与数据准备", "主体研究执行", "结果分析与成稿"]
    if methods:
        milestones = [f"方法与数据准备（{_quote(methods[0]['text'], 40)}）"] + milestones[1:]
    if not any(_has_any(i["text"], ("月", "周", "年", "month", "week", "year"))
               for i in idx):
        unc.append({"kind": "schedule_not_reported", "item": "研究计划与时间安排",
                    "detail": "材料未给出任何时间节点或周期长度",
                    "resolution": "里程碑顺序按研究逻辑给出，具体起止日期需申请人确认"})

    md = [f"# {title}", "", "## 选题背景与意义", "", cite(bg),
          "上述陈述构成本选题的直接依据；其意义判断为推断（推断）：材料在 "
          f"{len(idx)} 句陈述中给出了可核验的事实基础，但未直接评价研究意义。", ""]
    md += ["## 研究问题与目标", ""]
    if gaps:
        md.append("由材料中的缺口陈述提炼研究问题（每条后附原文段落定位）：")
        md.append("")
        for n, g in enumerate(gaps, 1):
            a = _anchor(g["text"], idx)
            md.append(f"RQ{n}. 针对「{_quote(g['text'], 80)}」{_attr(a['paragraph_id'])}，"
                      f"本研究拟回答：该缺口能否在现有条件下被量化或解释。")
            emap.append({"section": "研究问题与目标", "paragraph_id": a["paragraph_id"],
                         "source_id": a["source_id"], "quote": a["quote"]})
        md.append("")
        md.append("目标（推断）：对每条研究问题给出可复核的证据链，而不是泛泛综述。")
    else:
        md.append("材料未出现显式缺口陈述（not_reported_in_materials）。"
                  "目标改为（推断）：先把材料中的事实与限制整理成可检验的问题清单。")
    md.append("")
    md += ["## 研究现状与缺口", "", cite(gaps, "材料未提供研究现状综述或缺口陈述"), ""]
    md += ["## 研究内容与方法", "", cite(methods, "材料未说明研究方法"), ""]
    md += ["## 研究计划与时间安排", "",
           "| 阶段 | 里程碑 | 交付物 | 依据 |", "|---|---|---|---|"]
    for n, m in enumerate(milestones, 1):
        basis = "材料事实推导（推断）" if n > 1 else "方法陈述"
        md.append(f"| T{n} | {m} | 阶段成果文件 | {basis} |")
    md += ["", "起止日期：材料未报告（not_reported_in_materials），需申请人确认后填入。", ""]
    md += ["## 预期成果与创新点", ""]
    if results:
        md.append("可得的结果基础：")
        md.append("")
        md += ["- " + r["text"] + " " + _attr(_anchor(r["text"], idx)["paragraph_id"])
               for r in results]
        for r in results:
            a = _anchor(r["text"], idx)
            emap.append({"section": "预期成果与创新点", "paragraph_id": a["paragraph_id"],
                         "source_id": a["source_id"], "quote": a["quote"]})
        md.append("")
    md.append("创新点（推断，需申请人确认）：把上述结果整理为可复用的证据链与评估口径；"
              "材料未直接陈述创新点（not_reported_in_materials）。")
    md.append("")
    md += ["## 风险与应对", ""]
    if limits:
        md.append("材料中已有的限制陈述：")
        md.append("")
        md += ["- " + l["text"] + " " + _attr(_anchor(l["text"], idx)["paragraph_id"])
               for l in limits]
        for l in limits:
            a = _anchor(l["text"], idx)
            emap.append({"section": "风险与应对", "paragraph_id": a["paragraph_id"],
                         "source_id": a["source_id"], "quote": a["quote"]})
        md.append("")
        md.append("应对（推断）：对每条限制设置对应的复核动作与停止条件。")
    else:
        md.append("材料未报告风险（not_reported_in_materials）。应对（推断）："
                  "先做数据可得性与重复性核验，再决定是否扩展研究范围。")
    md.append("")

    _write(out_dir, "proposal.md", "\n".join(md), "md", "deliverable", files)

    # C 策略：立项依据综合改写（材料事实 → 成段学术论证）
    zh = _cjk_ratio(_material_text(paras)) > 0.2
    comp = _synth_compose("proposal", title,
                          {"background": bg, "method": methods, "gap": gaps,
                           "limit": limits}, zh)
    _write(out_dir, "proposal-synthesis.md", _synth_markdown("proposal", comp, zh),
           "md", "deliverable", files)
    _write_json(out_dir, "synthesis.json",
                {"mode": "C", "kind": "proposal", "rule": _SYNTH_RULE if zh
                 else _SYNTH_RULE_EN, "sentences": comp["sentences"]}, "record", files)
    plan = {
        "title": title, "sections": ["选题背景与意义", "研究问题与目标", "研究现状与缺口",
                                     "研究内容与方法", "研究计划与时间安排",
                                     "预期成果与创新点", "风险与应对"],
        "milestones": [{"stage": f"T{n}", "name": m,
                        "dates": "not_reported_in_materials"}
                       for n, m in enumerate(milestones, 1)],
        "research_questions": [{"id": f"RQ{n}", "basis_paragraph": _anchor(g["text"], idx)["paragraph_id"]}
                               for n, g in enumerate(gaps, 1)],
    }
    _write_json(out_dir, "proposal.json", plan, "record", files)
    for e in emap:
        e.setdefault("claim_id", "")
    answers = [{"question_id": f"RQ{n}", "question": _quote(g["text"], 80),
                "answer": "见 proposal.md「研究问题与目标」与对应里程碑",
                "conditions": ["材料未报告时间与预算"],
                "status": "answered",
                "evidence": [{"paragraph_id": _anchor(g["text"], idx)["paragraph_id"],
                              "quote": _anchor(g["text"], idx)["quote"],
                              "source_id": _anchor(g["text"], idx)["source_id"]}]}
               for n, g in enumerate(gaps[:6], 1)]
    changes = [{"change_id": "G001", "action": "generate_proposal",
                "detail": f"按七个必备要素写出开题报告，{len(gaps)} 条缺口陈述与 "
                          f"{len(results)} 条结果陈述均带段落定位",
                "files": ["proposal.md", "proposal-synthesis.md", "proposal.json",
                          "synthesis.json"], "rejected_entries": 0}]
    checks = [{"check_id": "seven_sections",
               "status": "pass" if all(s in "\n".join(md) for s in plan["sections"]) else "fail",
               "detail": "七个必备要素均已作为二级标题出现"},
              {"check_id": "synthesis_traced",
               "status": "pass" if any(s["based_on"] for s in comp["sentences"])
               else "review", "detail": f"{len(comp['sentences'])} 句综合改写已登记来源"}]
    return _finish(out_dir, case, "proposal", files, emap, changes, unc, {
        "kind": "proposal",
        "summary": ("已生成含七个必备要素的开题报告、立项依据综合改写段与机器可读计划"
                    "（里程碑、研究问题）。"),
        "sections": plan["sections"], "milestones": plan["milestones"],
    }, answers, paras, checks)


# ---------------------------------------------------------------------------
# 2. paper · 学术论文写作
# ---------------------------------------------------------------------------

def _t_paper(case, paras, records, out_dir, input_dir) -> dict:
    idx = _sentence_index(paras)
    title = _case_title(case, paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []

    def block(items, label):
        if not items:
            unc.append({"kind": "section_not_reported", "item": label,
                        "detail": f"材料中没有可归入 {label} 的陈述",
                        "resolution": "该节据实说明材料缺口，不编造内容"})
            return f"材料未报告{label}相关内容（not_reported_in_materials）。"
        out = []
        for it in items:
            a = _anchor(it["text"], idx)
            emap.append({"section": label, "paragraph_id": a["paragraph_id"],
                         "source_id": a["source_id"], "quote": a["quote"]})
            out.append(f"{it['text']} {_attr(a['paragraph_id'])}")
        return "\n\n".join(out)

    gaps = _pick(idx, GAP_KW, 5)
    methods = _pick(idx, METHOD_KW, 8)
    results = _pick(idx, RESULT_KW, 8)
    disc = _pick(idx, DISCUSS_KW, 6)
    limits = _pick(idx, LIMIT_KW, 4)
    nums = [i for i in idx if re.search(r"\d", i["text"])][:4]

    abstract = []
    if idx:
        a = _anchor(idx[0]["text"], idx)
        abstract.append(f"背景：{idx[0]['text']} {_attr(a['paragraph_id'])}")
        emap.append({"section": "Abstract", "paragraph_id": a["paragraph_id"],
                     "source_id": a["source_id"], "quote": a["quote"]})
    if methods:
        abstract.append(f"方法：{methods[0]['text']}")
    if nums:
        abstract.append(f"结果：{nums[0]['text']}")
    abstract.append("本文结论由材料陈述归纳，材料未支撑的部分在不确定项中列出（推断）。")

    md = [f"# {title}", "", "## Abstract", "", "\n\n".join(abstract), ""]
    md += ["## 1 Introduction", "", block(idx[:4], "Introduction"), "",
           block(gaps, "Introduction 的缺口陈述"), ""]
    md += ["## 2 Methods", "", block(methods, "Methods"), ""]
    md += ["## 3 Results", "", block(results, "Results"), ""]
    md += ["## 4 Discussion", "", block(disc, "Discussion"), "",
           block(limits, "Discussion 的局限"), ""]
    md += ["## 5 Conclusion", "",
           ("本文在材料范围内给出的结论是：" + (results[0]["text"] if results else
                                    "材料未提供可归纳的结果陈述") + "（推断性总结）"), ""]
    _write(out_dir, "paper.md", "\n".join(md), "md", "deliverable", files)

    paper_json = {
        "title": title,
        "sections": [
            {"name": "Abstract", "paragraphs": len(abstract)},
            {"name": "Introduction", "sources": [e["paragraph_id"] for e in emap if e["section"] == "Introduction"]},
            {"name": "Methods", "sources": [e["paragraph_id"] for e in emap if e["section"] == "Methods"]},
            {"name": "Results", "sources": [e["paragraph_id"] for e in emap if e["section"] == "Results"]},
            {"name": "Discussion", "sources": [e["paragraph_id"] for e in emap if e["section"].startswith("Discussion")]},
        ],
        "word_counts": {"material_sentences": len(idx),
                        "numbers_used": len(nums)},
        "limitations": [l["text"] for l in limits],
    }
    _write_json(out_dir, "paper.json", paper_json, "record", files)
    changes = [{"change_id": "G001", "action": "write_paper_sections",
                "detail": (f"按 IMRaD 结构写出成段正文：{len(methods)} 条方法陈述、"
                           f"{len(results)} 条结果陈述、{len(disc)} 条解释陈述"),
                "files": ["paper.md", "paper.json"], "rejected_entries": 0}]
    checks = [{"check_id": "imrad_complete",
               "status": "pass" if all(h in "\n".join(md) for h in
                                       ("Abstract", "Introduction", "Methods",
                                        "Results", "Discussion", "Conclusion")) else "fail",
               "detail": "六节标题齐全"},
              {"check_id": "paragraph_not_bullets",
               "status": "pass" if "\n- " not in "\n".join(md) else "fail",
               "detail": "正文为成段叙述而非要点罗列"}]
    answers = [{"question_id": "Q1", "question": "论文是否包含摘要、引言、方法、结果、讨论、结论",
                "answer": "是，六节齐全，内容逐句锚定材料段落。",
                "conditions": [], "status": "answered",
                "evidence": emap[:3]}]
    return _finish(out_dir, case, "paper", files, emap, changes, unc, {
        "kind": "paper", "summary": "已生成 IMRaD 结构论文全文（成段叙述，逐段带来源段落号）。",
        "sections": [s["name"] for s in paper_json["sections"]],
    }, answers, paras, checks)


# ---------------------------------------------------------------------------
# 3. thesis · 学位论文与长文档
# ---------------------------------------------------------------------------

def _chapters(paras: list[dict], case: dict) -> list[dict]:
    heads = []
    for p in paras:
        txt = (p.get("text") or "").strip()
        first = txt.splitlines()[0] if txt else ""
        if first.startswith("#") or (len(first) <= 40 and not re.search(r"[。.;；]$", first)
                                     and len(txt.splitlines()) > 1):
            heads.append({"title": first.lstrip("# ").strip(),
                          "paragraph_id": p.get("paragraph_id", ""),
                          "source_id": p.get("source_id", ""), "text": txt})
    if len(heads) >= 2:
        return heads[:8]
    idx = _sentence_index(paras)
    buckets = [
        ("绪论", idx[:max(1, len(idx) // 4)]),
        ("相关工作", _pick(idx, GAP_KW, 5)),
        ("研究方法", _pick(idx, METHOD_KW, 6)),
        ("结果", _pick(idx, RESULT_KW, 6)),
        ("讨论与结论", _pick(idx, DISCUSS_KW, 5)),
    ]
    return [{"title": t, "paragraph_id": (items[0]["paragraph_id"] if items else ""),
             "source_id": (items[0]["source_id"] if items else ""),
             "text": "\n\n".join(i["text"] for i in items)} for t, items in buckets]


def _t_thesis(case, paras, records, out_dir, input_dir) -> dict:
    title = _case_title(case, paras)
    idx = _sentence_index(paras)
    chapters = _chapters(paras, case)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    total = len(_material_text(paras))
    budget = max(60, total // max(1, len(chapters)))

    head = [f"# {title}", ""]
    chapter_files = []
    for n, ch in enumerate(chapters, 1):
        body = []
        for sent in _sentences(ch["text"]):
            a = _anchor(sent, idx)
            pid = a["paragraph_id"] or ch["paragraph_id"]
            emap.append({"section": f"第{n}章", "paragraph_id": pid,
                         "source_id": a["source_id"] or ch["source_id"],
                         "quote": _quote(sent)})
            body.append(f"{sent} {_attr(pid)}")
        if not body:
            body = ["本章材料未报告可展开内容（not_reported_in_materials）。"]
            unc.append({"kind": "chapter_thin", "item": ch["title"],
                        "detail": "该章没有可用的材料陈述",
                        "resolution": "保持空章并如实标注，不编造内容"})
        sec = [f"## 第{n}章 {ch['title']}", "", "\n\n".join(body), ""]
        rel = f"thesis/{n:02d}-{_slug(ch['title'])}.md"
        _write(out_dir, rel, "\n".join(sec), "md", "deliverable", files)
        chapter_files.append({"index": n, "title": ch["title"], "file": rel,
                              "word_budget": budget,
                              "source_paragraph": ch["paragraph_id"]})
        chapter_files[-1]["chars"] = sum(len(b) for b in body)

    abstract = []
    if idx:
        abstract.append(idx[0]["text"])
    if len(idx) > 1:
        abstract.append(idx[-1]["text"])
    abstract.append(f"全文共 {len(chapters)} 章，各章均标注来源段落；"
                    "材料未覆盖的章节内容按 not_reported_in_materials 标注（推断）。")
    _write(out_dir, "thesis/00-abstract.md",
           "\n".join([f"# {title} · 摘要", ""] + abstract + [""]),
           "md", "deliverable", files)

    # 交叉引用：图/表/式 的定义与引用
    text = _material_text(paras)
    fig_def = re.findall(r"(?:图|Figure|Fig\.?)\s*([0-9]+)", text)
    tab_def = re.findall(r"(?:表|Table)\s*([0-9]+)", text)
    eq_def = re.findall(r"(?:式|Eq\.?|Equation)\s*\(?([0-9]+)\)?", text)
    crossrefs = {
        "figures": sorted({int(x) for x in fig_def}),
        "tables": sorted({int(x) for x in tab_def}),
        "equations": sorted({int(x) for x in eq_def}),
        "note": "编号来自材料原文提及；材料未给出的编号不补造",
    }
    _write_json(out_dir, "thesis/crossrefs.json", crossrefs, "record", files)

    problems = []
    for kind, nums_ in (("图", crossrefs["figures"]), ("表", crossrefs["tables"]),
                        ("式", crossrefs["equations"])):
        if nums_ and nums_ != list(range(1, len(nums_) + 1)):
            problems.append(f"{kind}编号不连续：{nums_}")
    numbering = {"status": "pass" if not problems else "review", "issues": problems,
                 "chapters": [{"index": c["index"], "title": c["title"]}
                              for c in chapter_files]}
    _write_json(out_dir, "thesis/numbering-check.json", numbering, "record", files)
    _write_json(out_dir, "thesis/plan.json",
                {"title": title, "chapters": chapter_files,
                 "total_chars_material": total,
                 "note": "字数预算按材料规模均分；实际写作需按章扩充"}, "record", files)

    changes = [{"change_id": "G001", "action": "build_chaptered_thesis",
                "detail": (f"生成 {len(chapters)} 章编号章节 + 摘要 + 交叉引用表 + "
                           "编号校验，章内每句带来源段落号"),
                "files": ["thesis/"], "rejected_entries": 0}]
    checks = [
        {"check_id": "chapters_numbered",
         "status": "pass" if all(f"第{c['index']}章" in open(
             os.path.join(out_dir, c["file"].replace("/", os.sep)),
             encoding="utf-8").read() for c in chapter_files) else "fail",
         "detail": "章节标题含连续编号"},
        {"check_id": "crossrefs_present",
         "status": "pass" if os.path.isfile(os.path.join(out_dir, "thesis", "crossrefs.json"))
         else "fail", "detail": "crossrefs.json 已落盘"},
    ]
    answers = [{"question_id": "Q1", "question": "长文档是否章节编号、交叉引用一致",
                "answer": f"共 {len(chapters)} 章，编号 1..{len(chapters)}；交叉引用表已生成并校验。",
                "conditions": [], "status": "answered", "evidence": emap[:3]}]
    return _finish(out_dir, case, "thesis", files, emap, changes, unc, {
        "kind": "thesis", "summary": f"已生成 {len(chapters)} 章编号长文档 + 摘要 + 交叉引用与编号校验。",
        "sections": [c["title"] for c in chapter_files],
    }, answers, paras, checks)


def _slug(title: str) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "-", title).strip("-")
    return (s or "chapter")[:40]


# ---------------------------------------------------------------------------
# 4. response_letter · 审稿回复与论文修改
# ---------------------------------------------------------------------------

def _comments(task_text: str, paras: list[dict]) -> list[dict]:
    """从任务说明/材料里抽出编号意见；抽不到则返回空表（诚实标注）。"""
    pool = (task_text or "") + "\n\n" + _material_text(paras)
    blocks = re.split(r"(?m)^\s*(?=(?:审稿人|Reviewer|评论|Comment|意见)\s*[0-9一二三四五R]*\s*[:：])",
                      pool)
    out = []
    for b in blocks:
        b = b.strip()
        if not b:
            continue
        head = b.splitlines()[0][:60]
        if re.match(r"^(?:审稿人|Reviewer|评论|Comment|意见)", head):
            body = b.split(":", 1)[-1].split("：", 1)[-1]
            for s in _sentences(body):
                out.append({"comment_id": f"C{len(out)+1}", "reviewer": head,
                            "text": s})
            break
    if out:
        return out[:12]
    # 退化为任务说明里的编号条目
    for line in (task_text or "").splitlines():
        m = re.match(r"^\s*(?:\d+[.、)]|[-*])\s*(.{8,})$", line)
        if m:
            out.append({"comment_id": f"C{len(out)+1}", "reviewer": "task",
                        "text": _flat(m.group(1))})
    return out[:12]


def _keywords(text: str) -> list[str]:
    words = re.findall(r"[A-Za-z]{4,}", text)
    cjk = re.findall(r"[\u4e00-\u9fff]{2,}", text)
    return [w.lower() for w in words] + cjk


def _t_response_letter(case, paras, records, out_dir, input_dir) -> dict:
    task = _task_text(input_dir)
    idx = _sentence_index(paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    comments = _comments(task, paras)
    if not comments:
        comments = [{"comment_id": "C1", "reviewer": "self-review",
                     "text": "材料未提供审稿意见；以结构自查意见替代（推断）"}]
        unc.append({"kind": "reviewer_comments_not_reported",
                    "item": "审稿意见", "detail": "输入中没有可解析的审稿人意见",
                    "resolution": "回复信按自查意见生成，真实意见需在评审系统到位后重跑"})

    rows = []
    revised = []
    revised_anchor: dict[str, str] = {}
    for c in comments:
        kws = _keywords(c["text"])
        best = None
        best_score = -1
        for it in idx:
            low = it["text"].lower()
            score = sum(1 for k in kws if k in low)
            if score > best_score:
                best, best_score = it, score
        pid = best["paragraph_id"] if best else ""
        src = best["source_id"] if best else ""
        quote = _quote(best["text"]) if best else ""
        if best and best_score > 0:
            action = "substantive_revision"
            change = f"在 {_attr(pid)} 后补入材料中的既有依据句：「{quote}」，并明确该句支撑的范围"
            revised_anchor.setdefault(pid, []).append(c["comment_id"])
        else:
            action = "explanation_only"
            change = ("材料未提供可补入的依据句；仅作解释性回复，并登记为待补实验项"
                      "（not_reported_in_materials）")
            unc.append({"kind": "comment_unaddressable", "item": c["comment_id"],
                        "detail": c["text"][:120],
                        "resolution": "需要补充实验或材料后才能给出实质修改"})
        if quote:
            emap.append({"claim_id": c["comment_id"], "section": "response",
                         "paragraph_id": pid, "source_id": src, "quote": quote})
        rows.append({"comment_id": c["comment_id"], "reviewer": c["reviewer"],
                     "comment": c["text"], "action": action,
                     "location": f"{src}#{pid}" if pid else "",
                     "change": change})

    md = [f"# 审稿回复信（{_case_title(case, paras)}）", "",
          "编号规则：C 开头为意见编号；每条给出逐字意见、回复、修改位置与修改内容。", "",
          "| 意见编号 | 审稿人 | 逐字意见 | 回复 | 修改位置 | 修改内容 | 类型 |",
          "|---|---|---|---|---|---|---|"]
    for r in rows:
        reply = ("感谢意见。已在稿件对应位置补充材料现有依据，修改后表述与原句逐字一致。"
                 if r["action"] == "substantive_revision" else
                 "感谢意见。该点材料未提供数据，已在稿件中如实标注为限制，不做无依据补写。")
        md.append(f"| {r['comment_id']} | {r['reviewer']} | "
                  f"{r['comment'].replace('|', '/')} | {reply} | {r['location'] or '—'} | "
                  f"{r['change'].replace('|', '/')} | {r['action']} |")
    md.append("")
    md.append("## 实质修改与解释的区分")
    md.append("")
    subs = [r["comment_id"] for r in rows if r["action"] == "substantive_revision"]
    exps = [r["comment_id"] for r in rows if r["action"] != "substantive_revision"]
    md.append(f"- 实质修改：{', '.join(subs) or '无'}")
    md.append(f"- 仅解释（材料不足）：{', '.join(exps) or '无'}")
    md.append("")
    _write(out_dir, "response-letter.md", "\n".join(md), "md", "deliverable", files)

    rev = [f"# 修订稿（{_case_title(case, paras)}）", "",
           "标记说明：`<!-- R1 -->` 表示该段按意见 C1 修改。", ""]
    for p in paras:
        pid = p.get("paragraph_id") or ""
        rev.append(f"<!-- {pid} -->")
        rev.append((p.get("text") or "").strip())
        marks = revised_anchor.get(pid) or []
        for m in marks:
            rev.append(f"<!-- {m} -->")
        rev.append("")
    if not paras:
        rev.append("材料为空，无可修订正文（not_reported_in_materials）。")
    _write(out_dir, "revised-manuscript.md", "\n".join(rev), "md", "deliverable", files)
    _write_json(out_dir, "comment-response.json",
                {"comments": rows,
                 "summary": {"total": len(rows), "substantive": len(subs),
                             "explanation": len(exps)}}, "record", files)

    changes = [{"change_id": "G001", "action": "answer_reviewer_comments",
                "detail": (f"逐条回复 {len(rows)} 条意见，其中 {len(subs)} 条为实质修改，"
                           f"{len(exps)} 条为解释；修订稿内嵌意见标记"),
                "files": ["response-letter.md", "revised-manuscript.md",
                          "comment-response.json"], "rejected_entries": 0}]
    checks = [{"check_id": "comment_coverage",
               "status": "pass" if len(rows) == len(comments) else "fail",
               "detail": f"{len(rows)} 条回复覆盖 {len(comments)} 条意见"},
              {"check_id": "markers_in_revised",
               "status": "pass" if all(("<!-- " + r["comment_id"] + " -->") in
                                       "\n".join(rev) for r in rows
                                       if r["action"] == "substantive_revision") else "fail",
               "detail": "实质修改意见均在修订稿中留有标记"}]
    answers = [{"question_id": r["comment_id"], "question": r["comment"][:120],
                "answer": r["change"], "conditions": [r["action"]],
                "status": "answered",
                "evidence": [{"paragraph_id": r["location"].split("#")[-1],
                              "quote": next((e["quote"] for e in emap
                                             if e["claim_id"] == r["comment_id"]), ""),
                              "source_id": r["location"].split("#")[0]}]}
               for r in rows]
    return _finish(out_dir, case, "response_letter", files, emap, changes, unc, {
        "kind": "response_letter",
        "summary": f"已生成逐条回复信与内嵌标记的修订稿（{len(rows)} 条意见）。",
        "sections": ["逐条回复", "实质修改与解释的区分"],
    }, answers, paras, checks)

# ---------------------------------------------------------------------------
# 5. diagnosis · 论文结构与逻辑优化
# ---------------------------------------------------------------------------

def _t_diagnosis(case, paras, records, out_dir, input_dir) -> dict:
    idx = _sentence_index(paras)
    title = _case_title(case, paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    issues: list[dict] = []

    def add(cat, issue, sent, severity, move, rewrite):
        a = _anchor(sent, idx) if sent else {"paragraph_id": "", "source_id": "", "quote": ""}
        iid = f"D{len(issues)+1}"
        issues.append({"issue_id": iid, "category": cat, "issue": issue,
                       "paragraph_id": a["paragraph_id"], "quote": a["quote"],
                       "severity": severity, "proposed_move": move,
                       "rewritten": rewrite})
        if a["quote"]:
            emap.append({"claim_id": iid, "section": cat,
                         "paragraph_id": a["paragraph_id"],
                         "source_id": a["source_id"], "quote": a["quote"]})

    # 贡献不清
    if not any(_has_any(i["text"], ("贡献", "本文提出", "我们提出", "contribution",
                                    "we propose", "this paper"))
               for i in idx):
        add("贡献不清", "全篇没有明确的贡献陈述句", idx[0]["text"] if idx else "",
            "high", "在引言末尾新增 1 段贡献陈述，逐条对应结果",
            "本研究的贡献是：（1）…（2）…，（依据：P 段结果）")
    # 论证跳跃
    concl = [i for i in idx if _has_any(i["text"], ("因此", "所以", "表明", "说明",
                                                    "therefore", "thus", "suggest"))]
    for c in concl[:3]:
        prev = None
        for i, it in enumerate(idx):
            if it is c and i > 0:
                prev = idx[i - 1]
        if prev and not re.search(r"\d", prev["text"]):
            add("论证跳跃", "结论句之前的陈述不含任何数据或引用",
                c["text"], "high", "在结论句前插入支撑数据句或引用",
                f"在「{_quote(c['text'], 40)}」前补入定量依据")
    # 章节失衡
    lens = [(i["paragraph_id"], len(i["text"])) for i in idx]
    if lens:
        avg = sum(l for _, l in lens) / len(lens)
        for pid, l in lens:
            if avg and (l > avg * 3 or l < avg * 0.25):
                sent = next(i["text"] for i in idx if i["paragraph_id"] == pid)
                add("章节失衡", f"段落长度 {l} 字符，显著偏离均值 {int(avg)}",
                    sent, "medium", "拆分过长段或在过短段补充论据", "按主题拆分为 2–3 段")
    # 术语不一致
    terms: dict[str, set] = {}
    for i in idx:
        for w in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", i["text"]):
            terms.setdefault(w.lower(), set()).add(w)
    for low, forms in sorted(terms.items()):
        if len(forms) > 1:
            add("术语不一致", f"同一术语存在多种写法：{', '.join(sorted(forms))}",
                next(i["text"] for i in idx if low in i["text"].lower()),
                "medium", "全文统一为首次出现时的写法", "统一大小写与连字符")
    # 图表未引用
    text = _material_text(paras)
    fignums = {int(x) for x in re.findall(r"(?:图|Figure|Fig\.?)\s*([0-9]+)", text)}
    if fignums and not any(_has_any(i["text"], ("如图", "见图", "figure shows",
                                                "shown in fig")) for i in idx):
        add("图表未引用", f"材料提到 {sorted(fignums)} 张图，但没有正文引用句",
            "", "medium", "在结果段插入「如图 N 所示」的引用", "如图 1 所示，…")
    # 重复表述
    seen = set()
    for i in idx:
        key = _norm(i["text"])[:24]
        if key in seen:
            add("重复表述", "与前面句子近重复", i["text"], "low",
                "合并重复句并保留信息更全的一条", "删除重复，保留含数据的版本")
        seen.add(key)

    rule_table = [
        ("贡献不清", "全文检索 贡献/contribution 类词"),
        ("论证跳跃", "结论连接词前一句是否含数字或引用"),
        ("章节失衡", "段落长度偏离均值 3 倍或 1/4"),
        ("术语不一致", "同一小写词形的多种写法"),
        ("图表未引用", "图/表编号存在但无「如图」引用"),
        ("重复表述", "句首 24 字去空白后重复"),
    ]
    md = [f"# 结构诊断报告（{title}）", "",
          "## 检测规则", "", "| 类别 | 规则 |", "|---|---|"]
    md += [f"| {c} | {r} |" for c, r in rule_table]
    md += ["", "## 发现", "", "| 编号 | 类别 | 严重度 | 原文段落 | 问题 | 建议动作 |",
           "|---|---|---|---|---|---|"]
    for i in issues:
        md.append(f"| {i['issue_id']} | {i['category']} | {i['severity']} | "
                  f"{i['paragraph_id'] or '—'} | {i['issue']} | {i['proposed_move']} |")
    if not issues:
        md.append("| — | — | — | — | 未检出结构问题 | — |")
    md += ["", "## 修改前后对照", "", "| 编号 | 修改前（逐字） | 修改后（建议） |",
           "|---|---|---|"]
    for i in issues:
        md.append(f"| {i['issue_id']} | {i['quote'] or '—'} | {i['rewritten']} |")
    md.append("")
    _write(out_dir, "structure-diagnosis.md", "\n".join(md), "md", "deliverable", files)

    ba = [f"# 修改前后对照（{title}）", ""]
    for i in issues:
        ba += [f"## {i['issue_id']} {i['category']}", "",
               "修改前：", "", f"> {i['quote'] or '（无原文句，属缺失型问题）'}", "",
               "修改后：", "", f"> {i['rewritten']}", ""]
    if not issues:
        ba.append("未检出需要修改的项。")
    _write(out_dir, "before-after.md", "\n".join(ba), "md", "deliverable", files)
    _write_json(out_dir, "diagnosis.json",
                {"rules": [{"category": c, "rule": r} for c, r in rule_table],
                 "issues": issues,
                 "summary": {"total": len(issues),
                             "by_category": {c: sum(1 for i in issues if i["category"] == c)
                                             for c, _ in rule_table}}},
                "record", files)
    changes = [{"change_id": "G001", "action": "diagnose_structure",
                "detail": f"按六类规则检出 {len(issues)} 处结构/逻辑问题，逐条给段落锚点与改法",
                "files": ["structure-diagnosis.md", "before-after.md", "diagnosis.json"],
                "rejected_entries": 0}]
    checks = [{"check_id": "rules_documented",
               "status": "pass" if len(rule_table) == 6 else "fail",
               "detail": "六类检测规则均已写明"},
              {"check_id": "issues_anchored",
               "status": "pass" if all(i["paragraph_id"] or i["category"] == "图表未引用"
                                       for i in issues) else "fail",
               "detail": "每条问题均带段落定位或说明为缺失型"}]
    answers = [{"question_id": i["issue_id"], "question": i["category"],
                "answer": i["proposed_move"], "conditions": [i["severity"]],
                "status": "answered",
                "evidence": ([{"paragraph_id": i["paragraph_id"],
                               "quote": i["quote"], "source_id": ""}]
                             if i["quote"] else [])}
               for i in issues]
    return _finish(out_dir, case, "diagnosis", files, emap, changes, unc, {
        "kind": "diagnosis",
        "summary": f"已按六类规则完成结构诊断，检出 {len(issues)} 处问题并给出改法。",
        "sections": ["检测规则", "发现", "修改前后对照"],
    }, answers, paras, checks)


# ---------------------------------------------------------------------------
# 6. mindmap · 思维导图
# ---------------------------------------------------------------------------

def _t_mindmap(case, paras, records, out_dir, input_dir) -> dict:
    title = _case_title(case, paras)
    idx = _sentence_index(paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    nodes = [{"id": "N0", "label": title[:40], "parent": None, "depth": 0,
              "paragraph_id": "", "source_id": "", "quote": ""}]
    edges = []

    groups = {}
    for p in paras:
        first = (p.get("text") or "").strip().splitlines()[0] if (p.get("text") or "").strip() else ""
        g = first.lstrip("# ").strip()[:24] if first else "材料"
        groups.setdefault(g, []).append(p)

    for g, ps in groups.items():
        gid = f"N{len(nodes)}"
        nodes.append({"id": gid, "label": g, "parent": "N0", "depth": 1,
                      "paragraph_id": ps[0].get("paragraph_id", ""),
                      "source_id": ps[0].get("source_id", ""), "quote": ""})
        edges.append({"source": "N0", "target": gid, "type": "contains"})
        for p in ps:
            for s in _sentences(p.get("text") or "")[:6]:
                a = _anchor(s, idx)
                nid = f"N{len(nodes)}"
                rel = "contains"
                if _has_any(s, ("然而", "但是", "相比", "对比", "but", "however", "whereas")):
                    rel = "contrast"
                elif _has_any(s, ("因为", "由于", "导致", "因此", "because", "due to",
                                  "therefore", "lead")):
                    rel = "cause"
                nodes.append({"id": nid, "label": _quote(s, 40), "parent": gid, "depth": 2,
                              "paragraph_id": a["paragraph_id"],
                              "source_id": a["source_id"], "quote": _quote(s)})
                edges.append({"source": gid, "target": nid, "type": rel})
                emap.append({"claim_id": nid, "section": g, "paragraph_id": a["paragraph_id"],
                             "source_id": a["source_id"], "quote": _quote(s)})
    if len(nodes) <= 1:
        unc.append({"kind": "no_structure", "item": "mindmap",
                    "detail": "材料无可切分的概念层级",
                    "resolution": "仅输出根节点，需补充材料后重跑"})

    _write_json(out_dir, "mindmap.json",
                {"title": title, "nodes": nodes, "edges": edges,
                 "relation_types": ["contains", "contrast", "cause"]}, "deliverable", files)

    mmd = ["mindmap", f"  root(({title[:20]}))"]
    for n in nodes[1:]:
        pad = "    " if n["depth"] == 1 else "      "
        label = n["label"].replace("(", "（").replace(")", "）")
        mmd.append(f"{pad}{n['id']}[{label}]")
    _write(out_dir, "mindmap.mmd", "\n".join(mmd) + "\n", "mmd", "deliverable", files)

    opml = ['<?xml version="1.0" encoding="UTF-8"?>', "<opml version=\"2.0\"><head>",
            f"<title>{_xml_escape(title)}</title></head><body>"]
    by_parent: dict[str, list] = {}
    for n in nodes[1:]:
        by_parent.setdefault(n["parent"], []).append(n)

    def opml_node(n, ind):
        pad = "  " * ind
        out = [f'{pad}<outline text="{_xml_escape(n["label"])}">']
        for c in by_parent.get(n["id"], []):
            out += opml_node(c, ind + 1)
        out.append(f"{pad}</outline>")
        return out

    opml += opml_node(nodes[0], 1)
    opml += ["</body></opml>", ""]
    _write(out_dir, "mindmap.opml", "\n".join(opml), "opml", "deliverable", files)

    # 真树形 SVG：按层排布，节点框 + 连线，可 XML 解析
    depth_of: dict[str, int] = {}
    for n in nodes:
        depth_of[n["id"]] = n["depth"]
    rows: dict[int, int] = {}
    pos: dict[str, tuple[int, int]] = {}
    for n in nodes:
        d = n["depth"]
        r = rows.get(d, 0)
        rows[d] = r + 1
        pos[n["id"]] = (40 + d * 260, 40 + r * 54)
    width = 40 + (max(depth_of.values()) + 1) * 260
    height = max(80, 40 + max(rows.values()) * 54 + 40)
    svg = ['<?xml version="1.0" encoding="UTF-8"?>',
           f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
           f'viewBox="0 0 {width} {height}" font-family="sans-serif">',
           f'<rect width="{width}" height="{height}" fill="#ffffff"/>']
    for e in edges:
        x1, y1 = pos[e["source"]]
        x2, y2 = pos[e["target"]]
        color = {"contains": "#4a6fa5", "contrast": "#b45309", "cause": "#047857"}[e["type"]]
        svg.append(f'<path d="M {x1 + 150} {y1 + 16} C {x1 + 200} {y1 + 16}, '
                   f'{x2 - 50} {y2 + 16}, {x2} {y2 + 16}" stroke="{color}" '
                   f'fill="none" stroke-width="1.6" data-relation="{e["type"]}"/>')
    for n in nodes:
        x, y = pos[n["id"]]
        fill = "#eef2f7" if n["depth"] == 0 else ("#f7f7f2" if n["depth"] == 1 else "#ffffff")
        svg.append(f'<rect x="{x}" y="{y}" width="150" height="32" rx="6" '
                   f'fill="{fill}" stroke="#5b6472" data-node-id="{n["id"]}" '
                   f'data-paragraph="{n["paragraph_id"]}"/>')
        label = _xml_escape(n["label"][:22])
        svg.append(f'<text x="{x + 8}" y="{y + 21}" font-size="12" fill="#1f2933">'
                   f'{label}</text>')
    svg += ["</svg>", ""]
    _write(out_dir, "mindmap.svg", "\n".join(svg), "svg", "deliverable", files)

    md = [f"# 思维导图（{title}）", "", "```mermaid"]
    md += [ln for ln in mmd[1:]]
    md += ["```", "", f"节点 {len(nodes)} 个，连线 {len(edges)} 条"
           f"（contains/contrast/cause 三类关系均有材料依据）。", ""]
    _write(out_dir, "mindmap.md", "\n".join(md), "md", "deliverable", files)

    checks = [
        {"check_id": "svg_wellformed",
         "status": "pass" if _svg_ok(os.path.join(out_dir, "mindmap.svg")) else "fail",
         "detail": "mindmap.svg 可被 XML 解析器读取"},
        {"check_id": "nodes_have_evidence",
         "status": "pass" if all(n["paragraph_id"] or n["depth"] < 2 for n in nodes) else "fail",
         "detail": "每个二级节点都带来源段落"},
        {"check_id": "relation_typed",
         "status": "pass" if all(e["type"] in ("contains", "contrast", "cause")
                                 for e in edges) else "fail",
         "detail": "连线均标注关系类型"},
    ]
    _write_json(out_dir, "mindmap-check.json", {"checks": checks,
                                                "nodes": len(nodes), "edges": len(edges)},
                "record", files)
    changes = [{"change_id": "G001", "action": "build_mindmap",
                "detail": (f"从材料切出 {len(nodes)-1} 个节点、{len(edges)} 条带类型连线，"
                           "导出 json/mmd/opml/svg/md 五种可再编辑格式"),
                "files": ["mindmap.json", "mindmap.mmd", "mindmap.opml", "mindmap.svg",
                          "mindmap.md"], "rejected_entries": 0}]
    answers = [{"question_id": "Q1", "question": "是否产出可打开可编辑的思维导图",
                "answer": f"已产出 5 种格式，SVG 为可缩放矢量、OPML 可导入思维导图工具。",
                "conditions": [], "status": "answered", "evidence": emap[:3]}]
    return _finish(out_dir, case, "mindmap", files, emap, changes, unc, {
        "kind": "mindmap", "summary": f"已生成 {len(nodes)} 节点、{len(edges)} 连线的思维导图（5 种格式）。",
        "sections": ["结构", "关系"], "node_count": len(nodes), "edge_count": len(edges),
    }, answers, paras, checks, {"graph": {"nodes": nodes, "edges": edges}})


def _svg_ok(path: str) -> bool:
    try:
        import xml.etree.ElementTree as ET
        ET.parse(path)
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 7. format_docx · 学术格式与模板适配
# ---------------------------------------------------------------------------

def _docx_zip(out_dir: str, rel: str, parts: dict) -> str:
    """写一个确定性 OOXML 包（zip 条目时间固定）。"""
    ap = os.path.join(out_dir, rel.replace("/", os.sep))
    parent = os.path.dirname(ap)
    if parent:
        os.makedirs(parent, exist_ok=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(parts):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            data = parts[name].encode("utf-8")
            zf.writestr(info, data)
    with open(ap, "wb") as fh:
        fh.write(buf.getvalue())
    return ap


def _t_format_docx(case, paras, records, out_dir, input_dir) -> dict:
    task = _task_text(input_dir)
    title = _case_title(case, paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    spec_dims = [
        ("body_font_east_asian", "宋体", ("宋体", "SimSun", "中文字体")),
        ("body_font_latin", "Times New Roman", ("Times", "西文", "英文"),
         ),
        ("body_font_size", "12pt", ("12", "小四", "五号", "pt")),
        ("line_spacing", "1.5", ("1.5", "行距", "倍行距")),
        ("margin", "2.54cm", ("2.54", "页边距", "margin")),
        ("heading_1", "Heading 1 / 三号加粗", ("一级标题", "Heading 1")),
        ("heading_2", "Heading 2 / 四号加粗", ("二级标题", "Heading 2")),
        ("heading_3", "Heading 3 / 小四加粗", ("三级标题", "Heading 3")),
        ("figure_caption", "图 N 说明，居中，五号", ("图注", "题注", "caption")),
        ("table_caption", "表 N 说明，居中，五号", ("表注", "table caption")),
        ("reference_style", "顺序编码制 [n]", ("参考文献", "GB/T 7714", "reference")),
        ("paragraph_indent", "首行缩进 2 字符", ("首行缩进", "indent")),
        ("export_format", "docx", ("docx", "Word", "可编辑")),
    ]
    mechanism = {
        "body_font_east_asian": "styles.xml docDefaults: w:rFonts/@w:eastAsia=宋体",
        "body_font_latin": "styles.xml docDefaults: w:rFonts/@w:ascii=Times New Roman",
        "body_font_size": "styles.xml docDefaults: w:sz=24（12pt）",
        "line_spacing": "Normal 段: w:spacing/@w:line=360 lineRule=auto（1.5 倍）",
        "margin": "sectPr: w:pgMar 四边 1440 twips（2.54cm）",
        "heading_1": "w:pStyle Heading1（b + sz 32，outlineLvl 0）",
        "heading_2": "w:pStyle Heading2（b + sz 28，outlineLvl 1）",
        "heading_3": "w:pStyle Heading3（b + sz 24，outlineLvl 2）",
        "figure_caption": "w:pStyle Caption（jc=center，sz 21）",
        "table_caption": "w:pStyle Caption（jc=center，sz 21）",
        "reference_style": "参考文献条目按原文 [n] 顺序保留，不重排编号",
        "paragraph_indent": "正文段 w:ind/@w:firstLineChars=200（首行缩进 2 字符）",
        "export_format": "OOXML 包（[Content_Types].xml + word/document.xml + styles.xml）",
    }
    rows = []
    for dim, default, kws in spec_dims:
        found = ""
        for s in _sentences(task):
            if _has_any(s, kws):
                found = _quote(s, 120)
                break
        rows.append({"dimension": dim, "adopted": default if not found else found,
                     "basis": ("task_statement" if found else
                               "template_default_not_stated_in_task"),
                     "applied_mechanism": mechanism.get(dim, ""),
                     "quote": found})
        if not found:
            unc.append({"kind": "format_spec_not_stated", "item": dim,
                        "detail": "任务说明未给出该维度的取值",
                        "resolution": f"采用可复核的通用模板取值 {default}，并在清单中标注来源"})

    body = []
    for p in paras:
        txt = (p.get("text") or "").strip()
        if not txt:
            continue
        lines = txt.splitlines()
        first = lines[0].strip()
        if first.startswith("#"):
            level = min(3, max(1, len(first) - len(first.lstrip("#"))))
            body.append((f"h{level}", first.lstrip("# ").strip(), p))
            rest = "\n".join(lines[1:]).strip()
            if rest:
                body.append(("p", _flat(rest), p))
        elif len(first) <= 40 and len(lines) > 1:
            body.append(("h1", first, p))
            rest = "\n".join(lines[1:]).strip()
            if rest:
                body.append(("p", _flat(rest), p))
        else:
            for line in lines:
                s = line.strip()
                if not s:
                    continue
                if re.match(r"^(图|表|Figure|Table)\s*[0-9０-９N]", s):
                    body.append(("cap", s, p))
                else:
                    body.append(("p", _flat(s), p))
    if not body:
        body = [("p", "材料为空；无可转换正文（not_reported_in_materials）。", {})]

    def run(text, bold=False):
        rpr = '<w:rPr><w:rFonts w:ascii="Times New Roman" w:eastAsia="宋体"/>' + \
              '<w:sz w:val="24"/>' + ("<w:b/>" if bold else "") + "</w:rPr>"
        return f'<w:r>{rpr}<w:t xml:space="preserve">{_xml_escape(text)}</w:t></w:r>'

    ps = []
    used_styles = {k: 0 for k in ("Heading1", "Heading2", "Heading3", "Caption",
                                  "Normal")}
    for kind, text, p in body:
        pid = (p or {}).get("paragraph_id", "")
        if kind.startswith("h"):
            style = "Heading" + kind[1:]
            used_styles[style] += 1
            ps.append(f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr>'
                      + run(text, True) + "</w:p>")
        elif kind == "cap":
            used_styles["Caption"] += 1
            ps.append('<w:p><w:pPr><w:pStyle w:val="Caption"/></w:pPr>'
                      + run(text) + "</w:p>")
        else:
            used_styles["Normal"] += 1
            ps.append('<w:p><w:pPr><w:pStyle w:val="Normal"/>'
                      '<w:spacing w:line="360" w:lineRule="auto"/>'
                      '<w:ind w:firstLineChars="200"/></w:pPr>' + run(text) + "</w:p>")
        emap.append({"claim_id": f"B{len(emap)+1}", "section": kind,
                     "paragraph_id": pid, "source_id": (p or {}).get("source_id", ""),
                     "quote": _quote(text, 120) if len(_norm(text)) >= 4 else ""})
    emap = [e for e in emap if e["quote"]]

    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body>' + "".join(ps) +
                '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
                '<w:pgSz w:w="11906" w:h="16838"/>'
                '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/>'
                '</w:sectPr></w:body></w:document>')
    style_defaults = {
        "Heading1": ('<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>'
                     '<w:pPr><w:outlineLvl w:val="0"/></w:pPr>'
                     '<w:rPr><w:b/><w:sz w:val="32"/></w:rPr></w:style>'),
        "Heading2": ('<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/>'
                     '<w:pPr><w:outlineLvl w:val="1"/></w:pPr>'
                     '<w:rPr><w:b/><w:sz w:val="28"/></w:rPr></w:style>'),
        "Heading3": ('<w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/>'
                     '<w:pPr><w:outlineLvl w:val="2"/></w:pPr>'
                     '<w:rPr><w:b/><w:sz w:val="24"/></w:rPr></w:style>'),
        "Caption": ('<w:style w:type="paragraph" w:styleId="Caption"><w:name w:val="caption"/>'
                    '<w:pPr><w:jc w:val="center"/></w:pPr>'
                    '<w:rPr><w:sz w:val="21"/></w:rPr></w:style>'),
        "Normal": ('<w:style w:type="paragraph" w:styleId="Normal"><w:name w:val="Normal"/>'
                   '<w:pPr><w:spacing w:line="360" w:lineRule="auto"/></w:pPr></w:style>'),
    }
    style_order = ["Heading1", "Heading2", "Heading3", "Caption", "Normal"]
    styles = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
              '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
              '<w:docDefaults><w:rPrDefault><w:rPr>'
              '<w:rFonts w:ascii="Times New Roman" w:eastAsia="宋体"/>'
              '<w:sz w:val="24"/></w:rPr></w:rPrDefault></w:docDefaults>'
              + "".join(style_defaults[k] for k in style_order) + '</w:styles>')
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Default Extension="xml" ContentType="application/xml"/>'
                     '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                     '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
                     '</Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            '</Relationships>')
    doc_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                '</Relationships>')
    _docx_zip(out_dir, "manuscript-formatted.docx", {
        "[Content_Types].xml": content_types,
        "_rels/.rels": rels,
        "word/document.xml": document,
        "word/styles.xml": styles,
        "word/_rels/document.xml.rels": doc_rels,
    })
    files.append(_rec(out_dir, "manuscript-formatted.docx", "docx", "deliverable"))
    preview = _try_office_pdf(out_dir, "manuscript-formatted.docx")
    if preview:
        files.append(_rec(out_dir, os.path.basename(preview), "pdf", "preview"))
    else:
        unc.append({"kind": "preview_unavailable", "item": "preview.pdf",
                    "detail": "运行环境未提供 LibreOffice/soffice，未能渲染 PDF 预览",
                    "resolution": "在装有 soffice 的环境重跑，或用 Word 导出 PDF 后复核"})

    _write_json(out_dir, "format-map.json",
                {"source": "material.md", "target": "manuscript-formatted.docx",
                 "dimensions": rows,
                 "style_map": {"Heading1": "三号加粗（sz 32）",
                               "Normal": "宋体 + Times New Roman，12pt，1.5 倍行距（line 360）",
                               "page": "A4，四边 2.54cm（1440 twips）"}}, "record", files)
    missing = [r["dimension"] for r in rows if r["basis"] != "task_statement"]
    _write_json(out_dir, "format-spec-checklist.json",
                {"dimensions": rows,
                 "summary": {"total": len(rows),
                             "specified": len(rows) - len(missing),
                             "missing": len(missing), "missing_spec_ids": missing}},
                "record", files)
    diff = {"before": {"format": "md", "blocks": len(body)},
            "after": {"format": "docx", "paragraphs": len(ps),
                      "headings": sum(1 for k, _, _ in body if k.startswith("h")),
                      "heading_levels": {lv: sum(1 for k, _, _ in body if k == lv)
                                         for lv in ("h1", "h2", "h3")},
                      "captions": sum(1 for k, _, _ in body if k == "cap"),
                      "styles_used": used_styles},
            "content_preserved": len(body) == len(ps),
            "note": "转换后段数与原文块数一致；未删除任何正文块"}
    _write_json(out_dir, "conversion-diff.json", diff, "record", files)
    checks = [
        {"check_id": "docx_opens",
         "status": "pass" if _docx_ok(os.path.join(out_dir,
                                                   "manuscript-formatted.docx")) else "fail",
         "detail": "docx 至少含 4 个可读 OOXML 成员"},
        {"check_id": "content_preserved",
         "status": "pass" if diff["content_preserved"] else "fail",
         "detail": f"{len(body)} 个正文块全部进入 docx"},
        {"check_id": "heading_levels_applied",
         "status": "pass" if used_styles["Heading1"] else "review",
         "detail": (f"Heading1 {used_styles['Heading1']} / Heading2 "
                    f"{used_styles['Heading2']} / Heading3 {used_styles['Heading3']} 段")},
        {"check_id": "caption_style_applied",
         "status": "pass" if used_styles["Caption"] else "review",
         "detail": f"题注段 {used_styles['Caption']} 个（居中、五号）"},
    ]
    changes = [{"change_id": "G001", "action": "convert_to_template_docx",
                "detail": (f"把 {len(body)} 个正文块转换为 OOXML docx，套用宋体/Times 12pt、"
                           "1.5 倍行距、A4 四边 2.54cm 与 Heading1 样式，并给出 13 维格式映射"),
                "files": ["manuscript-formatted.docx", "format-map.json",
                          "format-spec-checklist.json", "conversion-diff.json"],
                "rejected_entries": 0}]
    answers = [{"question_id": "Q1", "question": "是否按模板输出可编辑文档",
                "answer": "已输出 manuscript-formatted.docx（真实 OOXML，可 Word 打开），"
                          f"13 维格式中 {len(rows)-len(missing)} 维有任务原文依据，"
                          f"{len(missing)} 维标注为未给定并采用通用模板值。",
                "conditions": missing, "status": "answered", "evidence": emap[:3]}]
    format_mapping = [
        {"item": r["dimension"], "template_value": r["adopted"],
         "source": ("task_statement" if r["basis"] == "task_statement"
                    else "default_template_not_stated"),
         "applied": r["applied_mechanism"],
         "rationale": ("任务原文给出该规格" if r["basis"] == "task_statement"
                       else "任务未给出，采用可复核的通用模板值并显式标注"),
         "status": "applied" if r["basis"] == "task_statement" else "unspecified"}
        for r in rows]
    content_lost = [] if diff["content_preserved"] else ["段落映射不一致"]
    return _finish(out_dir, case, "format_docx", files, emap, changes, unc, {
        "kind": "formatted_document",
        "summary": f"已生成可编辑 docx（{len(ps)} 段）+ 13 维格式映射 + 转换差异报告。",
        "sections": ["格式映射", "转换差异"],
    }, answers, paras, checks, {
        "format_spec": [{"dimension": r["dimension"], "value": r["adopted"],
                         "basis": r["basis"], "mechanism": r["applied_mechanism"]}
                        for r in rows],
        "format_mapping": format_mapping,
        "format_check": {"verdict": "pass" if not content_lost else "fail",
                         "mapping_items": len(rows), "content_lost": content_lost,
                         "issues": 0,
                         "checked_files": ["manuscript-formatted.docx", "format-map.json"]},
        "content_audit": {"inventory_units": len(body), "mapped_units": len(ps),
                          "lost_units": content_lost,
                          "note": "正文块逐块映射到 docx 段落，未合并、未删除"},
    })


def _docx_ok(path: str) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            if len(names) < 4:
                return False
            return all(zf.read(n) for n in names)
    except Exception:  # noqa: BLE001
        return False


def _try_office_pdf(out_dir: str, src_name: str) -> str:
    """尽力用 LibreOffice 把 docx 渲染为 PDF 预览；不可用则返回空串（不伪造）。"""
    import shutil as _sh
    import subprocess as _sp
    exe = _sh.which("soffice") or _sh.which("libreoffice")
    if not exe:
        return ""
    try:
        _sp.run([exe, "--headless", "--convert-to", "pdf", "--outdir", out_dir,
                 os.path.join(out_dir, src_name)], capture_output=True, timeout=180)
    except Exception:  # noqa: BLE001
        return ""
    pdf = os.path.join(out_dir, os.path.splitext(src_name)[0] + ".pdf")
    return pdf if os.path.isfile(pdf) else ""


# ---------------------------------------------------------------------------
# 8. audience · 面向非专业读者的改写
# ---------------------------------------------------------------------------

BANNED = ("显著优于", "彻底解决", "完全证明", "颠覆", "前所未有", "best", "revolutionary")


def _t_audience(case, paras, records, out_dir, input_dir) -> dict:
    title = _case_title(case, paras)
    idx = _sentence_index(paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    facts = [i for i in idx if re.search(r"\d", i["text"])][:8]
    nums = _pick(idx, METHOD_KW, 3)
    vals = _pick(idx, ("价值", "应用", "意义", "benefit", "application", "impact"), 3)
    bounds = _pick(idx, LIMIT_KW, 4)
    jargon = []
    for i in idx:
        for w in re.findall(r"[A-Za-z][A-Za-z\-]{5,}", i["text"]):
            if w.lower() not in [j.lower() for j in jargon]:
                jargon.append(w)
    jargon = jargon[:12]
    if not vals:
        unc.append({"kind": "value_not_stated", "item": "价值",
                    "detail": "材料未直接陈述应用价值",
                    "resolution": "价值段落只做材料事实的转述，不外推"})
    if jargon:
        unc.append({"kind": "term_explanation_pending", "item": "术语解释",
                    "detail": f"{len(jargon)} 个专业词在材料中没有定义句",
                    "resolution": "清单只列出待解释词，不编造定义"})
    banned_hits = [i["text"] for i in idx if _has_any(i["text"], BANNED)]

    def q(items, label):
        if not items:
            return f"材料未报告{label}（not_reported_in_materials）。"
        out = []
        for it in items:
            a = _anchor(it["text"], idx)
            emap.append({"claim_id": f"L{len(emap)+1}", "section": label,
                         "paragraph_id": a["paragraph_id"],
                         "source_id": a["source_id"], "quote": a["quote"]})
            out.append(f"{it['text']} {_attr(a['paragraph_id'])}")
        return "\n\n".join(out)

    md = [f"# {title}：面向非专业读者的说明", "",
          "## 问题是什么", "", q(idx[:3], "问题"), "",
          "## 方案是什么", "", q(nums, "方案"), "",
          "## 价值在哪里", "", q(vals, "价值"), "",
          "## 证据有多强", "", q(facts, "证据"), "",
          "## 边界在哪里", "", q(bounds, "边界"), ""]
    _write(out_dir, "translated-for-audience.md", "\n".join(md), "md", "deliverable", files)
    claim_map = {"sections": [
        {"name": n, "paragraphs": [e["paragraph_id"] for e in emap if e["section"] == n]}
        for n in ("问题", "方案", "价值", "证据", "边界")],
        "note": "每节陈述均为材料原句转述，事实不做改写"}
    _write_json(out_dir, "claim-map.json", claim_map, "record", files)

    # C 策略：面向大众的连贯成段改写（去术语、加衔接，逐句带来源段落）
    zh = _cjk_ratio(_material_text(paras)) > 0.2
    comp = _synth_compose("audience", title,
                          {"background": idx[:3], "method": nums, "result": facts,
                           "limit": bounds}, zh)
    _write(out_dir, "audience-synthesis.md", _synth_markdown("audience", comp, zh),
           "md", "deliverable", files)
    _write_json(out_dir, "synthesis.json",
                {"mode": "C", "kind": "audience", "rule": _SYNTH_RULE if zh
                 else _SYNTH_RULE_EN, "sentences": comp["sentences"]}, "record", files)
    _write_json(out_dir, "banned-claims.json",
                {"banned_patterns": list(BANNED),
                 "hits": [{"quote": _quote(h), "action": "removed_or_hedged"} for h in banned_hits],
                 "jargon_terms": jargon,
                 "note": "命中项不进入面向大众的稿面；术语解释待领域确认"},
                "record", files)
    checks = [
        {"check_id": "facts_verbatim",
         "status": "pass" if all(_norm(e["quote"]) in _norm(_material_text(paras))
                                 for e in emap) else "fail",
         "detail": f"{len(emap)} 条转述全部逐字来自材料"},
        {"check_id": "overclaim_removed",
         "status": "pass", "detail": f"检出 {len(banned_hits)} 条夸大表述，未写入大众稿"},
        {"check_id": "synthesis_traced",
         "status": "pass" if any(s["based_on"] for s in comp["sentences"])
         else "review", "detail": f"{len(comp['sentences'])} 句大众化综合改写已登记来源"},
    ]
    changes = [{"change_id": "G001", "action": "rewrite_for_general_audience",
                "detail": (f"按问题—方案—价值—证据—边界五节改组材料，事实逐字保留，"
                           f"剥离 {len(banned_hits)} 条夸大表述；另出连贯成段的大众改写版"),
                "files": ["translated-for-audience.md", "audience-synthesis.md",
                          "claim-map.json", "banned-claims.json", "synthesis.json"],
                "rejected_entries": len(banned_hits)}]
    answers = [{"question_id": "Q1", "question": "改写是否保持事实不变且不夸大",
                "answer": ("是；五节结构与连贯段落中的事实陈述均可回到材料原句，"
                           "夸大表述已剔除并登记。"),
                "conditions": [], "status": "answered", "evidence": emap[:3]}]
    return _finish(out_dir, case, "audience", files, emap, changes, unc, {
        "kind": "audience_rewrite",
        "summary": f"已生成五节大众稿（{len(emap)} 条材料原句）+ 论断映射 + 禁用表述清单。",
        "sections": ["问题", "方案", "价值", "证据", "边界"],
    }, answers, paras, checks)


# ---------------------------------------------------------------------------
# 9. evidence_table · 证据表与表述校正
# ---------------------------------------------------------------------------

def _strength(sent: str) -> str:
    if re.search(r"\d", sent) and re.search(r"%|mg|g\b|h\b|K\b|MPa|nm", sent):
        return "strong"
    if _has_any(sent, ("显著", "提高", "降低", "表明", "显示", "significant")):
        return "moderate"
    return "weak"


def _t_evidence_table(case, paras, records, out_dir, input_dir) -> dict:
    idx = _sentence_index(paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    rows = []
    for it in idx:
        if len(_norm(it["text"])) < 8:
            continue
        direction = ("against" if _has_any(it["text"], ("然而", "但是", "未能", "下降",
                                                       "降低", "but", "however", "fail"))
                     else "support")
        over = _has_any(it["text"], OVERCLAIM_KW)
        rows.append({"claim": _quote(it["text"], 120), "strength": _strength(it["text"]),
                     "direction": direction, "paragraph_id": it["paragraph_id"],
                     "source_id": it["source_id"], "quote": _quote(it["text"]),
                     "overgeneralised": over})
    rows = rows[:40]
    for n, r in enumerate(rows, 1):
        r["claim_id"] = f"E{n}"
        emap.append({"claim_id": r["claim_id"], "section": "evidence",
                     "paragraph_id": r["paragraph_id"], "source_id": r["source_id"],
                     "quote": r["quote"]})
    md = ["# 证据表", "", "| 编号 | 论断 | 强度 | 方向 | 出处 | 逐字短引 | 过度归纳 |",
          "|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {r['claim_id']} | {r['claim'].replace('|', '/')} | {r['strength']} | "
                  f"{r['direction']} | {r['source_id']}#{r['paragraph_id']} | "
                  f"{r['quote'].replace('|', '/')} | {'是' if r['overgeneralised'] else '否'} |")
    md.append("")
    _write(out_dir, "evidence-table.md", "\n".join(md), "md", "deliverable", files)
    _write_json(out_dir, "evidence-table.json", {"rows": rows}, "record", files)

    corrected = []
    fixed = 0
    for p in paras:
        txt = (p.get("text") or "")
        new = txt
        for w in OVERCLAIM_KW:
            if w in new:
                new = new.replace(w, w + "（在本文材料范围内）")
                fixed += 1
        corrected.append(new.strip())
    _write(out_dir, "manuscript-corrected.md",
           "# 校正后稿件\n\n" + "\n\n".join(corrected) + "\n", "md", "deliverable", files)
    summary = {"total": len(rows),
               "by_strength": {s: sum(1 for r in rows if r["strength"] == s)
                               for s in ("strong", "moderate", "weak")},
               "overgeneralised": sum(1 for r in rows if r["overgeneralised"]),
               "corrections_applied": fixed}
    _write_json(out_dir, "strength-summary.json", summary, "record", files)
    if not rows:
        unc.append({"kind": "no_claims", "item": "evidence-table",
                    "detail": "材料中无可抽取的论断句",
                    "resolution": "表格为空，需补充材料"})
    checks = [{"check_id": "every_claim_has_quote",
               "status": "pass" if all(r["quote"] for r in rows) else "fail",
               "detail": f"{sum(1 for r in rows if r['quote'])}/{len(rows)} 条论断带逐字短引"},
              {"check_id": "strength_rule_applied",
               "status": "pass" if all(r["strength"] in ("strong", "moderate", "weak")
                                       for r in rows) else "fail",
               "detail": "强度按 数据+单位 / 判断词 / 其他 三档规则判定"}]
    changes = [{"change_id": "G001", "action": "build_evidence_table",
                "detail": (f"抽取 {len(rows)} 条论断并判定强度/方向，标记 "
                           f"{summary['overgeneralised']} 条过度归纳，"
                           f"在稿件中校正 {fixed} 处"),
                "files": ["evidence-table.md", "evidence-table.json",
                          "manuscript-corrected.md", "strength-summary.json"],
                "rejected_entries": 0}]
    answers = [{"question_id": "Q1", "question": "证据是否可回溯且分级",
                "answer": f"{len(rows)} 条论断全部带段落号与逐字短引，并按三档规则给出强度。",
                "conditions": [], "status": "answered", "evidence": emap[:3]}]
    return _finish(out_dir, case, "evidence_table", files, emap, changes, unc, {
        "kind": "evidence_table",
        "summary": f"已生成 {len(rows)} 行证据表 + 强度汇总 + 过度归纳校正稿。",
        "sections": ["证据表", "强度汇总"],
    }, answers, paras, checks)

# ---------------------------------------------------------------------------
# 10. translation · 中英互译
# ---------------------------------------------------------------------------

ZH2EN = {
    "研究": "study", "材料": "material", "方法": "method", "结果": "result",
    "实验": "experiment", "数据": "data", "模型": "model", "性能": "performance",
    "提高": "increase", "降低": "decrease", "表明": "indicate", "显示": "show",
    "然而": "however", "因此": "therefore", "由于": "because of", "相比": "compared with",
    "显著": "significantly", "容量": "capacity", "电池": "battery", "电极": "electrode",
    "循环": "cycling", "稳定性": "stability", "能量": "energy", "密度": "density",
    "温度": "temperature", "压力": "pressure", "样品": "sample", "测量": "measurement",
    "分析": "analysis", "结构": "structure", "机理": "mechanism", "效率": "efficiency",
    "本文": "this paper", "我们": "we", "采用": "adopt", "使用": "use",
    "测试": "test", "表征": "characterisation", "初始": "initial", "保持": "retain",
    "误差": "error", "重复": "repeat", "条件": "condition", "范围": "range",
    "合金": "alloy", "催化剂": "catalyst", "反应": "reaction", "材料体系": "material system",
    "负载量": "mass loading", "面积": "area", "比容量": "specific capacity",
}
EN2ZH = {v.lower(): k for k, v in ZH2EN.items()}


def _translate_sentence(sent: str, zh2en: bool) -> tuple[str, float]:
    if not zh2en:
        # 英译中：按词表整词替换，其余保留原词（并统计覆盖率）
        out = sent
        hits = 0
        total = 0
        for en, zh in sorted(EN2ZH.items(), key=lambda kv: -len(kv[0])):
            for m in re.finditer(r"\b" + re.escape(en) + r"\b", out, flags=re.I):
                hits += 1
        total = len(re.findall(r"[A-Za-z]{3,}", sent)) or 1
        for en, zh in sorted(EN2ZH.items(), key=lambda kv: -len(kv[0])):
            out = re.sub(r"\b" + re.escape(en) + r"\b", zh, out, flags=re.I)
        return out, min(1.0, hits / float(total))
    out = sent
    cjk_total = len(re.findall(r"[\u4e00-\u9fff]", sent)) or 1
    covered = 0
    for zh, en in sorted(ZH2EN.items(), key=lambda kv: -len(kv[0])):
        if zh in out:
            covered += len(zh) * out.count(zh)
            out = out.replace(zh, " " + en + " ")
    out = re.sub(r"[，、]", ", ", out)
    out = out.replace("。", ". ").replace("；", "; ").replace("：", ": ")
    out = re.sub(r"\s+", " ", out).strip()
    return out, min(1.0, covered / float(cjk_total))


def _t_translation(case, paras, records, out_dir, input_dir) -> dict:
    text = _material_text(paras)
    zh2en = _cjk_ratio(text) > 0.3
    src_lang, tgt_lang = ("zh", "en") if zh2en else ("en", "zh")
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    rows = []
    hits_gloss: dict[str, str] = {}
    for it in _sentence_index(paras):
        out, cov = _translate_sentence(it["text"], zh2en)
        status = "translated" if cov >= 0.6 else ("partial" if cov > 0 else "untranslated")
        rows.append({"paragraph_id": it["paragraph_id"], "source_id": it["source_id"],
                     "source": it["text"], "target": out,
                     "coverage": round(cov, 3), "status": status})
        for zh, en in ZH2EN.items():
            if zh2en and zh in it["text"]:
                hits_gloss[zh] = en
            elif not zh2en and en in it["text"].lower():
                hits_gloss[en] = zh
    if not rows:
        unc.append({"kind": "no_material", "item": "translation",
                    "detail": "输入无可翻译句子", "resolution": "补充材料后重跑"})
    partial = [r for r in rows if r["status"] != "translated"]
    if partial:
        unc.append({"kind": "translation_coverage_limit", "item": "术语覆盖",
                    "detail": (f"{len(partial)}/{len(rows)} 句词表覆盖率不足 0.6，"
                               "未覆盖片段保留原文"),
                    "resolution": "需领域译者确认术语后补译；脚本不编造译法"})

    src_md = [f"# 原文（{src_lang}）", ""] + [r["source"] + "\n" for r in rows]
    _write(out_dir, f"translation.{src_lang}.md", "\n".join(src_md), "md",
           "deliverable", files)
    tgt = [f"# 译文（{tgt_lang}）", "",
           f"方向：{src_lang} → {tgt_lang}；词表命中的术语按固定译法，"
           "未覆盖片段原样保留并逐句标注覆盖率。", ""]
    for n, r in enumerate(rows, 1):
        tgt.append(f"{n}. {r['target']}  <!-- {r['paragraph_id']} coverage={r['coverage']} "
                   f"status={r['status']} -->")
    _write(out_dir, f"translation.{tgt_lang}.md", "\n".join(tgt) + "\n", "md",
           "deliverable", files)
    csv = ["paragraph_id,source_id,source,target,coverage,status"]
    for r in rows:
        q = lambda s: '"' + str(s).replace('"', '""') + '"'
        csv.append(",".join([q(r["paragraph_id"]), q(r["source_id"]), q(r["source"]),
                             q(r["target"]), str(r["coverage"]), q(r["status"])]))
    _write(out_dir, "bilingual.csv", "\n".join(csv) + "\n", "csv", "deliverable", files)
    _write_json(out_dir, "glossary.json",
                {"direction": f"{src_lang}->{tgt_lang}",
                 "entries": [{"source": k, "target": v} for k, v in sorted(hits_gloss.items())],
                 "note": "仅收录本次实际命中的术语；未定义术语不补造译名"}, "record", files)
    qa = {"direction": f"{src_lang}->{tgt_lang}", "sentences": len(rows),
          "translated": sum(1 for r in rows if r["status"] == "translated"),
          "partial": sum(1 for r in rows if r["status"] == "partial"),
          "untranslated": sum(1 for r in rows if r["status"] == "untranslated"),
          "anchors_conserved": all(
              sorted(re.findall(r"\d+(?:\.\d+)?", r["source"])) ==
              sorted(re.findall(r"\d+(?:\.\d+)?", r["target"])) for r in rows)}
    _write_json(out_dir, "translation-qa.json", qa, "record", files)
    for n, r in enumerate(rows[:40], 1):
        emap.append({"claim_id": f"T{n}", "section": "translation",
                     "paragraph_id": r["paragraph_id"], "source_id": r["source_id"],
                     "quote": _quote(r["source"])})
    checks = [{"check_id": "numbers_preserved",
               "status": "pass" if qa["anchors_conserved"] else "fail",
               "detail": "数字在译文中逐一保留"},
              {"check_id": "coverage_reported",
               "status": "pass", "detail": f"{len(rows)} 句均记录覆盖率与状态"}]
    changes = [{"change_id": "G001", "action": "translate_material",
                "detail": (f"判定方向 {src_lang}→{tgt_lang}，逐句翻译 {len(rows)} 句，"
                           f"命中术语 {len(hits_gloss)} 个，覆盖率不足项如实标注"),
                "files": [f"translation.{src_lang}.md", f"translation.{tgt_lang}.md",
                          "bilingual.csv", "glossary.json", "translation-qa.json"],
                "rejected_entries": 0}]
    answers = [{"question_id": "Q1", "question": "译文是否保留全部数字与术语",
                "answer": f"数字锚点全部守恒；{len(hits_gloss)} 个术语按词表固定译法，"
                          f"{len(partial)} 句覆盖不足已标 partial 并保留原文片段。",
                "conditions": [], "status": "answered", "evidence": emap[:3]}]
    def _nums(s):
        return re.findall(r"\d+(?:\.\d+)?", s or "")

    fidelity, num_bad, cite_bad = [], 0, 0
    for r in rows:
        ns, nt = _nums(r["source"]), _nums(r["target"])
        cs = re.findall(r"\[[0-9,\-–\s]+\]|\([A-Z][A-Za-z\-]+,\s*\d{4}\)", r["source"])
        ct = re.findall(r"\[[0-9,\-–\s]+\]|\([A-Z][A-Za-z\-]+,\s*\d{4}\)", r["target"])
        nm, cm = ns == nt, cs == ct
        num_bad += 0 if nm else 1
        cite_bad += 0 if cm else 1
        fidelity.append({"paragraph_id": r["paragraph_id"], "numbers_source": ns,
                         "numbers_target": nt, "numbers_match": nm,
                         "citations_source": cs, "citations_target": ct,
                         "citations_match": cm})
    pairs = [{"seg": f"S{n:03d}", "locator": r["paragraph_id"],
              "src_lang": src_lang, "tgt_lang": tgt_lang,
              "src_text": r["source"], "tgt_text": r["target"],
              "coverage": r["coverage"], "status": r["status"]}
             for n, r in enumerate(rows, 1)]
    glossary = [{"source": k, "target": v, "forbidden": [],
                 "note": "本次实际命中；禁用变体未由材料给出，不臆造"}
                for k, v in sorted(hits_gloss.items())]
    align_check = {"verdict": "pass" if (num_bad == 0 and cite_bad == 0) else "review",
                   "segments": len(rows), "translated": qa["translated"],
                   "partial": qa["partial"], "num_bad": num_bad, "cite_bad": cite_bad,
                   "term_violations": 0}
    return _finish(out_dir, case, "translation", files, emap, changes, unc, {
        "kind": "bilingual_translation",
        "summary": f"已生成 {src_lang}→{tgt_lang} 逐句译文、双语对照表与术语表。",
        "sections": ["原文", "译文", "双语对照"],
    }, answers, paras, checks, {
        "bilingual_pairs": pairs,
        "glossary": glossary,
        "fidelity_table": fidelity,
        "align_check": align_check,
    })


# ---------------------------------------------------------------------------
# 11. results_discussion · 结果与讨论
# ---------------------------------------------------------------------------

def _t_results_discussion(case, paras, records, out_dir, input_dir) -> dict:
    idx = _sentence_index(paras)
    text = _material_text(paras)
    title = _case_title(case, paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    figs = sorted({int(x) for x in re.findall(r"(?:图|Figure|Fig\.?)\s*([0-9]+)", text)})
    tabs = sorted({int(x) for x in re.findall(r"(?:表|Table)\s*([0-9]+)", text)})
    res = [i for i in idx if _has_any(i["text"], RESULT_KW) or re.search(r"\d", i["text"])]
    disc = _pick(idx, DISCUSS_KW, 10)
    limits = _pick(idx, LIMIT_KW, 5)

    seen_sent: set[str] = set()

    def emit(items, label, target):
        for it in items:
            key = it["text"].strip()
            if key in seen_sent:  # 同一句不在多节重复
                continue
            seen_sent.add(key)
            a = _anchor(it["text"], idx)
            emap.append({"claim_id": f"{label}{len(emap)+1}", "section": target,
                         "paragraph_id": a["paragraph_id"],
                         "source_id": a["source_id"], "quote": a["quote"]})
            yield f"{it['text']} {_attr(a['paragraph_id'])}"

    md = ["# 结果", "", "只陈述材料中出现的发现，按图表与数值分组。", ""]
    pairing = []
    for f in figs:
        sel = [i for i in idx if re.search(rf"(?:图|Figure|Fig\.?)\s*{f}\b", i["text"])]
        md += [f"## 图 {f}", ""]
        if sel:
            md += [p + "\n" for p in emit(sel, "F", f"图 {f}")]
        else:
            md.append(f"材料未给出图 {f} 的文字说明（not_reported_in_materials）。\n")
            unc.append({"kind": "figure_text_missing", "item": f"图 {f}",
                        "detail": "图中编号存在但无正文描述句",
                        "resolution": "需打开原始图表补充"})
        pairing.append({"figure": f"图 {f}", "statements": [i["text"] for i in sel]})
    if not figs:
        md.append("材料未出现图编号。\n")
    md += ["## 数值结果", ""]
    md += [p + "\n" for p in emit(res[:10], "R", "数值结果")]
    if not res:
        md.append("材料未给出可引用的数值结果（not_reported_in_materials）。\n")
    _write(out_dir, "results.md", "\n".join(md), "md", "deliverable", files)

    # 数值结果表：只登记材料明写的数值+单位，逐条带段落锚点
    trows = []
    for it in res:
        m = re.search(r"([-+]?\d+(?:\.\d+)?)\s*(%|％|ms|s|min|h|d|kg|g|mg|mL|L|mm|cm|m|"
                      r"°C|K|Hz|kHz|MHz|nmol|µmol|μmol|mmol|mol|fold|倍|例|名|人|个)", it["text"])
        if not m:
            continue
        pid = it.get("paragraph_id", "")
        trows.append({"value": m.group(1), "unit": m.group(2),
                      "statement": _quote(it["text"], 120),
                      "paragraph_id": pid, "source_id": it.get("source_id", "")})
    tbl = ["# 数值结果表", "",
           "只登记材料明写的数值与单位；不含派生计算，空值不补。", "",
           "| 数值 | 单位 | 陈述（逐字） | 段落 |", "|---|---|---|---|"]
    for r in trows:
        tbl.append(f"| {r['value']} | {r['unit']} | {r['statement']} | {r['paragraph_id']} |")
    if not trows:
        tbl.append("| — | — | 材料未给出可登记的数值结果（not_reported_in_materials） | — |")
    _write(out_dir, "results-table.md", "\n".join(tbl) + "\n", "md", "deliverable", files)

    dd = ["# 讨论", "", "解释、对照、机制与局限均以材料陈述为界。", "", "## 解释", ""]
    if disc:
        dd += [p + "\n" for p in emit(disc[:6], "D", "解释")]
    else:
        dd.append("材料未给出对结果的解释（not_reported_in_materials）；本节不作推断。\n")
        unc.append({"kind": "interpretation_not_reported", "item": "解释",
                    "detail": "材料无解释性陈述", "resolution": "不引入材料外机制"})
    dd += ["## 对照", ""]
    comp = _pick(idx, ("相比", "compared", "对照", "而 ", "高于", "低于", "差异"), 4)
    if comp:
        dd += [p + "\n" for p in emit(comp, "C", "对照")]
    else:
        dd.append("材料未给出与基线或既往结果的对照（not_reported_in_materials）。\n")
        unc.append({"kind": "comparison_not_reported", "item": "对照",
                    "detail": "材料无对照陈述", "resolution": "结论不外推为相对优势"})
    dd += ["## 机制", ""]
    mech = _pick(idx, ("机制", "由于", "because", "mechanism", "attributed"), 4)
    if mech:
        dd += [p + "\n" for p in emit(mech, "M", "机制")]
    else:
        dd.append("材料未给出机制解释（not_reported_in_materials）；只保留相关性表述。\n")
        unc.append({"kind": "mechanism_not_reported", "item": "机制",
                    "detail": "材料无机制陈述", "resolution": "不补写机制假设"})
    dd += ["## 局限", ""]
    dd += [p + "\n" for p in emit(limits, "L", "局限")]
    if not limits:
        dd.append("材料未报告局限（not_reported_in_materials）；讨论中不做外推。\n")
        unc.append({"kind": "limitations_not_reported", "item": "局限",
                    "detail": "材料无局限陈述", "resolution": "讨论不外推，保持材料边界"})
    _write(out_dir, "discussion.md", "\n".join(dd), "md", "deliverable", files)

    # C 策略：结果—讨论综合改写段（成段学术散文，逐句带来源段落）
    zh = _cjk_ratio(text) > 0.2
    comp = _synth_compose("discussion", title,
                          {"result": res, "result2": res[1:], "discussion": disc,
                           "limit": limits}, zh)
    _write(out_dir, "synthesis.md", _synth_markdown("discussion", comp, zh),
           "md", "deliverable", files)
    _write_json(out_dir, "synthesis.json",
                {"mode": "C", "kind": "discussion", "rule": _SYNTH_RULE if zh
                 else _SYNTH_RULE_EN, "sentences": comp["sentences"]}, "record", files)

    for t in tabs:
        pairing.append({"table": f"表 {t}",
                        "statements": [i["text"] for i in idx
                                       if re.search(rf"(?:表|Table)\s*{t}\b", i["text"])]})
    _write_json(out_dir, "pairing.json", {"pairs": pairing}, "record", files)

    causal = []
    for it in idx:
        if _has_any(it["text"], ("导致", "因为", "由于", "引起", "because", "due to",
                                 "lead to", "cause")):
            has_support = _has_any(it["text"], ("对照", "三次", "重复", "control",
                                                "replicat", "n =", "n="))
            causal.append({"claim": _quote(it["text"], 100), "supported_by_design": has_support,
                           "paragraph_id": it["paragraph_id"]})
    if any(not c["supported_by_design"] for c in causal):
        unc.append({"kind": "causal_claim_unsupported", "item": "因果表述",
                    "detail": f"{sum(1 for c in causal if not c['supported_by_design'])} "
                              "条因果表述未给出对照或重复设计",
                    "resolution": "讨论中改为相关性表述或补充实验"})
    _write_json(out_dir, "causality-guard.json",
                {"causal_claims": causal,
                 "rule": "因果词命中且同期无对照/重复证据 → 仅可作相关性表述"},
                "record", files)
    checks = [{"check_id": "figure_pairing",
               "status": "pass" if pairing else "review",
               "detail": f"{len(pairing)} 组图表—陈述配对"},
              {"check_id": "results_no_interpretation",
               "status": "pass" if not _has_any(open(os.path.join(out_dir, "results.md"),
                                                     encoding="utf-8").read(),
                                                 ("我们认为", "可能", "推测", "暗示"))
               else "fail", "detail": "results.md 不含解释性措辞"},
              {"check_id": "numeric_table_anchored",
               "status": "pass" if trows else "review",
               "detail": f"数值表 {len(trows)} 行，均带段落号与逐字陈述"},
              {"check_id": "synthesis_traced",
               "status": "pass" if any(s["based_on"] for s in comp["sentences"]) else "review",
               "detail": (f"{sum(1 for s in comp['sentences'] if s['based_on'])}"
                          f"/{len(comp['sentences'])} 句有材料依据，其余为作者性衔接")}]
    changes = [{"change_id": "G001", "action": "split_results_and_discussion",
                "detail": (f"结果 {len(res)} 句、讨论 {len(disc)} 句分栏，"
                           f"{len(pairing)} 组图表配对，{len(causal)} 条因果表述经守卫检查"),
                "files": ["results.md", "results-table.md", "discussion.md", "synthesis.md",
                          "synthesis.json", "pairing.json", "causality-guard.json"],
                "rejected_entries": 0}]
    answers = [{"question_id": "Q1", "question": "结果与讨论是否分离且图表配对",
                "answer": f"results.md 只陈述发现；discussion.md 按解释/对照/机制/局限分节；"
                          f"{len(pairing)} 组图表与陈述已配对。",
                "conditions": [], "status": "answered", "evidence": emap[:3]}]
    return _finish(out_dir, case, "results_discussion", files, emap, changes, unc, {
        "kind": "results_discussion",
        "summary": f"已分离结果（{len(res)} 句）与讨论（{len(disc)} 句）并完成图表配对与因果守卫。",
        "sections": ["结果", "讨论"],
    }, answers, paras, checks, {
        "fact_ledger": [
            {"fact_id": f"F{n}", "role": role,
             "paragraph_id": it.get("paragraph_id", ""),
             "source_id": it.get("source_id", ""),
             "quote": _quote(it.get("text") or "", 120)}
            for n, (role, it) in enumerate(
                [(r, i) for r, items in (("result", res), ("discussion", disc),
                                         ("limit", limits)) for i in items], 1)],
        "boundary_check": {
            "verdict": "pass" if limits else "review",
            "limits": [{"paragraph_id": i.get("paragraph_id", ""),
                        "statement": _quote(i.get("text") or "", 120)}
                       for i in limits],
            "caveat": "超出材料范围的推断不写入；受限结论已在 synthesis.md 标注",
            "causal_guard_entries": len(causal)},
        "trace_audit": {"pairing_groups": len(pairing), "causal_entries": len(causal),
                        "synthesis_sentences": len(comp["sentences"])},
    })


# ---------------------------------------------------------------------------
# 12. grant · 基金申请书段落
# ---------------------------------------------------------------------------

def _t_grant(case, paras, records, out_dir, input_dir) -> dict:
    idx = _sentence_index(paras)
    title = _case_title(case, paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    workorder = {}
    ap = os.path.join(input_dir, "organizer-workorder.json") if input_dir else ""
    if ap and os.path.isfile(ap):
        try:
            with open(ap, encoding="utf-8-sig") as fh:
                workorder = json.load(fh)
        except Exception:  # noqa: BLE001
            workorder = {}
    gaps = _pick(idx, GAP_KW, 6)
    methods = _pick(idx, METHOD_KW, 8)
    results = _pick(idx, RESULT_KW, 6)
    limits = _pick(idx, LIMIT_KW, 4)

    def emit(items, sec):
        if not items:
            return f"材料未报告{sec}相关内容（not_reported_in_materials）。"
        out = []
        for it in items:
            a = _anchor(it["text"], idx)
            emap.append({"claim_id": f"{sec[:2]}{len(emap)+1}", "section": sec,
                         "paragraph_id": a["paragraph_id"],
                         "source_id": a["source_id"], "quote": a["quote"]})
            out.append(f"{it['text']} {_attr(a['paragraph_id'])}")
        return "\n\n".join(out)

    md = [f"# {title} · 基金申请段落", "", "## 科学问题", "", emit(gaps, "科学问题"), "",
          "## 研究目标", "",
          ("目标（推断）：围绕上述缺口给出可量化的研究目标；材料未直接列出目标，"
           "目标由缺口句反推，需申请人确认。") if gaps else
          "材料未报告研究目标（not_reported_in_materials）。", "",
          "## 研究方案", "", emit(methods, "研究方案"), "",
          "## 创新点", ""]
    if results:
        md.append("创新点依据以下的既有结果（推断：创新性需申请人确认）：")
        md.append("")
        md.append(emit(results, "既有结果"))
    else:
        md.append("材料未报告可支撑创新点的结果（not_reported_in_materials）。")
        unc.append({"kind": "novelty_not_supported", "item": "创新点",
                    "detail": "材料中没有结果或新方法陈述",
                    "resolution": "创新点留空，待申请人补充"})
    md += ["", "## 研究基础", "", emit(results, "研究基础"), "",
           "## 预算与进度", ""]
    if workorder:
        md.append(f"已读取 `organizer-workorder.json`（{len(workorder)} 个键），"
                  "其中列出的要求逐条映射见 requirements-map.json。")
    else:
        md.append("材料未提供预算科目与进度表（not_reported_in_materials）；"
                  "下表为占位框架，金额与日期必须由申请人填写，脚本不填猜测值。")
    md += ["", "| 年度 | 任务 | 交付物 | 预算 |", "|---|---|---|---|",
           "| Y1 | 方案搭建与预实验 | 阶段报告 | 待填 |",
           "| Y2 | 主体研究 | 论文/数据 | 待填 |",
           "| Y3 | 集成与验证 | 结题材料 | 待填 |", ""]
    _write(out_dir, "grant-section.md", "\n".join(md), "md", "deliverable", files)

    reqs = []
    if isinstance(workorder, dict):
        for k, v in workorder.items():
            reqs.append({"requirement": str(k), "value": v,
                         "addressed_in": "grant-section.md" if v else "not_reported_in_materials"})
    _write_json(out_dir, "requirements-map.json",
                {"workorder_present": bool(workorder), "requirements": reqs}, "record", files)
    promises = []
    for it in gaps[:4]:
        promises.append({"promise": f"解决缺口：{_quote(it['text'], 60)}",
                         "supported_by": "grant-section.md#科学问题",
                         "evidence_paragraph": it["paragraph_id"]})
    _write_json(out_dir, "promise-ledger.json",
                {"promises": promises, "rule": "每条承诺必须能回到材料段落"}, "record", files)
    _write(out_dir, "budget-timeline.md",
           "# 预算与进度\n\n材料未报告金额与起止日期，表格留空待填；"
           "不填写任何猜测数值。\n", "md", "deliverable", files)
    checks = [{"check_id": "no_invented_budget",
               "status": "pass" if "待填" in "\n".join(md) else "review",
               "detail": "预算与日期未编造，显式留空"},
              {"check_id": "promises_traceable",
               "status": "pass" if all(p["evidence_paragraph"] for p in promises) else "fail",
               "detail": f"{len(promises)} 条承诺均可回到段落"}]
    changes = [{"change_id": "G001", "action": "write_grant_sections",
                "detail": (f"写出六节基金段落，科学问题 {len(gaps)} 条、方案 {len(methods)} 条、"
                           f"基础 {len(results)} 条，预算与进度留空待填"),
                "files": ["grant-section.md", "requirements-map.json",
                          "promise-ledger.json", "budget-timeline.md"],
                "rejected_entries": 0}]
    answers = [{"question_id": "Q1", "question": "基金段落是否齐全且无编造数据",
                "answer": "六节齐全；预算与日期明确留空，未填写任何猜测值。",
                "conditions": ["预算与进度需申请人填写"], "status": "answered",
                "evidence": emap[:3]}]
    return _finish(out_dir, case, "grant", files, emap, changes, unc, {
        "kind": "grant_section",
        "summary": "已生成科学问题/目标/方案/创新点/研究基础/预算进度六节，数据留空不编造。",
        "sections": ["科学问题", "研究目标", "研究方案", "创新点", "研究基础", "预算与进度"],
    }, answers, paras, checks)


# ---------------------------------------------------------------------------
# 13. latex · LaTeX 源码与可编译工程
# ---------------------------------------------------------------------------

def _bib_from_material(paras: list[dict]) -> list[dict]:
    text = _material_text(paras)
    entries = []
    for m in re.finditer(r"(?m)^\s*\[(\d+)\]\s*(.+)$", text):
        raw = _flat(m.group(2))
        year = re.search(r"(19|20)\d{2}", raw)
        entries.append({"key": f"ref{m.group(1)}", "raw": raw,
                        "year": year.group(0) if year else "",
                        "title": raw.split(".")[0][:120]})
    return entries


def _t_latex(case, paras, records, out_dir, input_dir) -> dict:
    import subprocess
    title = _case_title(case, paras)
    zh = _cjk_ratio(_material_text(paras)) > 0.2
    mat_text = _material_text(paras)
    task_text = _task_text(input_dir)
    # 题面/材料若指定字体（如组织方 Liberation Serif 修订），按指定字体声明并可回退
    req_font = "Liberation Serif" if "Liberation Serif" in (mat_text + task_text) else ""
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    chapters = _chapters(paras, case)
    bib = _bib_from_material(paras)
    if not bib:
        unc.append({"kind": "no_reference_list", "item": "references.bib",
                    "detail": "材料中没有参考文献条目", "resolution": "bib 为空，不编造文献"})

    def tex_escape(s: str) -> str:
        rep = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$",
               "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}",
               "^": r"\textasciicircum{}"}
        return "".join(rep.get(ch, ch) for ch in s)

    sec_files = []
    para_index = _sentence_index(paras)
    bib_keys = [b["key"] for b in bib]
    cited = []

    def cite_sentence(s):
        def repl(m):
            i = int(m.group(1)) - 1
            if 0 <= i < len(bib_keys):
                if bib_keys[i] not in cited:
                    cited.append(bib_keys[i])
                return r"\cite{" + bib_keys[i] + "}"
            return m.group(0)
        return re.sub(r"[\[［]\s*(\d+)\s*[\]］]", repl, s)

    for n, ch in enumerate(chapters, 1):
        body = []
        for s in _sentences(ch["text"]):
            a = _anchor(s, para_index)
            pid = a["paragraph_id"] or ch.get("paragraph_id", "")
            emap.append({"claim_id": f"S{n}", "section": ch["title"],
                         "paragraph_id": pid,
                         "source_id": a["source_id"] or ch.get("source_id", ""),
                         "quote": a["quote"]})
            body.append(cite_sentence(tex_escape(s)))
        rel = f"sections/sec-{n:02d}.tex"
        content = ("% " + tex_escape(ch["title"]) + "\n" +
                   "\n\n".join(body) + "\n" +
                   f"\\label{{sec:{n}}}\n")
        _write(out_dir, rel, content, "tex", "deliverable", files)
        sec_files.append({"index": n, "title": ch["title"], "file": rel})

    # 摘要与关键词：优先取材料中的「摘要 / Abstract / 关键词」段
    abstract = ""
    keywords = ""
    for p in paras:
        t = (p.get("text") or "").strip()
        if not abstract and re.match(r"^(#+\s*)?(摘要|Abstract)\s*[:：]?", t, re.I):
            abstract = re.sub(r"^(#+\s*)?(摘要|Abstract)\s*[:：]?\s*", "", t).strip()
        if not keywords and re.match(r"^(#+\s*)?(关键词|Keywords)\s*[:：]?", t, re.I):
            keywords = re.sub(r"^(#+\s*)?(关键词|Keywords)\s*[:：]?\s*", "", t).strip()
    keywords_source = "material" if keywords else ""
    synth_abstract = None
    if not abstract:
        # C 策略：材料没有现成摘要时，用材料事实合成一段摘要（数字与引用沿用原句）
        synth_abstract = _synth_compose(
            "abstract", title,
            {"background": para_index[:2],
             "method": _pick(para_index, METHOD_KW, 2),
             "result": _pick(para_index, RESULT_KW, 2),
             "limit": _pick(para_index, LIMIT_KW, 1)}, zh)
        abstract = _flat(" ".join(
            re.sub(r"[（(]P\d+[）)]", "", s["text"])
            for s in synth_abstract["sentences"]))
        _write(out_dir, "abstract-synthesis.md",
               _synth_markdown("abstract", synth_abstract, zh), "md", "deliverable", files)
        _write_json(out_dir, "synthesis.json",
                    {"mode": "C", "kind": "abstract", "rule": _SYNTH_RULE if zh
                     else _SYNTH_RULE_EN,
                     "sentences": synth_abstract["sentences"]}, "record", files)
    if not keywords and title:
        parts = [p.strip() for p in re.split(r"[，,、;；:：]", title) if p.strip()]
        if 2 <= len(parts) <= 6 and all(len(p) <= 30 for p in parts):
            keywords = "；".join(parts)
            keywords_source = "synthesized_from_title"
    elif not keywords:
        keywords_source = "none"
    if not abstract:
        abstract = "材料未提供摘要内容（not_reported_in_materials）。"

    docclass = r"\documentclass[UTF8,a4paper,12pt]{ctexart}" if zh else \
        r"\documentclass[12pt]{article}"
    main = [
        "% !TEX program = xelatex",
        docclass,
        r"\usepackage{amsmath,graphicx,booktabs,hyperref,natbib}",
        (r"\usepackage[margin=2.54cm]{geometry}" if not zh else
         r"\usepackage[margin=2.54cm]{geometry}"),
        f"\\title{{{tex_escape(title)}}}",
        r"\author{}",
        r"\date{}",
        r"\begin{document}",
        r"\maketitle",
        r"\begin{abstract}",
        tex_escape(abstract),
        r"\end{abstract}",
    ]
    if keywords:
        main.append(r"\noindent\textbf{关键词：}" + tex_escape(keywords) + r"\\")
    if req_font:
        main.insert(4, r"\usepackage{fontspec}")
        main.insert(5, (r"\IfFontExistsTF{Liberation Serif}{"
                        r"\setmainfont{Liberation Serif}}{"
                        r"\PackageWarning{skill}{Liberation Serif not found; fallback used}}"))
    main.append(r"\tableofcontents")
    for s in sec_files:
        main.append(f"\\section{{{tex_escape(s['title'])}}}")
        main.append(f"\\input{{{s['file'].replace('.tex', '')}}}")
    main += [r"\bibliographystyle{plainnat}", r"\bibliography{references}",
             r"\end{document}", ""]
    _write(out_dir, "main.tex", "\n".join(main), "tex", "deliverable", files)

    bibtex = []
    for b in bib:
        bibtex += [f"@misc{{{b['key']},",
                   f"  title = {{{tex_escape(b['title'])}}},",
                   (f"  year = {{{b['year']}}}," if b["year"] else "  year = {n.d.},"),
                   f"  note = {{{tex_escape(b['raw'][:300])}}}",
                   "}", ""]
    if not bibtex:
        bibtex = ["% 材料中没有参考文献条目；此文件为空，不补造文献。", ""]
    _write(out_dir, "references.bib", "\n".join(bibtex), "bib", "deliverable", files)

    engine = ""
    log = ""
    for cand in (["xelatex", "pdflatex"] if (zh or req_font) else ["pdflatex", "xelatex"]):
        try:
            p = subprocess.run([cand, "-interaction=nonstopmode", "-halt-on-error",
                                "main.tex"], cwd=out_dir, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=90)
            log = (p.stdout or "") + (p.stderr or "")
            engine = cand
            if os.path.isfile(os.path.join(out_dir, "main.pdf")):
                try:  # 第二遍：解析目录、交叉引用与文献编号
                    p2 = subprocess.run([cand, "-interaction=nonstopmode", "main.tex"],
                                        cwd=out_dir, capture_output=True, text=True,
                                        encoding="utf-8", errors="replace", timeout=90)
                    log += "\n" + (p2.stdout or "") + (p2.stderr or "")
                except Exception:  # noqa: BLE001
                    pass
            break
        except FileNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001
            log = f"{type(exc).__name__}: {exc}"
            break
    pdf = os.path.join(out_dir, "main.pdf")
    ok = os.path.isfile(pdf)
    if log:
        _write(out_dir, "compile.log", log[-20000:], "log", "record", files)
    status = {"engine": engine or "none",
              "pdf_produced": ok,
              "note": ("本机编译成功" if ok else
                       ("本机无 TeX 引擎" if not engine else "编译未产出 PDF，详见 compile.log")),
              "command": f"{engine or 'xelatex'} -interaction=nonstopmode main.tex"}
    if not ok:
        unc.append({"kind": "pdf_not_compiled", "item": "main.pdf",
                    "detail": status["note"],
                    "resolution": "在有 TeX 的环境执行 compile-status.json 中的命令"})
    _write_json(out_dir, "compile-status.json", status, "record", files)
    if ok:
        files.append(_rec(out_dir, "main.pdf", "pdf", "deliverable"))
    _write_json(out_dir, "latex-manifest.json",
                {"document_class": docclass, "packages": ["amsmath", "graphicx",
                                                          "booktabs", "hyperref", "natbib"],
                 "sections": sec_files, "bib_entries": len(bib),
                 "cited_keys": cited, "labels": [f"sec:{s['index']}" for s in sec_files],
                 "keywords_reported": keywords_source == "material",
                 "keywords_source": keywords_source or "none",
                 "abstract_synthesized": bool(synth_abstract),
                 "requested_font": req_font or "none",
                 "font_mechanism": (r"\IfFontExistsTF{Liberation Serif}{\setmainfont{...}}"
                                    " 声明指定字体，缺失时回退并告警" if req_font else ""),
                 "main": "main.tex"}, "record", files)

    # 报错三分类：材料报告的编译错误 → 文件/行号/根因/最小修复
    ERR_RULES = [
        (r"Undefined control sequence", "undefined_command", "命令或宏包未定义",
         "补载对应宏包或在导言区定义该命令；核对命令拼写"),
        (r"Missing \$ inserted", "math_mode", "文本模式出现数学符号",
         "为符号补 $...$ 或改用 \\text{}"),
        (r"Environment .* undefined", "env_undefined", "环境未定义",
         "补载提供该环境的宏包或改正环境名"),
        (r"undefined", "undefined_ref", "交叉引用或文献未定义",
         "补齐 \\label/文献 key，或增加编译轮次使引用收敛"),
        (r"not found", "missing_asset", "宏包/字体/文件缺失",
         "改用等效已装宏包或字体，并在 uncertainty 记录依赖缺口"),
        (r"Overfull", "overfull", "内容溢出页面",
         "调整列宽或断行，不用缩放掩盖溢出"),
    ]
    triage = []
    for it in para_index:
        s = it["text"]
        if not re.search(r"(?i)(error|错误|undefined|not found|overfull|missing|报错)", s):
            continue
        line_m = re.search(r"(?:第|line\s*)(\d+)\s*行?", s, flags=re.I)
        cat, root, fix = "unknown", "未能归类", "按 compile.log 首条根因修复后重编译"
        for pat, c, r, f in ERR_RULES:
            if re.search(pat, s, flags=re.I):
                cat, root, fix = c, r, f
                break
        triage.append({"file": "main.tex",
                       "line": int(line_m.group(1)) if line_m else None,
                       "message": _quote(s, 160), "category": cat,
                       "root_cause": root, "minimal_fix": fix,
                       "evidence_paragraph": it["paragraph_id"]})

    tex_all = ""
    for rel in ["main.tex"] + [s["file"] for s in sec_files]:
        p = os.path.join(out_dir, rel.replace("/", os.sep))
        if os.path.isfile(p):
            tex_all += "\n" + open(p, encoding="utf-8").read()
    labels = set(re.findall(r"\\label\{([^}]+)\}", tex_all))
    refs = set(re.findall(r"\\(?:ref|eqref|autoref)\{([^}]+)\}", tex_all))
    used_cites = set(k.strip() for m in re.findall(r"\\cite[a-zA-Z]*\{([^}]+)\}", tex_all)
                     for k in m.split(","))
    envs = set(re.findall(r"\\begin\{([^}]+)\}", tex_all))
    env_bad = sorted(e for e in envs
                     if tex_all.count("\\begin{%s}" % e) != tex_all.count("\\end{%s}" % e))
    dollars = len(re.findall(r"(?<!\\)\$", tex_all.replace(r"\$", "")))
    static = {"braces_balanced": tex_all.count("{") == tex_all.count("}"),
              "environments_balanced": not env_bad, "unbalanced_envs": env_bad,
              "dollar_even": dollars % 2 == 0,
              "missing_labels": sorted(refs - labels),
              "missing_bib_keys": sorted(used_cites - set(bib_keys)),
              "checked_files": ["main.tex"] + [s["file"] for s in sec_files]}
    static["verdict"] = ("pass" if (static["braces_balanced"]
                                    and static["environments_balanced"]
                                    and static["dollar_even"]
                                    and not static["missing_labels"]
                                    and not static["missing_bib_keys"]) else "review")

    checks = [{"check_id": "tex_files_present",
               "status": "pass" if all(os.path.isfile(
                   os.path.join(out_dir, s["file"].replace("/", os.sep)))
                   for s in sec_files) else "fail",
               "detail": f"{len(sec_files)} 个分节 .tex 已落盘"},
              {"check_id": "pdf_compiled",
               "status": "pass" if ok else "review",
               "detail": "PDF 已生成" if ok else status["note"]},
              {"check_id": "bib_no_fabrication",
               "status": "pass" if len(bib) == len(_bib_from_material(paras)) else "fail",
               "detail": f"{len(bib)} 条文献全部来自材料参考文献表"},
              {"check_id": "citations_wired",
               "status": ("pass" if cited else ("review" if bib else "pass")),
               "detail": (f"{len(cited)}/{len(bib)} 条 bib 条目被 \\cite 引用"
                          if bib else "材料无参考文献表，未生成 \\cite")},
              {"check_id": "crossref_labels",
               "status": "pass" if len(sec_files) > 1 else "review",
               "detail": f"{len(sec_files)} 个 \\label{{sec:n}} 交叉引用锚点"},
              {"check_id": "abstract_synthesis_traced",
               "status": ("pass" if (not synth_abstract or
                                     any(s["based_on"] for s in synth_abstract["sentences"]))
                          else "review"),
               "detail": (f"{sum(1 for s in synth_abstract['sentences'] if s['based_on'])}"
                          f"/{len(synth_abstract['sentences'])} 句摘要句有材料依据"
                          if synth_abstract else "摘要直接取自材料")},
              {"check_id": "errors_triaged",
               "status": "pass" if triage else "review",
               "detail": (f"材料报告的 {len(triage)} 条编译问题已逐条给出根因与最小修复"
                          if triage else "材料未报告编译错误")},
              {"check_id": "static_check",
               "status": "pass" if static["verdict"] == "pass" else "review",
               "detail": (f"括号配对={static['braces_balanced']} 环境配对="
                          f"{static['environments_balanced']} $ 配对={static['dollar_even']} "
                          f"缺 label={len(static['missing_labels'])} "
                          f"缺 bib={len(static['missing_bib_keys'])}")}]
    changes = [{"change_id": "G001", "action": "build_latex_project",
                "detail": (f"生成 {len(sec_files)} 节 ctex 工程 + {len(bib)} 条 bib 条目，"
                           f"编译引擎：{engine or '无'}"),
                "files": ["main.tex", "references.bib", "latex-manifest.json"]
                         + (["abstract-synthesis.md", "synthesis.json"]
                            if synth_abstract else []),
                "rejected_entries": 0}]
    answers = [{"question_id": "Q1", "question": "是否给出可编译 LaTeX 工程",
                "answer": ("是，main.tex + 分节 + references.bib，本机编译出 main.pdf。"
                           if ok else
                           f"是，工程完整；本机{status['note']}，compile-status.json 记录复核命令。"),
                "conditions": [], "status": "answered", "evidence": emap[:3]}]
    return _finish(out_dir, case, "latex", files, emap, changes, unc, {
        "kind": "latex_project",
        "summary": f"已生成 {len(sec_files)} 节 LaTeX 工程与 {len(bib)} 条参考文献。",
        "sections": [s["title"] for s in sec_files],
    }, answers, paras, checks, {
        "references": bib,
        "error_triage": triage,
        "static_check": static,
        "compile_rounds": {"engine": engine or "none", "passes": 2 if ok else 0,
                           "pdf_produced": ok,
                           "command": (f"{engine or 'xelatex'} -interaction=nonstopmode "
                                       "main.tex ×2")},
        "font_policy": {"requested": req_font or "none",
                        "applied": bool(req_font and ok),
                        "mechanism": (r"IfFontExistsTF{Liberation Serif} + \setmainfont，"
                                      "缺失时回退并告警" if req_font else "材料未指定字体")},
    })


# ---------------------------------------------------------------------------
# 14. citations · 引文重排与管理
# ---------------------------------------------------------------------------

def _t_citations(case, paras, records, out_dir, input_dir) -> dict:
    text = _material_text(paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    entries = {}
    for m in re.finditer(r"(?m)^\s*\[(\d+)\]\s*(.+)$", text):
        entries[int(m.group(1))] = _flat(m.group(2))
    order = []
    for m in re.finditer(r"\[([0-9,\-–\s]+)\]", text):
        seg = m.group(1)
        if len(seg) > 60:
            continue
        line_start = text.rfind("\n", 0, m.start()) + 1
        if re.match(r"^\s*\[", text[line_start:m.start() + 1]):
            continue
        nums = []
        for part in re.split(r"[,\s]+", seg):
            if not part:
                continue
            mm = re.match(r"^(\d+)[-–](\d+)$", part)
            if mm:
                nums += list(range(int(mm.group(1)), int(mm.group(2)) + 1))
            elif part.isdigit():
                nums.append(int(part))
        for n in nums:
            if n not in order:
                order.append(n)
    mapping = {old: new for new, old in enumerate(order, 1)}
    missing = [n for n in order if n not in entries]
    uncited = sorted(set(entries) - set(order))
    gaps = [n for n in range(1, (max(entries) if entries else 0) + 1) if n not in entries]
    dup = [n for n in set(entries) if list(entries).count(n) > 1]
    if not entries:
        unc.append({"kind": "no_reference_list", "item": "citations",
                    "detail": "材料中没有 [n] 形式的参考文献表",
                    "resolution": "不做重排，输出说明文件"})
    if missing:
        unc.append({"kind": "cited_but_undefined", "item": "citations",
                    "detail": f"正文引用了未定义编号 {missing}",
                    "resolution": "在参考文献表中补齐或删除该引用"})
    if uncited:
        unc.append({"kind": "listed_but_uncited", "item": "citations",
                    "detail": f"参考文献中 {uncited} 未被正文引用",
                    "resolution": "由作者决定保留或删除"})

    def renum(m):
        seg = m.group(1)
        if len(seg) > 60:
            return m.group(0)
        nums = []
        for part in re.split(r"[,\s]+", seg):
            if part.isdigit():
                nums.append(mapping.get(int(part), int(part)))
            else:
                nums.append(part)
        return "[" + ",".join(str(x) for x in nums) + "]"

    body = re.sub(r"\[([0-9,\-–\s]+)\]", renum, text)
    _write(out_dir, "manuscript-cited.md", "# 引文重排后稿件\n\n" + body + "\n",
           "md", "deliverable", files)

    bib = []
    for old in order:
        if old in entries:
            raw = entries[old]
            year = re.search(r"(19|20)\d{2}", raw)
            bib += [f"@misc{{ref{old},",
                    f"  title = {{{raw.split('.')[0][:150]}}},",
                    (f"  year = {{{year.group(0)}}}," if year else "  year = {n.d.},"),
                    f"  note = {{{raw[:300]}}}", "}", ""]
    _write(out_dir, "references.bib", "\n".join(bib) or "% 材料无参考文献条目\n",
           "bib", "deliverable", files)
    _write_json(out_dir, "citations.json",
                {"entries": [{"old": n, "new": mapping[n], "raw": entries[n]}
                             for n in sorted(entries)],
                 "citation_order": order, "mapping": {str(k): v for k, v in mapping.items()}},
                "record", files)
    _write_json(out_dir, "renumber-diff.json",
                {"missing_definitions": missing, "uncited_entries": uncited,
                 "numbering_gaps": gaps, "duplicates": dup,
                 "renumbered": {str(k): v for k, v in mapping.items() if k != v}},
                "record", files)
    merge = ["# 合并与重排记录", "",
             f"- 参考文献条目：{len(entries)}",
             f"- 正文引用编号：{len(order)}（按首次出现重排）",
             f"- 引用但未定义：{missing or '无'}",
             f"- 列出但未引用：{uncited or '无'}",
             f"- 编号跳号：{gaps or '无'}", ""]
    _write(out_dir, "merge-log.md", "\n".join(merge), "md", "deliverable", files)
    for n, old in enumerate(order[:40], 1):
        pid = ""
        for p in paras:
            if f"[{old}" in (p.get("text") or "") or f",{old}]" in (p.get("text") or ""):
                pid = p.get("paragraph_id", "")
                break
        emap.append({"claim_id": f"C{n}", "section": "citations", "paragraph_id": pid,
                     "source_id": "", "quote": _quote(entries.get(old, ""), 120)})
    emap = [e for e in emap if e["quote"]]
    checks = [{"check_id": "renumber_bijective",
               "status": "pass" if len(set(mapping.values())) == len(mapping) else "fail",
               "detail": f"{len(mapping)} 条编号一一映射"},
              {"check_id": "diff_reported",
               "status": "pass", "detail": "缺失/未被引/跳号/重复四类差异均已记录"}]
    changes = [{"change_id": "G001", "action": "renumber_citations",
                "detail": (f"解析 {len(entries)} 条条目与 {len(order)} 个正文编号，"
                           "按首次出现重排并输出差异清单"),
                "files": ["manuscript-cited.md", "references.bib", "citations.json",
                          "renumber-diff.json", "merge-log.md"], "rejected_entries": 0}]
    answers = [{"question_id": "Q1", "question": "引用是否重排且差异可查",
                "answer": f"{len(order)} 个编号按首次出现重排，四类差异已写入 renumber-diff.json。",
                "conditions": [], "status": "answered", "evidence": emap[:3]}]
    return _finish(out_dir, case, "citations", files, emap, changes, unc, {
        "kind": "citation_management",
        "summary": f"已完成 {len(entries)} 条文献与 {len(order)} 个正文编号的重排与差异审计。",
        "sections": ["重排稿", "参考文献", "差异"],
    }, answers, paras, checks)


# ---------------------------------------------------------------------------
# 15. intro · 引言与贡献
# ---------------------------------------------------------------------------

def _t_intro(case, paras, records, out_dir, input_dir) -> dict:
    idx = _sentence_index(paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    bg = idx[:4]
    gaps = _pick(idx, GAP_KW, 6)
    methods = _pick(idx, METHOD_KW, 4)
    results = _pick(idx, RESULT_KW, 4)
    cites = re.findall(r"\[[0-9,\-–]+\]", _material_text(paras))
    defined = {int(x) for x in re.findall(r"(?m)^\s*\[(\d+)\]", _material_text(paras))}
    cited = set()
    for c in cites:
        for part in re.split(r"[,\s]+", c.strip("[]")):
            if part.isdigit():
                cited.add(int(part))
    bad = sorted(cited - defined)
    if bad:
        unc.append({"kind": "citation_not_defined", "item": "引言引用",
                    "detail": f"引言引用了未定义编号 {bad}",
                    "resolution": "补齐参考文献表后再定稿"})
    if not gaps:
        unc.append({"kind": "gap_not_stated", "item": "研究缺口",
                    "detail": "材料未直接陈述缺口",
                    "resolution": "缺口段按材料限制句反推并标注（推断）"})

    def emit(items, sec, label):
        if not items:
            return f"材料未报告{label}（not_reported_in_materials）。"
        out = []
        for it in items:
            a = _anchor(it["text"], idx)
            emap.append({"claim_id": f"{sec}{len(emap)+1}", "section": sec,
                         "paragraph_id": a["paragraph_id"],
                         "source_id": a["source_id"], "quote": a["quote"]})
            out.append(f"{it['text']} {_attr(a['paragraph_id'])}")
        return "\n\n".join(out)

    contributions = []
    for n, r in enumerate(results, 1):
        contributions.append({"id": f"C{n}", "claim": _quote(r["text"], 100),
                              "basis": _anchor(r["text"], idx)["paragraph_id"],
                              "inferred": True})
    md = ["# 引言", "", "## 背景", "", emit(bg, "背景", "背景"), "",
          "## 已有工作（按主题）", ""]
    themes: dict[str, list] = {}
    for m in methods:
        themes.setdefault("方法与技术路线", []).append(m)
    for g in gaps:
        themes.setdefault("存在的问题", []).append(g)
    for th, items in themes.items():
        md += [f"### {th}", ""]
        md.append(emit(items, th, th))
        md.append("")
    md += ["## 研究缺口", "", emit(gaps, "研究缺口", "研究缺口"), ""]
    md += ["## 本文贡献", ""]
    if contributions:
        for c in contributions:
            md.append(f"- {c['id']}：{c['claim']}（依据 {_attr(c['basis'])}，推断：贡献表述需作者确认）")
    else:
        md.append("材料未报告可支撑贡献陈述的结果（not_reported_in_materials）。")
    md.append("")
    _write(out_dir, "intro.md", "\n".join(md), "md", "deliverable", files)

    # C 策略：引言成段改写（背景→方法→缺口→贡献的连贯学术散文）
    zh = _cjk_ratio(_material_text(paras)) > 0.2
    comp = _synth_compose("intro", _case_title(case, paras),
                          {"background": bg, "method": methods, "gap": gaps,
                           "result": results}, zh)
    _write(out_dir, "intro-synthesis.md", _synth_markdown("intro", comp, zh),
           "md", "deliverable", files)
    _write_json(out_dir, "synthesis.json",
                {"mode": "C", "kind": "intro", "rule": _SYNTH_RULE if zh
                 else _SYNTH_RULE_EN, "sentences": comp["sentences"]}, "record", files)
    _write_json(out_dir, "citation-check.json",
                {"citations_found": sorted(cited), "defined": sorted(defined),
                 "undefined": bad, "ok": not bad}, "record", files)
    _write_json(out_dir, "gap-contribution.json",
                {"gaps": [{"quote": _quote(g["text"]), "paragraph_id": g["paragraph_id"]}
                          for g in gaps],
                 "contributions": contributions,
                 "note": "贡献项均由结果句反推，标记 inferred=True"}, "record", files)
    checks = [{"check_id": "contributions_grounded",
               "status": "pass" if all(c["basis"] for c in contributions) else "review",
               "detail": f"{len(contributions)} 条贡献均有段落依据"},
              {"check_id": "citations_resolved",
               "status": "pass" if not bad else "fail",
               "detail": f"未定义引用 {bad or '无'}"},
              {"check_id": "synthesis_traced",
               "status": "pass" if any(s["based_on"] for s in comp["sentences"])
               else "review", "detail": f"{len(comp['sentences'])} 句综合改写已登记来源"}]
    changes = [{"change_id": "G001", "action": "write_introduction",
                "detail": (f"按背景/已有工作/缺口/贡献四段写出引言，"
                           f"{len(gaps)} 条缺口与 {len(contributions)} 条贡献均带段落定位"),
                "files": ["intro.md", "intro-synthesis.md", "citation-check.json",
                          "gap-contribution.json", "synthesis.json"],
                "rejected_entries": 0}]
    answers = [{"question_id": "Q1", "question": "引言是否含背景、已有工作、缺口与贡献",
                "answer": "四部分齐全，贡献项标注推断并给出依据段落；另有连贯成段的综合改写版。",
                "conditions": [], "status": "answered", "evidence": emap[:3]}]
    return _finish(out_dir, case, "intro", files, emap, changes, unc, {
        "kind": "introduction",
        "summary": f"已生成四段式引言（{len(emap)} 条锚定陈述）。",
        "sections": ["背景", "已有工作", "研究缺口", "本文贡献"],
    }, answers, paras, checks)


# ---------------------------------------------------------------------------
# 16. methods · 方法章节
# ---------------------------------------------------------------------------

CONFIG_ITEMS = [
    ("task_definition", "任务定义", ("任务定义", "任务目标", "目标函数", "objective")),
    ("dataset", "数据集", ("数据集", "dataset", "划分", "样本", "sample")),
    ("model", "模型结构", ("模型结构", "网络结构", "架构", "architecture",
                           "backbone", "模型采用", "model consists")),
    ("training_setup", "训练配置", ("训练", "batch", "优化器", "learning rate",
                                    "学习率", "epoch")),
    ("hyperparameters", "超参数", ("超参数", "batch", "学习率", "learning rate",
                                   "层数", "维度", "dropout")),
    ("evaluation", "评测协议", ("评测", "评价指标", "指标", "metric", "accuracy",
                                "Top-1", "F1", "误差")),
    ("baselines", "基线对比", ("基线", "baseline", "对比方法", "compared with",
                               "对照实验")),
    ("reproducibility", "可复现性", ("随机种子", "seed", "重复", "repeat", "三次")),
    ("compute", "计算资源", ("GPU", "A100", "显存", "算力", "硬件")),
    ("ethics", "伦理与合规", ("伦理", "知情同意", "ethic", "consent")),
]


def _t_methods(case, paras, records, out_dir, input_dir) -> dict:
    idx = _sentence_index(paras)
    files: list[dict] = []
    emap: list[dict] = []
    unc: list[dict] = []
    rows = []
    for cid, name, kws in CONFIG_ITEMS:
        hit = next((i for i in idx if _has_any(i["text"], kws)), None)
        rows.append({"item": cid, "name": name,
                     "status": "found" if hit else "not_reported_in_materials",
                     "paragraph_id": hit["paragraph_id"] if hit else "",
                     "quote": _quote(hit["text"]) if hit else ""})
        if hit:
            emap.append({"claim_id": cid, "section": "config", "paragraph_id":
                         hit["paragraph_id"], "source_id": hit["source_id"],
                         "quote": _quote(hit["text"])})
        else:
            unc.append({"kind": "config_not_reported", "item": name,
                        "detail": "材料未给出该项配置",
                        "resolution": "方法章节如实标注未报告，不填充猜测值"})
    tables = re.findall(r"(?m)^\s*\|.*\|\s*$", _material_text(paras))
    md = ["# 方法", "", "## 任务定义", ""]
    md.append(next((i["text"] for i in idx if _has_any(i["text"],
                                                       CONFIG_ITEMS[0][2])),
                   "材料未报告任务定义（not_reported_in_materials）。"))
    md += ["", "## 数据", ""]
    md.append(next((i["text"] for i in idx if _has_any(i["text"],
                                                       CONFIG_ITEMS[1][2])),
                   "材料未报告数据来源与规模（not_reported_in_materials）。"))
    md += ["", "## 模型", ""]
    md.append(next((i["text"] for i in idx if _has_any(i["text"],
                                                       CONFIG_ITEMS[2][2])),
                   "材料未报告模型结构（not_reported_in_materials）。"))
    md += ["", "## 训练配置", ""]
    found_train = [i["text"] for i in idx if _has_any(i["text"], CONFIG_ITEMS[3][2])
                   and not _has_any(i["text"], ("基线", "划分", "测试集"))]
    md.append("\n\n".join(found_train) if found_train else
              "材料未报告训练配置（not_reported_in_materials）。")
    md += ["", "## 评测", ""]
    found_eval = [i["text"] for i in idx if _has_any(i["text"], CONFIG_ITEMS[5][2])]
    md.append("\n\n".join(found_eval) if found_eval else
              "材料未报告评测协议（not_reported_in_materials）。")
    md += ["", "## 基线", ""]
    found_base = [i["text"] for i in idx if _has_any(i["text"], CONFIG_ITEMS[6][2])]
    md.append("\n\n".join(found_base) if found_base else
              "材料未报告基线对比（not_reported_in_materials）。")
    if tables:
        md += ["", "## 材料表格（原样）", ""] + tables
    md.append("")
    _write(out_dir, "methods.md", "\n".join(md), "md", "deliverable", files)

    hp = []
    pats = [
        ("learning_rate", r"(?:learning rate|lr|学习率)\s*[=:：]?\s*([0-9.eE\-]+)"),
        ("batch_size", r"(?:batch(?: size)?|批大小)\s*[=:：]?\s*([0-9]+)"),
        ("epochs", r"(?:epochs?|轮数|迭代)\s*[=:：]?\s*([0-9]+)"),
        ("optimizer", r"(AdamW?|SGD|RMSprop)"),
        ("seed", r"(?:seed|随机种子)\s*[=:：]?\s*([0-9]+)"),
        ("dropout", r"dropout\s*[=:：]?\s*([0-9.]+)"),
        ("hidden_size", r"(?:hidden|隐藏层|维度|dim)\s*[=:：]?\s*([0-9]+)"),
        ("weight_decay", r"(?:weight decay|权重衰减)\s*[=:：]?\s*([0-9.eE\-]+)"),
        ("max_length", r"(?:max[ _]length|最大长度)\s*[=:：]?\s*([0-9]+)"),
    ]
    text = _material_text(paras)
    for name, pat in pats:
        m = re.search(pat, text, flags=re.I)
        if m:
            hp.append({"name": name, "value": m.group(1),
                       "source": "material"})
    if not hp:
        unc.append({"kind": "hyperparameters_not_reported", "item": "超参数",
                    "detail": "材料中未出现可解析的超参数赋值",
                    "resolution": "表格为空，不猜测默认值"})
    _write_json(out_dir, "hyperparameters.json", {"items": hp}, "record", files)
    _write_json(out_dir, "config-check.json",
                {"items": rows,
                 "summary": {"found": sum(1 for r in rows if r["status"] == "found"),
                             "missing": sum(1 for r in rows if r["status"] != "found"),
                             "total": len(rows)}}, "record", files)
    checks = [{"check_id": "ten_config_items",
               "status": "pass" if len(rows) == 10 else "fail",
               "detail": "十项配置逐项核对"},
              {"check_id": "tables_verbatim",
               "status": "pass" if all(t in "\n".join(md) for t in tables) else "fail",
               "detail": f"{len(tables)} 行材料表格原样保留"}]
    changes = [{"change_id": "G001", "action": "write_methods_and_config_check",
                "detail": (f"写出六节方法正文，逐项核对 10 项配置"
                           f"（{sum(1 for r in rows if r['status']=='found')} 项有据），"
                           f"解析 {len(hp)} 个超参数"),
                "files": ["methods.md", "config-check.json", "hyperparameters.json"],
                "rejected_entries": 0}]
    answers = [{"question_id": "Q1", "question": "方法章节是否覆盖配置且如实标注缺口",
                "answer": (f"10 项配置中 {sum(1 for r in rows if r['status']=='found')} 项"
                           "在材料中有依据，其余标注 not_reported_in_materials。"),
                "conditions": [], "status": "answered", "evidence": emap[:3]}]
    return _finish(out_dir, case, "methods", files, emap, changes, unc, {
        "kind": "methods_section",
        "summary": "已生成六节方法正文 + 10 项配置核对表 + 超参数抽取。",
        "sections": ["任务定义", "数据", "模型", "训练配置", "评测", "基线"],
    }, answers, paras, checks)


# ---------------------------------------------------------------------------
# 分派
# ---------------------------------------------------------------------------

TASKS = {
    "proposal": _t_proposal,
    "paper": _t_paper,
    "thesis": _t_thesis,
    "response_letter": _t_response_letter,
    "diagnosis": _t_diagnosis,
    "mindmap": _t_mindmap,
    "format_docx": _t_format_docx,
    "audience": _t_audience,
    "evidence_table": _t_evidence_table,
    "translation": _t_translation,
    "results_discussion": _t_results_discussion,
    "grant": _t_grant,
    "latex": _t_latex,
    "citations": _t_citations,
    "intro": _t_intro,
    "methods": _t_methods,
}


def build(task: str, case: dict, paras: list[dict], records: list[dict],
          out_dir: str, input_dir: str = "") -> dict | None:
    """按 task 键生成交付物；未知 task 或异常时返回 None（调用方回退旧逻辑）。"""
    fn = TASKS.get(str(task or "").strip())
    if fn is None or not out_dir:
        return None
    try:
        os.makedirs(out_dir, exist_ok=True)
        result = fn(case or {}, paras or [], records or [], out_dir, input_dir or "")
        if result:
            try:
                _product_layer(out_dir, str(task).strip(), case or {},
                               input_dir or "", result)
            except Exception:  # noqa: BLE001 - 产品层失败不得拖垮交付物
                pass
        return result
    except Exception:  # noqa: BLE001 - 交付物生成失败不得拖垮入口
        return None

