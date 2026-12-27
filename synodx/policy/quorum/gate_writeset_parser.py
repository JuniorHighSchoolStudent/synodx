"""Pure L2 writeset parser extracted from dispatch_governance_gate."""

import re

from pathlib import Path



_EN_NEG = r"(?:do\s+not|don't|never|must\s+not|cannot)"
_EN_WRITE_ACTIVE = r"(?:edit|modify|touch|change|write|create|delete|add)"
_EN_WRITE_PASSIVE = r"be\s+(?:edited|modified|touched|changed|written|created|deleted|added)"
_ZH_NEG = r"(?:不要|不得|严禁|禁止|切勿|不可|勿|不允许|不能)"
_ZH_WRITE = r"(?:修改|编辑|改动|触碰|更改|写入|创建|删除|新增|添加)"
_NEG = rf"(?:{_EN_NEG}|{_ZH_NEG})"
_WRITE = rf"(?:{_EN_WRITE_ACTIVE}|{_EN_WRITE_PASSIVE}|{_ZH_WRITE})"
_py_ref = lambda token: (hit.group(0) if (hit := re.search(r"(?:^|(?<=[\s/:：]))(?:synodx|tests)/[^`\n]+\.py$", token)) else token)
_DENY_RE = re.compile(
    rf"(?:{_EN_NEG}\s+(?:{_EN_WRITE_ACTIVE}|{_EN_WRITE_PASSIVE})"
    rf"|(?:reference|review|audit)\s+only|read[- ]only|只读"
    rf"|{_ZH_NEG}\s*{_ZH_WRITE}|仅作参考"
    rf"|no\s+(?:edits?|changes?|modifications?|writes?)\b"
    rf"|(?:edits?|changes?|modifications?|writes?)\s+(?:are\s+)?not\s+(?:permitted|allowed|authorized)"
    rf"|not\s+(?:authorized|permitted|allowed)|revoked|prohibited|forbidden|excluding)",
    re.I,
)
_POS_HDR_RE = re.compile(r"^(?:##+[ \t]*(?:\d+\.[ \t]*)?|[-*][ \t]+\*\*[ \t]*)(?:Exclusive Write Set|Allowed Write Set|背景与独占写集|独占写集)(?:[ \t]*(?:\((?:ONLY\b|仅限)[^()\n]*\)|（(?=[^）\n]*(?:仅限|仅允许|仅需))[^（）\n]*）))?(?:\*\*)?[ \t]*(?::(?:[ \t]*`[^`\n]+\.py`)?)?[ \t]*$", re.I)
_SECT_DENY_RE = re.compile(
    rf"(?:read[- ]only|只读|(?:reference|review|audit)\s+only|仅作参考"
    rf"|{_NEG}\s*{_WRITE}(?!\s*(?:(?:any\s+)?other\b|任何|其他|其它))"
    rf"|no\s+(?:edits?|changes?|modifications?|writes?)\b"
    rf"|(?:edits?|changes?|modifications?|writes?)\s+(?:are\s+)?not\s+(?:permitted|allowed|authorized)"
    rf"|not\s+(?:authorized|permitted|allowed)|revoked|prohibited|forbidden|excluding)",
    re.I,
)
_STANDALONE_OUTSIDE_DENY_RE = re.compile(
    rf"^(?:{_EN_NEG}\s+"
    rf"(?:{_EN_WRITE_ACTIVE}(?:\s*(?:or|and|/)\s*)?)+"
    rf"\s*(?:any\s+|all\s+)?(?:files?|paths?|modules?|directories)\s+(?:outside|beyond)\s+"
    rf"(?:this|the)\s+(?:(?:exclusive|allowed)\s+)?(?:write[- ]?set|scope|list)\s*[.!]?|"
    rf"{_ZH_NEG}\s*"
    rf"(?:{_ZH_WRITE}(?:\s*(?:或|和|/|、)\s*)?)+"
    rf"(?:任何\s*|所有\s*)?(?:(?:本|该|此)?(?:独占写集|允许写集|写集|列表|范围)(?:之)?外|"
    rf"超出(?:本|该|此)?(?:独占写集|允许写集|写集|范围))(?:的)?"
    rf"(?:任何|所有)?(?:文件|路径|模块|目录)?\s*[。！]?)$",
    re.I,
)
_PY_TOKEN_PAT = (
    r"(?:(?!\.py(?![A-Za-z0-9]|_[A-Za-z0-9]))[^\s`\"',，、;；:：。!！()（）\[\]【】\u4e00-\u9fff/])"
    r"(?:(?!\.py(?![A-Za-z0-9]|_[A-Za-z0-9]))[^\s`\"',，、;；:：。!！()（）\[\]【】\u4e00-\u9fff])*"
    r"\.py(?![A-Za-z0-9]|_[A-Za-z0-9])"
)
_PY_TOKEN_RE = re.compile(_PY_TOKEN_PAT, re.I)
_PY_REF_SCAN_RE = re.compile(rf"`([^`\n]*?[^\s`\n]+\.py)`|({_PY_TOKEN_PAT})", re.I)

_OTHER_ONLY_RE = re.compile(r"\b(?:any\s+)?other\s+(?:files?|paths?|modules?|directories)\b|(?:其他|其它|其余|列表外|写集外)[^\n。；;]*?(?:文件|路径|模块|目录)", re.I)
_ALLOWED_OBJ = (
    r"(?:(?:all|any|both|either|neither|every|none)(?:\s+of)?(?:\s+the)?\s+"
    r"(?:(?:two|three|four|five|six|seven|eight|nine|ten|\d+)\s+)?"
    r"(?:allowed|exclusive)(?:\s+[\w-]+){0,2}\s+(?:files?|paths?|modules?|items?)"
    r"|(?:the\s+)?(?:(?:two|three|four|five|six|seven|eight|nine|ten|\d+)\s+)?"
    r"(?:allowed|exclusive)(?:\s+[\w-]+){0,2}\s+(?:files|paths|modules|items))\b"
)
_ALL_DENY_RE = re.compile(
    r"\b(?:all|every|any|none)(?:\s+of)?(?:\s+the)?\s+(?:files?|paths?|modules?|items?)(?:\s+(?:listed|named|shown))?(?:\s+(?:above|below|here|in\s+this\s+(?:section|list)))?\b|\b(?:everything|all|anything)(?:\s+listed)?\s+(?:above|below|here|in\s+this\s+(?:section|list))\b|\b(?:above|these|listed)\s+(?:files?|paths?|modules?|items?)\b|(?:上述|以上|全部|所有)\s*(?:列出的?)?\s*(?:文件|路径|模块)|\bthis\s+(?:section|list|block|task|work\s+package)\b|(?:本节|本段|本列表)|\b(?:either|both|neither)(?:\s+of\s+the)?\s+(?:files?|paths?|modules?|items?)\b|\b(?:all|any|no)\s+(?:changes?|edits?|modifications?|writes?)\b|\b(?:section|list|workspace|repository|repo|tree)\s+is\s+read[- ]?only\b|\b(?:entire|whole|full)\s+(?:[\w-]+\s+){0,2}(?:write[- ]?set|section|list|block|scope)\b|\bthis\s+(?:[\w-]+\s+){0,2}write[- ]?set\b|\bwrite[- ]?set\s+is\s+(?:revoked|empty|closed|read[- ]?only|forbidden|prohibited)\b"
    rf"|\b(?:{_EN_WRITE_ACTIVE})\s+{_ALLOWED_OBJ}"
    rf"|\b{_ALLOWED_OBJ}\s+(?:are\s+read[- ]?only|(?:should|must|can)\s*not\s+be\s+(?:edited|modified|touched|changed|written|created|deleted)|(?:edited|modified|touched|changed|written|created|deleted))\b",
    re.I,
)
_CTX_PY_RE = re.compile(r"\([^()\n]*(?:\b(?:see|refer|context|example|e\.g\.|reference)\b|只读参考|参考)[^()\n]*\)|(?:,\s*|\s+)\b(?:including|such\s+as|for\s+example|e\.g\.|starting\s+with|beginning\s+with|especially|notably|specifically)\b[^.;\n]*|\b(?:see|refer\s+to)\s+`?[^\s`\n]+\.py`?(?:\s+for\s+\w+)?", re.I)
_RESTR_HDR_RE = re.compile(r"^#{2,6}[ \t]*(?:\d+\.[ \t]*)?(?:Write[- ]?Set\s+|File\s+|Path\s+|Scope\s+)?(Restrictions?|Prohibitions?|Forbidden(?:\s+(?:Files?|Paths?|Modules?|Scope))?|Read[- ]?Only(?:\s+(?:Files?|Paths?|Modules?|Scope))?|Revoked(?:\s+(?:Files?|Paths?|Modules?|Write[- ]?Set))?|Disallowed(?:\s+(?:Files?|Paths?|Modules?))?|Scope\s+(?:Constraints?|Limits?)|(?:写集|范围|文件)?(?:限制|禁止|只读|撤权))[ \t]*:?[ \t]*$", re.I)
_PURE_HDR_RE = re.compile(r"Prohibitions?|Forbidden|Read[- ]?Only|Revoked|Disallowed|禁止|只读|撤权", re.I)
_STANDALONE_OTHER_DENY_RE = re.compile(
    rf"^(?:{_EN_NEG}\s+"
    rf"(?:{_EN_WRITE_ACTIVE}(?:(?:\s*[,/]\s*(?:(?:or|and)\s+)?|\s+(?:or|and)\s+|\s+){_EN_WRITE_ACTIVE})*)\s+"
    rf"(?:any\s+|all\s+)?other\s+(?:files?|paths?|modules?|directories)"
    rf"(?:\s+(?:in\s+(?:this|the)\s+(?:repo(?:sitory)?|workspace|tree|project)"
    rf"|(?:outside|beyond)\s+(?:this|the)\s+(?:(?:exclusive|allowed)\s+)?(?:write[- ]?set|scope|list)))?\s*[.!]?"
    rf"|{_ZH_NEG}\s*"
    rf"(?:{_ZH_WRITE}(?:(?:\s*[、，,/]\s*(?:(?:或|和)\s*)?|\s*(?:或|和)\s*){_ZH_WRITE})*)\s*"
    rf"(?:任何\s*|所有\s*)?(?:其他|其它|其余|列表外|写集外)"
    rf"(?:的)?(?:(?:\s*(?:源|项目|组件|文档|文本|代码|测试|配置|业务|前端|后端|公共|通用|相关|临时|外部|内部|[A-Za-z][A-Za-z0-9_+#.-]{{0,11}}))\s*){{0,2}}"
    rf"(?:任何\s*|所有\s*)?(?:文件|路径|模块|目录)\s*[。！]?)$",
    re.I,
)

_BULLET_LINE_RE = re.compile(r"^[ \t]*(?:\d+\.|[-*])[ \t]+")

_NON_PY_REF_RE = re.compile(r"(?<![\w./-])(?:[\w.-]+/)+[\w./-]*|(?<![\w./-])[\w-]+\.(?!py\b)[A-Za-z][A-Za-z0-9]+\b", re.I)
_PLACEHOLDER_RE = re.compile(r"\b(?:None|N/A)\b|无", re.I)

def _extract_py_refs(text):
    clean = re.sub(r"[*~]+", "", text)
    refs = set()
    for bt, bare in _PY_REF_SCAN_RE.findall(clean):
        if bt:
            raw_parts = re.split(
                r"(?<=\.py)(?:\s*[,，、;；]\s*(?:(?:and|or)\s+|(?:和|或)\s*)?|\s+(?:and|or)\s+|\s*(?:和|或)\s*|\s+)",
                bt,
                flags=re.I,
            )
            parts = [
                re.sub(r"^(?:(?:and|or)\s+|(?:和|或)\s*)", "", p.strip(), flags=re.I).strip()
                for p in raw_parts
            ]
            parts = [p for p in parts if p]
            if len(parts) > 1 and all(p.lower().endswith(".py") for p in parts):
                for part in parts:
                    ptoks = _PY_TOKEN_RE.findall(part)
                    for tok in (ptoks if len(ptoks) > 1 else [part]):
                        refs.add(_py_ref(tok))
            else:
                tokens = _PY_TOKEN_RE.findall(bt)
                for tok in (tokens if len(tokens) > 1 else [bt]):
                    refs.add(_py_ref(tok))
        elif bare:
            lead = len(bare) - len(bare.lstrip("_"))
            for i in range(lead + 1):
                if cand := bare[i:]:
                    refs.add(_py_ref(cand))
    return refs
def _is_standalone_outside_deny(text):
    if not isinstance(text, str):
        return False
    norm = re.sub(r"[*_~]+", "", text)
    norm = re.sub(r"^[ \t]*(?:\d+\.|[-*])[ \t]+", "", norm).strip()
    norm = re.sub(r"\s+", " ", norm)
    if not norm:
        return False
    if _PY_TOKEN_RE.search(norm):
        return False
    body = norm[:-1] if norm.endswith((".", "!", "。", "！")) else norm
    if re.search(r"[,;，；。！？、]", body):
        return False
    if re.search(r"且|并|同时|以及|除了|另|还", norm):
        return False
    tokens = list(re.finditer(r"(?:write[- ]?set|scope|list)", norm, re.I))
    if tokens:
        tail = norm[tokens[-1].end():]
        if re.search(r"\b(?:or|and|nor|except|but|also)\b", tail, re.I):
            return False
        if re.sub(r"[\s.!。！]+$", "", tail):
            return False
    return bool(_STANDALONE_OUTSIDE_DENY_RE.match(norm))
def _top_py_bullets(lines):
    entries = [(i, m) for i, ln in enumerate(lines) if (m := re.match(r"^([ \t]*)(?:\d+\.|[-*])[ \t]+(.*)$", ln))]
    min_col = min((len(m.group(1).expandtabs(2)) for _, m in entries), default=0)
    tops, result, wipe = ([(i, m) for i, m in entries if len(m.group(1).expandtabs(2)) == min_col] if entries else []), set(), False
    for pos, (idx, b) in enumerate(tops):
        end = tops[pos + 1][0] if pos + 1 < len(tops) else len(lines)
        stmts = _logical_statements(lines[idx:end])
        pm = None if not stmts or _DENY_RE.search(stmts[0]) else re.match(r"^(?:(?:\u65b0\u589e|\u4fee\u6539|\u521b\u5efa|\u66f4\u65b0|add|create|edit|modify|update)\s*)?`([^`\n]*?[^\s`\n]+\.py)`", b.group(2), re.I)
        hit = bool(rel := (_py_ref(pm.group(1)) if pm is not None else "")) and not any(not _is_standalone_scope_reminder(cln) and _DENY_RE.search(cln) and ((not (mentioned := _extract_py_refs(cln))) or rel in mentioned or Path(rel).name in mentioned) for cln in _logical_statements(lines[idx + 1:end]))
        hit and result.add(rel)
        span_text = " ".join(stmts)
        exempt = bool(stmts) and all(_is_standalone_scope_reminder(s) for s in stmts)
        wipe = wipe or (not hit and not exempt and bool(_SECT_DENY_RE.search(span_text)) and not _extract_py_refs(span_text))
    return set() if wipe else result

def _is_standalone_other_deny(text):
    if not isinstance(text, str):
        return False
    norm = re.sub(r"[*_~]+", "", text)
    norm = re.sub(r"^[ \t]*(?:\d+\.|[-*])[ \t]+", "", norm).strip()
    norm = re.sub(r"\s+", " ", norm)
    if not norm or _PY_TOKEN_RE.search(norm):
        return False
    return bool(_STANDALONE_OTHER_DENY_RE.match(norm))
def _is_standalone_scope_reminder(text):
    return _is_standalone_outside_deny(text) or _is_standalone_other_deny(text)

def _strip_emphasis(line):
    m = _BULLET_LINE_RE.match(line)
    return (m.group(0) + re.sub(r"[*_~]+", "", line[m.end():])) if m else re.sub(r"[*_~]+", "", line)
def _join_raw_statements(lines):
    stmts = []
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        if (not stmts or _BULLET_LINE_RE.match(raw)
                or stmts[-1].endswith((".", "!", ";", "。", "！", "；"))
                or _is_standalone_scope_reminder(s)):
            stmts.append(s)
        else:
            stmts[-1] = f"{stmts[-1]} {s}"
    return stmts
def _logical_statements(lines):
    hdr0 = _strip_emphasis(lines[0]) if lines else ""
    if (len(lines) >= 2 and _BULLET_LINE_RE.match(lines[0])
            and not _DENY_RE.search(hdr0) and not _SECT_DENY_RE.search(hdr0)
            and not lines[0].strip().endswith((".", "!", ";", "。", "！", "；"))):
        cont = _join_raw_statements(lines[1:])
        if cont and _is_standalone_scope_reminder(cont[0]):
            return [lines[0].strip(), *cont]
    return _join_raw_statements(lines)
def _split_sentences(text):
    bt_spans = []
    masked = re.sub(
        r"`[^`\n]+`",
        lambda m: (bt_spans.append(m.group(0)) or f"\x00BT{len(bt_spans) - 1}\x00"),
        text,
    )
    parts = re.split(
        r"(?:[。！？；;]|(?<!\b\d)\.(?=\s|$)|\n(?=[ \t]*(?:\d+\.|[-*])[ \t]+))",
        masked,
    )
    return [
        re.sub(r"\x00BT(\d+)\x00", lambda m: bt_spans[int(m.group(1))], p)
        for p in parts
    ]
def _revoke_block(blk, cands):
    revoked = set()
    for sent in _split_sentences("\n".join(blk)):
        sc = re.sub(r"[*_~]+", "", sent)
        if _is_standalone_scope_reminder(sc):
            continue
        if not (_DENY_RE.search(sc) or _SECT_DENY_RE.search(sc)):
            continue
        core = _CTX_PY_RE.sub("", re.sub(r"[*~]+", "", sent))
        clean = re.sub(r"[*_~]+", "", core)
        if _ALL_DENY_RE.search(sc) or _ALL_DENY_RE.search(clean):
            return set(), True
        if mentioned := _extract_py_refs(core):
            revoked |= {rel for rel in cands if rel in mentioned or Path(rel).name in mentioned}
            continue
        return set(), True
    return revoked, False

def _pure_restr_exempt(body):
    lines = [ln for ln in body if ln.strip()]
    text = "\n".join(lines)
    return bool(_NON_PY_REF_RE.search(text) or _PLACEHOLDER_RE.search(text) or (lines and all(_OTHER_ONLY_RE.search(ln) for ln in lines)))
def _apply_restr_sections(norm, out):
    heads = list(re.finditer(r"^(#{1,6})[ \t].*$", norm, re.M))
    for i, h in enumerate(heads):
        if not (m := _RESTR_HDR_RE.match(h.group(0))):
            continue
        lvl = len(h.group(1))
        end = next((heads[j].start() for j in range(i + 1, len(heads)) if len(heads[j].group(1)) <= lvl), len(norm))
        body = norm[h.end():end].splitlines()
        pure = bool(_PURE_HDR_RE.search(m.group(1)))
        pys = _extract_py_refs("\n".join(body))
        rset, wipe = _revoke_block(body, out)
        if pure and not pys and not wipe and not _pure_restr_exempt(body):
            return set()
        if wipe:
            return set()
        out -= rset | ({rel for rel in out if rel in pys or Path(rel).name in pys} if pure else set())
    return out
def _extract_write_set(text):
    hit = re.search(r"^(?:#{2,6}[ \t]*.*(?:Exclusive Write Set|Allowed Write Set|独占写集)[^\n]*(?:\n(?!#{1,6}[ \t])[^\n]*)*|[-*][ \t]+\*\*.*(?:Exclusive Write Set|Allowed Write Set|背景与独占写集|独占写集)[^\n]*(?:\n(?!#{1,6}[ \t]|[-*][ \t]+\*\*)[^\n]*)*)", text.replace("\\", "/"), re.M | re.I)
    if not hit:
        return None
    head = (lines := hit.group(0).splitlines())[0]
    if not _POS_HDR_RE.search(head) or _SECT_DENY_RE.search(head):
        return set()
    pat = r"^[ \t]*(?:\d+\.|[-*])[ \t]+"
    first = next((i for i, ln in enumerate(lines[1:], 1) if re.match(pat, ln)), len(lines))
    if any(not _is_standalone_scope_reminder(s) for s in _logical_statements(lines[1:first])):
        return set()
    stop = next((j for j in range(first, len(lines)) if not lines[j].strip()), len(lines))
    cands = _top_py_bullets(lines[first:stop]) | (set() if _DENY_RE.search(head) else {_py_ref(t) for t in re.findall(r"`([^`\n]*?[^\s`\n]+\.py)`", head)})
    cleaned, revoked, targets = [_strip_emphasis(ln) for ln in lines[1:]], set(), []
    idx = first
    while idx < stop:
        b = _BULLET_LINE_RE.match(lines[idx])
        next_b = next((j for j in range(idx + 1, stop) if _BULLET_LINE_RE.match(lines[j])), stop)
        if b:
            span_stmts = _logical_statements(cleaned[idx - 1:next_b - 1])
            span_text = " ".join(span_stmts)
            bullet_deny = bool(span_stmts and (_DENY_RE.search(span_stmts[0]) or _SECT_DENY_RE.search(span_stmts[0])))
            if not bullet_deny and _extract_py_refs(lines[idx]):
                cont_stmts = _logical_statements(cleaned[idx:next_b - 1])
                if cont_stmts and not all(_is_standalone_scope_reminder(s) for s in cont_stmts):
                    if any(_DENY_RE.search(s) or _SECT_DENY_RE.search(s) for s in cont_stmts):
                        targets.append(lines[idx + 1:next_b])
            elif span_stmts and all(_is_standalone_scope_reminder(s) for s in span_stmts):
                pass
            elif not _extract_py_refs("\n".join(lines[idx:next_b])) and _SECT_DENY_RE.search(span_text):
                return set()
            elif _DENY_RE.search(span_text) or _SECT_DENY_RE.search(span_text):
                targets.append(lines[idx:next_b])
            idx = next_b
            continue
        cont_stmts = _logical_statements(cleaned[idx - 1:next_b - 1])
        if any(not _is_standalone_scope_reminder(s) and (_DENY_RE.search(s) or _SECT_DENY_RE.search(s)) for s in cont_stmts):
            targets.append(lines[idx:next_b])
        idx = next_b
    targets += [b.splitlines() for b in re.split(r"\n[ \t]*\n", "\n".join(lines[stop:])) if b.strip()]
    for blk in targets:
        r_set, wipe = _revoke_block(blk, cands)
        if wipe:
            return set()
        revoked |= r_set
    return _apply_restr_sections(text.replace("\\", "/"), cands - revoked)
