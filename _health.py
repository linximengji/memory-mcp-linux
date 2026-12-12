"""Memory health check system.

Layers:
  L1 — structural checks (orphans, broken links, stats): every run, no LLM
  L3 — LLM audit (quality/contradictions) + consolidation + completeness: gated by llm_enabled
  Task — auto-create pending tasks for items needing manual handling

Entry: run_memory_health(llm_enabled=False) -> dict
Consumed by: _health_cli.py (CLI), daily_report/runner.py (subprocess), MCP tools
"""

import os, re, json, time, urllib.request, sys
from concurrent.futures import ThreadPoolExecutor

# Allow running from any CWD
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from datetime import date, datetime
from pathlib import Path
from collections import Counter
from typing import Any

from _storage import _strip_audit, _jaccard_similarity, VALID_SEGMENTS, SEGMENT_GUIDES
from config import MEMORY_ROOT, WORKSPACE_ROOT, PROXY_URL, LLM_MODEL

MEMORY_DIR = MEMORY_ROOT
INDEX_FILE = MEMORY_DIR / "MEMORY.md"
REVIEW_REPORT = MEMORY_DIR / "review-report.md"
DISMISSED_FILE = MEMORY_DIR / ".dismissed"
SECOND_MODEL = os.environ.get("MM_SECOND_MODEL", "qwen3.8-max")
MODEL = LLM_MODEL
FALLBACK_MODEL = os.environ.get("MM_FALLBACK_MODEL", "deepseek-v4-pro")
_LLM_WORKERS = 5   # 并行 LLM 审计的线程数(urlopen 阻塞 I/O,多线程可真实并发打到 proxy)
_LLM_RETRIES = 2   # flash 偶发 403,单次调用带退避重试

FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)", re.DOTALL)
WIKI_RE = re.compile(r"\[\[([^\]]+?)(?:\|[^\]]*)?\]\]")
AUDIT_RE = re.compile(r"<!--\s*audit-record\s+.*?-->", re.DOTALL)
SENSITIVE_PATTERNS = [
    (re.compile(r"\bsk-[a-zA-Z0-9]{20,}\b"), "api_key"),
    (re.compile(r"\bgh[opsu]_[a-zA-Z0-9]{16,}\b"), "github_token"),
    (re.compile(r"\b-----BEGIN (RSA )?PRIVATE KEY-----\b"), "private_key"),
    (re.compile(r"https?://[^/\s`]+:[^@\s`]+@"), "url_creds"),
    (re.compile(r"(访问码|access[_ ]?code|password|密码)\s*[:：=]\s*`?[0-9A-Za-z]{6,}`?", re.I), "inline_password"),
]

# _index 只放项目名片；这些词出现多次说明系统地图/决策/操作流程堆在了 _index
_INDEX_OVERFLOW = {
    "sop": re.compile(r"排查|诊断|报错|根因|症状|修复|修复|curl|操作步骤|执行|命令", re.I),
    "deps": re.compile(r"依赖|接口|端口|topic", re.I),
    "overview": re.compile(r"组件|数据流|模块", re.I),
    "design": re.compile(r"决策|而非|取舍|权衡|trade", re.I),
}
_NAMESPACE_ALIASES = {"proxy": "model-proxy", "daily-report": "daily_report"}


def _check_index_overflow(fm_cache: list[dict], threshold: int = 5) -> list[dict]:
    out = []
    for fm in fm_cache:
        if fm.get("segment") != "_index":
            continue
        hits = {seg: len(pat.findall(fm.get("_body", ""))) for seg, pat in _INDEX_OVERFLOW.items()}
        hits = {k: v for k, v in hits.items() if v >= threshold}
        if hits:
            out.append({"name": fm.get("name", ""), "ns": fm.get("namespace", ""),
                        "chars": len(fm.get("_body", "")),
                        "suggest": sorted(hits, key=hits.get, reverse=True)})
    return out


def _load_dismissed() -> set[str]:
    if DISMISSED_FILE.exists():
        return {line.strip() for line in DISMISSED_FILE.read_text("utf-8").splitlines() if line.strip()}
    return set()


def _read_file_safe(path: Path) -> str:
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            return path.read_text(encoding=enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp." + path.name)
    tmp.write_text(content, encoding="utf-8", newline="")
    tmp.replace(path)


def _parse_frontmatter(path: Path) -> dict | None:
    raw = _read_file_safe(path)
    m = FM_RE.match(raw)
    if not m:
        return None
    fm: dict[str, Any] = {"path": path, "_raw": raw, "_body": m.group(2).strip()}
    for line in m.group(1).strip().split("\n"):
        if ":" in line:
            k, _, v = line.partition(":")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            fm[k] = v
    fm["namespace"] = fm.get("namespace", "")
    fm["segment"] = fm.get("segment", "_index")
    fm["name"] = fm.get("name", path.stem)
    fm["description"] = fm.get("description", "").strip('"').strip("'").strip()
    fm["_created"] = datetime.fromtimestamp(path.stat().st_ctime)
    return fm


def _age_days(fm: dict) -> float:
    now = datetime.now()
    age = (now - fm["_created"]).total_seconds() / 86400
    la = fm.get("_last_ts", 0)
    if la:
        la_age = (now.timestamp() - la) / 86400
        age = max(age, la_age)
    return age


def _call_llm_once(payload: bytes, timeout: int) -> str:
    req = urllib.request.Request(
        PROXY_URL,
        data=payload,
        headers={"Content-Type": "application/json",
                 "x-api-key": "sk-memory-health",
                 "anthropic-version": "2023-06-01",
                 # 钉模型: 裸 model 名会被 proxy L1/L2 改派到 pro,pro 的 thinking 吃光 200 token 预算致空回复
                 "x-proxy-model": MODEL},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return "".join(
            block.get("text", "") for block in data.get("content", [])
            if block.get("type") == "text"
        ).strip()


def _call_llm(prompt: str, model: str = MODEL,
              max_tokens: int = 500, temperature: float = 0.3, timeout: int = 30) -> str:
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": temperature,
        # 审计 prompt 小，思考 token 会吃掉预算导致正文为空；关掉只求直接出 JSON
        "thinking": {"type": "disabled"},
    }).encode("utf-8")
    err = ""
    for attempt in range(_LLM_RETRIES + 1):
        try:
            return _call_llm_once(payload, timeout)
        except Exception as e:
            err = str(e)
            if attempt < _LLM_RETRIES:
                time.sleep(2 * (attempt + 1))
    return f"__LLM_ERROR__:{err}"


# ═══════════════════════════════════════════════════════
# L1 — structural checks
# ═══════════════════════════════════════════════════════

def _build_fm_cache() -> list[dict]:
    cache = []
    if not MEMORY_DIR.is_dir():
        return cache
    for ns_dir in sorted(MEMORY_DIR.iterdir()):
        if not ns_dir.is_dir() or ns_dir.name.startswith((".", "_")):
            continue
        for f in sorted(ns_dir.glob("*.md")):
            fm = _parse_frontmatter(f)
            if fm:
                fm["namespace"] = fm.get("namespace") or ns_dir.name
                cache.append(fm)
    return cache


def _check_ns_mismatch(fm_cache: list[dict]) -> list[dict]:
    wrong = []
    for fm in fm_cache:
        declared = fm.get("namespace")
        folder = fm["path"].parent.name
        if declared and declared != folder:
            wrong.append({"file": fm.get("name", ""), "declared": declared, "folder": folder})
    return wrong


def _fix_ns_mismatch(fm_cache: list[dict]) -> list[dict]:
    """文件所在目录才是真 namespace（_storage 以目录为准），把 frontmatter 里写错的改回来。"""
    fixed = []
    for w in _check_ns_mismatch(fm_cache):
        fm = next(f for f in fm_cache if f.get("name") == w["file"] and f["path"].parent.name == w["folder"])
        raw = _read_file_safe(fm["path"])
        new_raw, n = re.subn(rf"^namespace:\s*{re.escape(w['declared'])}\s*$",
                             f"namespace: {w['folder']}", raw, count=1, flags=re.MULTILINE)
        if n:
            _atomic_write(fm["path"], new_raw)
            fixed.append(w)
    return fixed


def _check_dup_frontmatter(fm_cache: list[dict]) -> list[dict]:
    """正文开头又出现一个 frontmatter 块：多半是回填 description 时拼接出错，
    块里的字段会被当成正文，召回和审计都会读错。"""
    dups = []
    for fm in fm_cache:
        body_lines = [l.strip() for l in fm.get("_body", "").split("\n") if l.strip()]
        if body_lines and body_lines[0] == "---":
            dups.append({"file": fm["path"], "name": fm.get("name", ""), "ns": fm.get("namespace", "")})
    return dups


def _fix_dup_frontmatter(dups: list[dict]) -> int:
    fixed = 0
    for d in dups:
        raw = _read_file_safe(d["file"])
        m = FM_RE.match(raw)
        if not m:
            continue
        body_lines = m.group(2).split("\n")
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
        if not body_lines or body_lines[0].strip() != "---":
            continue
        extra, n = FM_RE.subn("", "\n".join(body_lines), count=1)
        if not n:
            continue
        fields = {}
        for block in (m.group(1), extra and FM_RE.match(extra).group(1)):
            for line in (block or "").split("\n"):
                if ":" in line:
                    k, _, v = line.partition(":")
                    if v.strip():
                        fields[k.strip()] = v.strip()
        order = ["description", "name", "namespace", "segment"]
        fm_lines = [f"{k}: {fields[k]}" for k in order if k in fields]
        fm_lines += [f"{k}: {v}" for k, v in fields.items() if k not in order]
        _atomic_write(d["file"], "---\n" + "\n".join(fm_lines) + "\n---\n" + extra.lstrip("\n"))
        fixed += 1
    return fixed


def _check_orphans(fm_cache: list[dict]) -> list[dict]:
    idx_names: set[str] = set()
    if INDEX_FILE.exists():
        for line in INDEX_FILE.read_text("utf-8").split("\n"):
            m = re.match(r"-\s*\[([^\]]+)\]", line)
            if m:
                idx_names.add(m.group(1))
    cached_names = {fm.get("name", "") for fm in fm_cache}
    orphaned = []
    for ns_dir in sorted(MEMORY_DIR.iterdir()):
        if not ns_dir.is_dir() or ns_dir.name.startswith((".", "_")):
            continue
        for f in sorted(ns_dir.glob("*.md")):
            stem = f.stem
            if stem in ("MEMORY", "review-report"):
                continue
            in_cache = any(fm.get("path") == f for fm in fm_cache)
            if not in_cache:
                orphaned.append({"stem": stem, "path": str(f)})
    return orphaned


def _check_broken_links(fm_cache: list[dict]) -> list[dict]:
    available = {fm.get("name", "") for fm in fm_cache}
    broken = []
    for fm in fm_cache:
        body = fm.get("_body", "")
        for raw_link in WIKI_RE.findall(body):
            target, _, rel = raw_link.partition("|")
            if rel.startswith("rel:"):
                continue  # 跨项目关系链接目标可以不存在（项目未建模前）
            name = target.split("/")[-1].strip()
            if name and name not in available:
                broken.append({"file": fm["path"], "name": fm.get("name", "?"),
                               "ns": fm.get("namespace", ""), "link": name})
    return broken


def _cleanup_orphans(orphans: list[dict], max_age_hours: int = 24) -> list[dict]:
    cleaned = []
    now = time.time()
    for o in orphans:
        try:
            mtime = os.path.getmtime(o["path"])
            if (now - mtime) / 3600 >= max_age_hours:
                os.remove(o["path"])
                cleaned.append(o)
        except (FileNotFoundError, OSError):
            pass
    return cleaned


def _fix_broken_links(broken: list[dict], fm_cache: list[dict]) -> int:
    # name 跨命名空间会重名（如各项目的 architecture），必须按文件路径定位
    by_file: dict[Path, set[str]] = {}
    for b in broken:
        by_file.setdefault(b["file"], set()).add(b["link"])
    fixed = 0
    for path, links in by_file.items():
        raw = _read_file_safe(path)
        body_m = FM_RE.match(raw)
        if not body_m:
            continue
        body = body_m.group(2)
        new_body = body
        for link in links:
            new_body = re.sub(
                rf"\[\[{re.escape(link)}(\|[^\]]*)?\]\]",
                "", new_body,
            )
        if new_body != body:
            prefix = raw[: body_m.start(2)]
            suffix = raw[body_m.end(2):]
            _atomic_write(path, prefix + new_body + suffix)
            fixed += 1
    return fixed


def _compute_stats(fm_cache: list[dict]) -> dict:
    files_total = len(fm_cache)
    lines_total = 0
    domains: Counter = Counter()
    projects: Counter = Counter()
    oversized = []
    for fm in fm_cache:
        ns = fm.get("namespace", "unknown")
        seg = fm.get("segment", "_index")
        domains[f"{ns}/{seg}"] += 1
        proj = fm.get("project_id", "") or ns
        projects[proj] += 1
        nlines = fm.get("_raw", "").count("\n") + 1
        lines_total += nlines
        if nlines > 500:
            oversized.append({"stem": fm.get("name", ""), "lines": nlines})
    return {
        "files_total": files_total,
        "lines_total": lines_total,
        "by_domain": dict(domains),
        "by_project": dict(projects),
        "oversized": oversized,
    }


_DESC_MIN_LEN = 8  # description 是召回的首要依据，空/占位描述等于这条记忆搜不到


def _check_missing_desc(fm_cache: list[dict]) -> list[str]:
    return [f"{fm.get('namespace') or '(global)'}/{fm.get('name', fm['path'].stem)}"
            for fm in fm_cache
            if len(fm.get("description", "")) < _DESC_MIN_LEN]


def _sensitive_scan(content: str) -> list[str]:
    matched = []
    for pat, label in SENSITIVE_PATTERNS:
        if pat.search(content):
            matched.append(label)
    return matched


# ── L1 cross-referencing checker ─────────────────────────────────────

def _check_segment_references(fm_cache: list[dict]) -> list[dict]:
    """Scan all memory files for stale segment references.

    另查一类：文件名是段约定名（xxx-index.md / overview.md ...）但 segment 标成别的段——
    按五段模型这些文件放错了段。

    Detects:
    - Deprecated segment names in body text (pitfalls, architecture, changelog)
    - Stale frontmatter segment fields (segment: pitfalls)
    - Outdated segment model numbers (e.g. "6 本手册", "4 段", "6 段")
    - Stale numeric claims vs actual VALID_SEGMENTS count
    """
    deprecated_segs = {"pitfalls"}  # segs removed from VALID_SEGMENTS
    dep_pattern = re.compile(
        r'\b' + r'\b|\b'.join(re.escape(s) for s in deprecated_segs) + r'\b',
        re.IGNORECASE,
    )
    audit_comment_re = re.compile(r'<!--.*?-->', re.DOTALL)
    count_pattern = re.compile(r'(\d+)\s*(本手册|段|本活页手册)')
    issues: list[dict] = []

    for fm in fm_cache:
        ns = fm.get("namespace", "?")
        name = fm.get("name", "?")
        segment = fm.get("segment", "")
        body = fm.get("_body", "")

        # Strip HTML comments (audit records) — they're operational metadata, not content
        body_clean = audit_comment_re.sub('', body)
        raw = fm.get("_raw", "")

        # Check frontmatter segment field
        if segment in deprecated_segs:
            issues.append({
                "file": name, "ns": ns, "segment": segment,
                "check": "stale_frontmatter",
                "detail": f"segment={segment} is deprecated, use one of {'|'.join(VALID_SEGMENTS)}",
            })

        # Check body text for deprecated segment names (skip audit-record comments)
        for m in dep_pattern.finditer(body_clean):
            issues.append({
                "file": name, "ns": ns, "segment": segment,
                "check": "deprecated_seg_ref",
                "detail": f"body mentions deprecated segment '{m.group()}'",
            })

        stem = fm["path"].stem
        if stem.endswith("index"):
            expects = "_index"
        elif stem in ("overview", "deps", "design", "sop"):
            expects = stem
        else:
            expects = None
        if expects and segment != expects:
            issues.append({"file": stem, "ns": ns, "segment": segment,
                           "check": "stale_frontmatter",
                           "detail": f"文件名约定为 {expects}，frontmatter 是 {segment}"})

        # Check body for stale numeric claims (skip audit-record comments)
        for m in count_pattern.finditer(body_clean):
            count = int(m.group(1))
            if count != len(VALID_SEGMENTS):
                issues.append({
                    "file": name, "ns": ns, "segment": segment,
                    "check": "stale_count",
                    "detail": f"says '{m.group().strip()}' but actual segment count is {len(VALID_SEGMENTS)}",
                })

    return issues
def _check_ns_alias(fm_cache: list[dict]) -> list[dict]:
    out = []
    for ns in sorted({fm["path"].parent.name for fm in fm_cache if fm["path"].parent.name in _NAMESPACE_ALIASES}):
        target = _NAMESPACE_ALIASES[ns]
        if (MEMORY_DIR / target).is_dir():
            out.append({"ns": ns, "target": target,
                        "files": sum(1 for fm in fm_cache if fm["path"].parent.name == ns)})
    return out


def _build_segment_guide_text() -> str:
    """Build a compact segment definition string for LLM prompts."""
    return "\n".join(
        f"  {seg}: {info['title']} — {info.get('what', info.get('style', ''))[:120]}"
        for seg, info in SEGMENT_GUIDES.items()
    )


# ═══════════════════════════════════════════════════════
# L3 — deep audit + consolidation
# ═══════════════════════════════════════════════════════

def _write_audit_record(path: Path, verdict: str, note: str) -> None:
    raw = _read_file_safe(path)
    today = date.today().isoformat()
    safe_note = note[:200].replace("\\", "/")
    record = (f"<!-- audit-record review_status=reviewed review_date={today} "
              f"review_verdict={verdict} review_note={safe_note} -->")
    if AUDIT_RE.search(raw):
        raw = AUDIT_RE.sub(lambda m: record, raw)
    else:
        raw = raw.rstrip() + "\n\n" + record + "\n"
    _atomic_write(path, raw)


def _increment_demote_count(path: Path) -> None:
    raw = _read_file_safe(path)
    m = FM_RE.match(raw)
    if not m:
        return
    meta_text = m.group(1)
    current = 0
    new_lines = []
    found = False
    for line in meta_text.strip().split("\n"):
        if line.startswith("demote_count:"):
            try:
                current = int(line.split(":", 1)[1].strip())
            except (ValueError, IndexError):
                current = 0
            new_lines.append(f"demote_count: {current + 1}")
            found = True
        else:
            new_lines.append(line)
    if not found:
        new_lines.append("demote_count: 1")
    new_fm = "---\n" + "\n".join(new_lines) + "\n---\n"
    body = m.group(2).strip()
    _atomic_write(path, new_fm + body + "\n")


def _build_audit_prompt(fm: dict, guide_text: str) -> str:
    """Shared prompt for every auditor model, so cross-model comparison is like-for-like."""
    name = fm.get("name", "")
    age = round(_age_days(fm), 1)
    body = _strip_audit(fm.get("_body", ""))[:2500]

    sensitive = _sensitive_scan(body)
    sensitive_note = f"\nNOTE: regex matched {sensitive}" if sensitive else ""

    return (
        "You are a memory quality auditor. Rate this entry on 6 dimensions.\n"
        "Judge only what the text shows. Do not assume a fact is wrong just because\n"
        "this entry does not supply evidence for it.\n"
        "Reply with JSON only.\n\n"
        "Memory segment definitions:\n"
        f"{guide_text}\n\n"
        "Dimensions:\n"
        "- valid: content is coherent, non-trivial, consistent\n"
        "- segment_correct: content belongs to the assigned segment (see definitions above)\n"
        "- recall_oriented: name matches likely search queries\n"
        "- fact_correct: mentioned function names, file paths, config keys,\n"
        "  parameters are plausible\n"
        "- sensitive: contains API keys, passwords, JWT tokens, private keys,\n"
        "  or other credentials in plaintext\n"
        "- action: keep|demote|flag\n"
        "  keep = no issues, demote = needs review, flag = valid but needs fixes\n\n"
        'JSON: {"valid":bool,"segment_correct":bool,"recall_oriented":bool,\n'
        '       "fact_correct":bool,"has_sensitive_content":bool,\n'
        '       "action":"keep"|"demote"|"flag",\n'
        '       "reason":"short CN reason"}\n\n'
        f"name: {name}\nns: {fm.get('namespace', '')}\nage: {age}d\n---\n{body}{sensitive_note}"
    )


def _parse_audit_reply(reply: str) -> dict | None:
    jm = re.search(r"\{[^{}]*\}", reply)
    if not jm:
        return None
    try:
        return json.loads(jm.group())
    except json.JSONDecodeError:
        return None


def _audit_verdict(fm: dict, parsed: dict) -> dict:
    action = parsed.get("action", "keep")
    if action == "keep" and not parsed.get("valid", True):
        action = "demote"
    return {
        "file": fm.get("name", ""),
        "namespace": fm.get("namespace", ""),
        "action": action,
        "has_sensitive": parsed.get("has_sensitive_content", False),
        "reason": parsed.get("reason", "")[:200],
    }


def _deep_audit_entry(fm: dict, guide_text: str) -> dict:
    """Audit a single entry with the primary model. Pure: builds prompt, calls LLM, parses JSON."""
    name = fm.get("name", "")
    # @tag 钉死模型：裸 model 名会走 L2 分类，长审计 prompt 实测被改派到 pro，thinking 烧光 max_tokens 正文为空
    reply = _call_llm(f"@{MODEL} " + _build_audit_prompt(fm, guide_text), max_tokens=300, temperature=0.3, timeout=45)
    if reply.startswith("__LLM_ERROR__"):
        return {"file": name, "error": reply.split(":", 1)[1]}
    if not reply.strip():
        return {"file": name, "error": "empty response (reasoning truncated)"}

    parsed = _parse_audit_reply(reply)
    if parsed is None:
        return {"file": name, "error": "no JSON in LLM response"}
    return _audit_verdict(fm, parsed)


def _deep_audit(fm_cache: list[dict]) -> list[dict]:
    max_candidates = 15
    guide_text = _build_segment_guide_text()
    # 按最近修改时间轮转：每次审最新的一批，连续跑几天可覆盖全部记忆
    # （原先按最旧优先，导致最新写入的记忆永远轮不到审计）
    candidates = sorted(fm_cache, key=lambda fm: -fm["path"].stat().st_mtime)[:max_candidates]
    results = _run_entries(candidates, None, guide_text)
    # 首选模型（flash）整批失败时换 pro 重跑一次，避免 L3 审计整轮空转
    if candidates and all("error" in r for r in results) and MODEL != FALLBACK_MODEL:
        alt = _run_entries(candidates, FALLBACK_MODEL, guide_text)
        if sum("error" not in r for r in alt) > 0:
            results = alt
    return results


def _run_entries(candidates: list[dict], model: str | None, guide_text: str) -> list[dict]:
    with ThreadPoolExecutor(max_workers=_LLM_WORKERS) as ex:
        if model is None:
            return list(ex.map(_deep_audit_entry, candidates, [guide_text] * len(candidates)))
        return list(ex.map(
            _single_model_audit_entry,
            candidates, [model] * len(candidates), [guide_text] * len(candidates)))


def _consolidation_pass(fm_cache: list[dict]) -> list[dict]:
    bodies = {}
    for fm in fm_cache:
        bodies[fm["name"]] = _strip_audit(fm.get("_body", ""))

    pairs = []
    names = list(bodies.keys())
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            sim = _jaccard_similarity(bodies[names[i]], bodies[names[j]])
            if 0.30 <= sim < 0.60:
                pairs.append((names[i], names[j], sim))

    # Separate same-ns and cross-ns pairs
    lk = {fm["name"]: fm.get("namespace", "?") for fm in fm_cache}
    same_ns: dict[str, list[tuple]] = {}
    cross_ns: list[tuple] = []
    for a, b, sim in pairs:
        ns_a, ns_b = lk.get(a, "?"), lk.get(b, "?")
        if ns_a == ns_b:
            same_ns.setdefault(ns_a, []).append((a, b, sim))
        else:
            cross_ns.append((ns_a, ns_b, a, b, sim))

    all_candidates = []
    # Take top 3 per namespace group
    for ns, group in same_ns.items():
        group.sort(key=lambda x: x[2], reverse=True)
        for a, b, sim in group[:3]:
            all_candidates.append(
                f"- [{ns}] source={a}, target={b}, jaccard={sim:.2f}"
            )
    # Take top 10 cross-ns pairs (annotated for the LLM)
    cross_ns.sort(key=lambda x: x[4], reverse=True)
    for ns_a, ns_b, a, b, sim in cross_ns[:10]:
        all_candidates.append(
            f"- [CROSS-NS {ns_a}↔{ns_b}] source={a}, target={b}, "
            f"jaccard={sim:.2f} — SAME fact in different namespaces?"
        )

    if not all_candidates:
        return []

    prompt = (
        "You are a memory consolidation auditor. Review each candidate pair.\n"
        "Two entries with Jaccard 0.30-0.60 may overlap in topic. Only merge if:\n"
        "- They discuss the SAME topic / decision / problem from different angles\n"
        "- One is a strict subset of the other (merge subset INTO superset)\n"
        "- Cross-namespace duplicates describe the SAME dependency/constraint\n\n"
        "Cross-namespace pairs [CROSS-NS]: if they describe the same fact,\n"
        "keep in the 'owns' namespace (who defines the interface/config key),\n"
        "the other should just get a [[wiki-link|rel:depends-on]] reference.\n\n"
        "Do NOT merge if:\n"
        "- Different topics that happen to share keywords\n"
        "- One is _index and the other is overview/design\n"
        "- Both are already well-separated\n\n"
        'Reply with JSON array: [{"source":"name1","target":"name2","reason":"..."},...]\n\n'
        + "\n".join(all_candidates)
    )

    reply = _call_llm(prompt, max_tokens=500, temperature=0.2, timeout=60)
    if reply.startswith("__LLM_ERROR__"):
        return []

    am = re.search(r"\[.*?\]", reply, re.DOTALL)
    if not am:
        return []
    try:
        merges = json.loads(am.group())
    except json.JSONDecodeError:
        return []

    results = []
    cache_by_name = {fm["name"]: fm for fm in fm_cache}

    for m in merges:
        src_name = m.get("source", "")
        tgt_name = m.get("target", "")
        reason = m.get("reason", "")
        src_fm = cache_by_name.get(src_name)
        tgt_fm = cache_by_name.get(tgt_name)
        if not src_fm or not tgt_fm:
            results.append({"source": src_name, "target": tgt_name,
                            "error": "source or target not found"})
            continue

        try:
            src_raw = _read_file_safe(src_fm["path"])
            tgt_raw = _read_file_safe(tgt_fm["path"])

            # idempotency: skip if already merged (prevents repeated appends across audit runs)
            if re.search(rf"<!--\s*merged\s+from\s+{re.escape(src_name)}\s*-->", tgt_raw):
                results.append({"source": src_name, "target": tgt_name,
                                "reason": "already merged"})
                continue

            src_body_m = FM_RE.match(src_raw)
            src_body = src_body_m.group(2).strip() if src_body_m else src_raw
            merged = tgt_raw.rstrip() + "\n\n"
            merged += f"<!-- merged from {src_name} -->\n{src_body}\n"
            _atomic_write(tgt_fm["path"], merged)
            _write_audit_record(src_fm["path"], "merged",
                                f"已合并至 {tgt_name}: {reason}")
            _write_audit_record(tgt_fm["path"], "consolidated",
                                f"合并自 {src_name}: {reason}")
            results.append({"source": src_name, "target": tgt_name, "reason": reason})
        except Exception as e:
            results.append({"source": src_name, "target": tgt_name, "error": str(e)})

    return results


_CONTRADICTION_STOP_WORDS = {"这个", "那个", "什么", "如何", "可以", "需要", "使用", "一个",
                             "没有", "已经", "如果", "因为", "所以", "但是", "不是", "就是",
                             "并且", "其中", "之后"}


def _detect_contradictions(fm_cache: list[dict], max_pairs: int = 10, top_k: int = 3) -> list[dict]:
    """候选按共享专业词加权排序：高频词降权，每个命名空间至少能进 top_k 对，
    避免全局区几百个文件把候选名额占满、跨项目矛盾永远排不上。"""
    entries = []
    for fm in fm_cache:
        body = _strip_audit(fm.get("_body", ""))
        if body and len(body) >= 50:
            entries.append((fm, body))

    df: Counter = Counter()
    toks = []
    for _, body in entries:
        t = {w for w in re.split(r"[\s,　。.、/\-_:()\d]+", body)
             if len(w) >= 3 and w not in _CONTRADICTION_STOP_WORDS}
        toks.append(t)
        df.update(t)

    scored = []
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            overlap = toks[i] & toks[j]
            if len(overlap) >= 2:
                scored.append((sum(1.0 / df[w] for w in overlap), i, j, sorted(overlap)[:5]))
    scored.sort(key=lambda x: -x[0])

    picks = []
    per_ns: Counter = Counter()
    for _weight, i, j, kw in scored:
        ns = entries[i][0].get("namespace", "")
        if per_ns[ns] >= top_k:
            continue
        per_ns[ns] += 1
        picks.append((ns, entries[i][0], entries[j][0], kw))
        if len(picks) >= max_pairs:
            break
    if not picks:
        return []

    prompt_lines = [
        "You are a memory contradiction auditor. Review each candidate pair.",
        "The two entries in each pair may STATE OPPOSITE THINGS about the same fact",
        "(same component, same config key, same behavior). Judges only actual conflicts;",
        "different topics sharing words are not contradictions.",
        'Reply JSON array: [{"source":"name1","target":"name2","topic":"...",',
        '"claim1":"...","claim2":"...","verdict":"contradiction|consistent"}]',
        "",
    ]
    for ns, fm_a, fm_b, _kw in picks:
        body_a = _strip_audit(fm_a.get("_body", ""))[:800]
        body_b = _strip_audit(fm_b.get("_body", ""))[:800]
        prompt_lines.append(f"--- ns={ns or '(全局)'} ---")
        prompt_lines.append(f"Entry A [{fm_a['name']}]: {body_a}")
        prompt_lines.append(f"Entry B [{fm_b['name']}]: {body_b}")
        prompt_lines.append("")

    reply = _call_llm("\n".join(prompt_lines), max_tokens=800, temperature=0.2, timeout=60)
    if reply.startswith("__LLM_ERROR__"):
        return []

    am = re.search(r"\[.*?\]", reply, re.DOTALL)
    if not am:
        return []
    try:
        contradictions = json.loads(am.group())
    except json.JSONDecodeError:
        return []

    return [c for c in contradictions if c.get("verdict") == "contradiction"]


_SEG_SPECS = {
    "_index": ("项目名片：一句话说清项目是什么、解决什么、什么场景用",
               "是否说明了项目本质或它解决什么问题"),
    "overview": ("系统地图：入口、核心流程、组件与数据流",
                 "是否画出入口/主要流程/组件关系"),
    "deps": ("依赖映射：谁依赖谁、接口在哪、断了会怎样",
             "是否说清依赖方、接口，以及依赖断开的影响"),
    "design": ("决策记录：选了 A 否了 B + 原因 + 已知脆弱点",
               "是否说清了为什么这么选、放弃了什么"),
    "sop": ("方法论：触发条件 → 排查怎么做 → 根因 → 误判后果",
            "是否给出了可复用的判断方法或操作顺序"),
}

# 建议项不参与 must 判定,命中后只作 advisory 提示,不进告警
_COMPLETENESS_ADVISORY = {
    "design": "是否指出了该决策的已知脆弱点；正文若是根因分析/排查法而非决策取舍，提示应为 sop 段",
}

_COMPLETENESS_STATE = MEMORY_DIR / ".completeness_state.json"
_COMPLETENESS_WORKERS = 4
_COMPLETENESS_BODY_LIMIT = 1500


def _check_completeness(fm_cache: list[dict]) -> dict:
    """完整性用 LLM 判定，只判上次判定后新增或修改过的记忆。

    关键词匹配会把"开头一句定义"判成缺项目描述，误报太多，已废弃。
    判定结果按文件 mtime + verdict 缓存：报错的条目下轮强制重判，不复用 error。
    已 dismiss 的条目不再计入 issues。
    """
    state = {}
    if _COMPLETENESS_STATE.exists():
        try:
            state = json.loads(_COMPLETENESS_STATE.read_text("utf-8"))
        except (json.JSONDecodeError, OSError):
            state = {}

    todo = []
    for fm in fm_cache:
        if fm.get("segment") not in _SEG_SPECS:
            continue
        key = str(fm["path"])
        prev = state.get(key, {})
        if prev.get("mtime") == fm["path"].stat().st_mtime and prev.get("verdict") != "error":
            continue
        todo.append(fm)

    with ThreadPoolExecutor(max_workers=_COMPLETENESS_WORKERS) as ex:
        verdicts = list(ex.map(_completeness_entry, todo))

    for fm, v in zip(todo, verdicts):
        state[str(fm["path"])] = {"mtime": fm["path"].stat().st_mtime, **v}
    try:
        _atomic_write(_COMPLETENESS_STATE, json.dumps(state, ensure_ascii=False, indent=1))
    except OSError:
        pass

    dismissed = _load_dismissed()
    issues, undetermined = [], 0
    for fm in fm_cache:
        v = state.get(str(fm["path"]))
        if not v or fm.get("name", "") in dismissed:
            continue
        if v.get("verdict") == "error":
            undetermined += 1
        elif v.get("verdict") == "incomplete":
            issues.append({"name": fm.get("name", ""),
                           "ns": fm.get("namespace") or fm["path"].parent.name,
                           "segment": fm.get("segment", ""),
                           "missing_elements": [v.get("missing", "")],
                           "check": "completeness"})

    # 非 design 段(真缺段要素)排前,报告截断时优先展示
    issues.sort(key=lambda r: (r["segment"] == "design", r["ns"], r["segment"], r["name"]))
    return {"issues": issues, "undetermined": undetermined,
            "judged": len(state), "new": len(todo)}


def _completeness_entry(fm: dict) -> dict:
    seg = fm.get("segment", "")
    spec, question = _SEG_SPECS[seg]
    body = _strip_audit(fm.get("_body", ""))
    truncated = len(body) > _COMPLETENESS_BODY_LIMIT
    advisory = _COMPLETENESS_ADVISORY.get(seg)
    prompt = (
        "你在审核一条记忆是否够格放在它所属的段里。\n"
        f"段定义：{spec}\n"
        f"判断：{question}\n"
        + (f"附加提示（只写进 note，不影响 verdict）：{advisory}\n" if advisory else "")
        + f"\n记忆名：{fm.get('name', '')}\n"
        f"描述：{fm.get('description', '') or '（无）'}\n"
        f"正文：\n{body[:_COMPLETENESS_BODY_LIMIT]}\n"
        + ("（正文过长，此处只截取前 1500 字，勿据此判定不完整）\n" if truncated else "")
        + '\n只回 JSON：{"verdict":"complete|incomplete","missing":"不完整时缺什么，一句话","note":"可选的段归属/脆弱点提示"}'
    )
    reply = _call_llm(prompt, max_tokens=200, temperature=0.1, timeout=45)
    if reply.startswith("__LLM_ERROR__"):
        return {"verdict": "error"}
    m = re.search(r"\{.*\}", reply, re.DOTALL)
    if not m:
        return {"verdict": "error"}
    try:
        parsed = json.loads(m.group())
    except json.JSONDecodeError:
        return {"verdict": "error"}
    out = {"advisory": (parsed.get("note") or "")[:80]}
    verdict = parsed.get("verdict")
    # 误报兜底：被截断的正文不能作为"截断/不完整"的依据
    if verdict == "incomplete" and not truncated:
        out["verdict"] = "incomplete"
        out["missing"] = (parsed.get("missing") or "")[:80]
    else:
        out["verdict"] = "complete"
    return out


_CONFIG_FILES = [
    WORKSPACE_ROOT / ".claude" / "mcp.json",
    WORKSPACE_ROOT / "ops-daemon" / "config.yaml",
    Path.home() / ".claude" / "model_proxy.py",
    Path.home() / ".claude" / "litellm_config.yaml",
    Path.home() / ".claude" / "router.py",
    WORKSPACE_ROOT / "memory-mcp" / "_storage.py",
]

_KNOWN_VALID_PREFIXES = [
    str(WORKSPACE_ROOT) + "/",
    str(Path.home() / ".claude") + "/",
    "~/.claude/",
]
if sys.platform == "win32":
    _KNOWN_VALID_PREFIXES.append(str(Path.home() / "AppData") + "/")


def _is_valid_path_prefix(p: str) -> bool:
    return any(p.startswith(pref) for pref in _KNOWN_VALID_PREFIXES)


def _verify_file_paths(fm_cache: list[dict]) -> list[dict]:
    PATH_PAT = re.compile(
        r'(?:\b(?:[A-Za-z]:/|~/)'
        r'[\w\-.\\/()\[\]{} ]+?'
        r'(?:\.\w{1,4})\b)'
    )
    results = []
    for fm in fm_cache:
        body = fm.get("_body", "")
        name = fm.get("name", "")
        ns = fm.get("namespace", "")
        paths_found = set()
        for m in PATH_PAT.finditer(body):
            p = m.group(0).strip().rstrip(".,;:)]}")
            if not _is_valid_path_prefix(p):
                continue
            expanded = Path(p.replace("~", str(Path.home()), 1))
            if not expanded.exists():
                paths_found.add(p)
        if paths_found:
            results.append({"name": name, "ns": ns,
                            "broken_paths": list(sorted(paths_found)[:5]),
                            "check": "broken_path"})
    return results


def _single_model_audit_entry(fm: dict, model: str, guide_text: str) -> dict:
    name = fm.get("name", "")
    # proxy 对裸 model 名会走 L2 分类改写（实测改到 pro，thinking 烧光 max_tokens）；@tag 才能钉死模型
    reply = _call_llm(f"@{model} " + _build_audit_prompt(fm, guide_text), model=model,
                      max_tokens=300, temperature=0.3, timeout=45)
    if reply.startswith("__LLM_ERROR__"):
        return {"file": name, "error": reply.split(":", 1)[1]}
    parsed = _parse_audit_reply(reply)
    if parsed is None:
        return {"file": name, "error": "no JSON"}
    return _audit_verdict(fm, parsed)


def _run_single_model_audit(candidates: list[dict], model: str) -> list[dict]:
    guide_text = _build_segment_guide_text()
    with ThreadPoolExecutor(max_workers=_LLM_WORKERS) as ex:
        return list(ex.map(
            _single_model_audit_entry,
            candidates, [model] * len(candidates), [guide_text] * len(candidates)))


def _multi_model_audit(fm_cache: list[dict],
                       flash_results: list[dict] | None = None) -> list[dict]:
    dismissed = _load_dismissed()
    if flash_results is None:
        flash_results = _deep_audit(fm_cache)

    flash_results = [r for r in flash_results if "error" not in r]
    if not flash_results:
        return []
    # 只比对 flash 已经审过的条目，而不是「最旧 15 条」——后者和 flash 的轮转样本几乎不重叠
    logged = {r["file"] for r in flash_results}
    qwen_results = _run_single_model_audit(
        [fm for fm in fm_cache if fm["name"] in logged], SECOND_MODEL)

    flash_by_name = {r["file"]: r for r in flash_results}
    qwen_by_name = {r["file"]: r for r in qwen_results if "error" not in r}
    disagreements = []
    for fname, flash_r in flash_by_name.items():
        qwen_r = qwen_by_name.get(fname)
        if not qwen_r:
            continue
        flash_action = flash_r.get("action", "keep")
        qwen_action = qwen_r.get("action", "keep")
        flash_keep = flash_action in ("keep", None, "")
        qwen_keep = qwen_action in ("keep", None, "")
        if flash_keep != qwen_keep:
            disagreements.append({
                "file": fname,
                "flash_action": flash_action,
                "qwen_action": qwen_action,
                "flash_reason": flash_r.get("reason", ""),
                "qwen_reason": qwen_r.get("reason", ""),
                "check": "multi_model_disagreement",
            })
    return disagreements


# ═══════════════════════════════════════════════════════
# Task creation helpers
# ═══════════════════════════════════════════════════════

TASKS_FILE = WORKSPACE_ROOT / "tasks" / "index.json"


def _load_tasks() -> dict[str, dict]:
    """Return Record<id, entry>. Keeps id in the key, not the entry itself."""
    try:
        data = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
        # legacy array format — upgrade to object
        if isinstance(data, list):
            obj: dict[str, dict] = {}
            for t in data:
                tid = t.get("id") or _legacy_id(t)
                obj[tid] = t
            return obj
        return {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _legacy_id(entry: dict) -> str:
    """Generate an id for legacy array entries that lack one."""
    created = entry.get("created_at", "")
    if created and isinstance(created, str):
        prefix = created[:10].replace("-", "/")
    else:
        prefix = "unknown"
    summary = entry.get("summary", "untitled")[:20]
    slug = "".join(c if c.isalnum() or c in "-_" else "_" for c in summary)
    return f"{prefix}/{slug}"


def _save_tasks(tasks: dict[str, dict]) -> None:
    TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TASKS_FILE.with_suffix(".tmp.json")
    tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(TASKS_FILE)


def _next_seq(tasks: dict[str, dict], prefix: str) -> str:
    existing = {tid.split("/")[-1] for tid in tasks if tid.startswith(prefix)}
    n = 1
    while f"{n:03d}" in existing:
        n += 1
    return f"{prefix}{n:03d}"


def _has_pending_memory_review(tasks: dict[str, dict]) -> bool:
    return any(
        t.get("status") in ("pending", "in_progress")
        and t.get("summary", "").startswith("记忆体待处理")
        for t in tasks.values()
    )


def _create_memory_review_tasks(flag_items: list[dict], all_issues: list[dict] | None = None) -> int:
    total = len(flag_items) + (len(all_issues) if all_issues else 0)
    if total == 0:
        return 0
    tasks = _load_tasks()
    if _has_pending_memory_review(tasks):
        return 0

    today = date.today().isoformat()
    prefix = f"{today}/"
    seq = _next_seq(tasks, prefix)
    task_id = f"{prefix}{seq}memory-review-pending"

    names = ", ".join(r.get("file", "?") for r in flag_items[:5])
    names += "..." if len(flag_items) > 5 else ""
    summary = f"记忆体待处理 (待审核 {len(flag_items)} 条, 问题 {len(all_issues)} 条): {names}(共{total}项)"

    progress_lines = []
    if flag_items:
        progress_lines.append("=== 待审核（需运行 memory_review confirm 确认）===")
        for r in flag_items[:10]:
            progress_lines.append(f"- [{r['file']}] {r.get('reason','')[:60]}")
    if all_issues:
        progress_lines.append("=== 质量检查 ===")
        for item in all_issues[:20]:
            ck = item.get("check", "?")
            name = item.get("name") or item.get("file", "?")
            if ck == "completeness":
                seg = item.get("segment", "")
                detail = ", ".join(item.get("missing_elements", []))
                progress_lines.append(f"- [{name}]({seg}) {detail[:80]}")
            elif ck == "broken_path":
                detail = ", ".join(item.get("broken_paths", []))
            else:
                detail = item.get("reason", "") or item.get("detail", "")
            progress_lines.append(f"- [{name}] {ck}: {detail[:60]}"[:120])

    tasks[task_id] = {
        "summary": summary,
        "type": "task",
        "source": "ops-daemon",
        "priority": "medium" if flag_items else "low",
        "status": "pending",
        "progress": "\n".join(progress_lines[:30]),
        "created_at": today,
    }
    _save_tasks(tasks)
    return 1


# ═══════════════════════════════════════════════════════
# Review report writing
# ═══════════════════════════════════════════════════════

REVIEW_JSON = MEMORY_DIR / "review-report.json"


def _write_review_json(flagged: list[dict], all_issues: list[dict] | None = None) -> None:
    """Write L3 audit results to review-report.json (auto-execute + human-confirm model).
    flagged items that pass action=keep/demote are applied immediately but recorded for review.
    """
    dismissed = _load_dismissed()
    pending = []
    for item in flagged:
        name = item.get("file", "")
        if name in dismissed:
            continue
        pending.append({
            "name": name,
            "namespace": item.get("namespace", ""),
            "action": item.get("action", "keep"),
            "reason": (item.get("reason") or item.get("error", ""))[:120],
        })
    if all_issues:
        for issue in all_issues:
            name = issue.get("name") or issue.get("file", "")
            if name in dismissed:
                continue
            action = issue.get("check", "issue")
            if action == "completeness":
                detail = "缺 " + "、".join(issue.get("missing_elements", []))
            elif action == "multi_model_disagreement":
                detail = (f"{issue.get('flash_action', '?')} vs "
                          f"{issue.get('qwen_action', '?')}: "
                          f"{issue.get('flash_reason') or issue.get('qwen_reason', '')}")
            else:
                detail = issue.get("detail", "")
            pending.append({
                "name": name,
                "namespace": issue.get("ns", ""),
                "action": action,
                "reason": str(detail)[:120],
            })
    # 合并策略:flag 条目本次重算;completeness 以本轮判定结果为准(判完即通过的要移除);
    # broken_path/disagreement 这类未本轮重算的 issue 沿用磁盘存量
    issues_by_name = {it.get("name"): it for it in pending if it.get("action") != "keep"}
    if REVIEW_JSON.exists():
        try:
            disk = json.loads(REVIEW_JSON.read_text("utf-8"))
        except (json.JSONDecodeError, OSError):
            disk = []
        for it in disk:
            if it.get("action") not in ("keep", "completeness") \
                    and it.get("name") not in issues_by_name:
                issues_by_name[it["name"]] = it
    merged = [it for it in pending if it.get("action") == "keep"] + list(issues_by_name.values())
    _atomic_write(REVIEW_JSON, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")


def _clear_review_json() -> None:
    if REVIEW_JSON.exists():
        REVIEW_JSON.unlink()


# ═══════════════════════════════════════════════════════
# HTML formatting (for daily_report consumption)
# ═══════════════════════════════════════════════════════

def format_html(result: dict) -> str:
    """Convert health check result dict to HTML fragment for daily report."""
    parts = []
    stats = result.get("stats", {})
    orphans = result.get("orphans", [])
    broken = result.get("broken_links", [])
    cleaned = result.get("cleaned", 0)
    fixed_links = result.get("fixed_links", 0)

    summary_parts = [f"文件 {stats.get('files_total', 0)} 个"]
    total_lines = stats.get("lines_total", 0)
    if total_lines:
        summary_parts.append(f"共 {total_lines:,} 行")
    if cleaned:
        summary_parts.append(f'<span class="tag-ok">清理 {cleaned} 个孤儿文件</span>')
    elif orphans:
        summary_parts.append(f'<span class="tag-info">0 个孤儿文件待清理（均不足 24h）</span>')
    if fixed_links:
        summary_parts.append(f'<span class="tag-ok">修复 {fixed_links} 个损坏链接</span>')
    elif broken:
        summary_parts.append(f'<span class="tag-info">{len(broken)} 个损坏链接</span>')

    for seg in result.get("segment_refs", []):
        if seg.get("check") == "stale_frontmatter":
            summary_parts.append(f'<span class="tag-warn">段与文件名不符 {seg["ns"]}/{seg["file"]}</span>')
    if not result.get("audit_results"):
        summary_parts.append('<span style="font-size:11px;color:#b2bec3">未跑 LLM 深度审计（本次周期未启用）</span>')
    parts.append(" | ".join(summary_parts))

    for a in result.get("ns_alias", []):
        parts.append(f'<br><p style="font-size:12px;color:#e17055;margin:4px 0">'
                     f'命名空间 {a["ns"]}/ 与 {a["target"]}/ 并存（{a["files"]} 个文件），应合并到 {a["target"]}/</p>')

    sensitive = result.get("sensitive", [])
    if sensitive:
        s_rows = "".join(f'<tr><td class="mem-name">{s["ns"]}/{s["name"]}</td>'
                         f'<td style="font-size:12px;color:#d63031">{"、".join(s["kinds"])}</td></tr>\n'
                         for s in sensitive[:12])
        parts.append(f'<br><div style="font-size:12px;font-weight:700;color:#d63031;margin-top:8px">'
                     f'疑似明文凭据 ({len(sensitive)} 条)</div>'
                     f'<table class="data-table"><col style="width:60%"><col style="width:40%">'
                     f'<tr><th>文件</th><th>类型</th></tr>{s_rows}</table>')

    audit_results = result.get("audit_results", [])

    # ── segment distribution: 按段汇总，再列文件数最多的项目 ──
    by_domain = stats.get("by_domain", {})
    if by_domain:
        seg_count: Counter = Counter()
        ns_total: Counter = Counter()
        for dom, count in by_domain.items():
            ns, _, seg = dom.partition("/")
            seg_count[seg] += count
            ns_total[ns] += count
        seg_line = " | ".join(f"{s} {seg_count[s]}" for s in ("_index", "overview", "deps", "design", "sop") if seg_count[s])
        top_ns = "、".join(f"{ns} {n}" for ns, n in ns_total.most_common(5))
        parts.append(
            f'<br><div style="font-size:12px;font-weight:700;color:#2d3436;margin-top:8px">段分布</div>'
            f'<div style="font-size:12px;color:#636e72;margin:2px 0">{seg_line}</div>'
            f'<div style="font-size:11px;color:#b2bec3">最多：{top_ns}</div>'
        )

    # ── oversized files (L1) ──
    oversized = stats.get("oversized", [])
    if oversized:
        o_rows = "".join(
            f'<tr><td class="mem-name">{o["stem"][:35]}</td>'
            f'<td class="num">{o["lines"]}</td>'
            f'<td style="font-size:11px;color:#e17055">建议拆分</td></tr>\n'
            for o in oversized
        )
        parts.append(
            f'<br><div style="font-size:12px;font-weight:700;color:#e17055;margin-top:8px">'
            f'超大文件 ({len(oversized)} 个)'
            f'</div>'
            f'<table class="data-table">'
            f'<col style="width:50%"><col style="width:20%" class="num"><col style="width:30%">'
            f'<tr><th>文件</th><th class="num">行数</th><th>建议</th></tr>{o_rows}</table>'
        )

    audit_errors_list = [r for r in audit_results if "error" in r]
    audit_errors = len(audit_errors_list)
    audit_results = [r for r in audit_results if "error" not in r]
    flag_items = result.get("flag_items", [])
    consolidations = result.get("consolidations", [])
    contradictions = result.get("contradictions", [])
    completeness_issues = result.get("completeness_issues", [])
    path_issues = result.get("path_issues", [])
    model_disagreements = result.get("model_disagreements", [])

    if audit_errors:
        # 全部条目同一错误 = 模型/上游整体不可用，逐条列文件是噪声，只报一句
        distinct = {r["error"] for r in audit_errors_list}
        if len(distinct) == 1:
            parts.append(
                f'<br><div style="font-size:12px;font-weight:700;color:#d63031;margin-top:8px">'
                f'LLM 深度审计全部失败 ({audit_errors} 条)：{distinct.pop()[:80]}</div>'
            )
        else:
            err_rows = "".join(
                f'<tr><td class="mem-name">{r["file"][:30]}</td>'
                f'<td style="font-size:11px;color:#636e72">{r["error"][:80]}</td></tr>\n'
                for r in audit_errors_list
            )
            parts.append(
                f'<br><div style="font-size:12px;font-weight:700;color:#e17055;margin-top:8px">'
                f'审计失败 ({audit_errors}/{audit_errors + len(audit_results)} 条，结论未知)</div>'
                f'<table class="data-table">'
                f'<col style="width:35%"><col style="width:65%">'
                f'<tr><th>文件</th><th>错误</th></tr>{err_rows}</table>'
            )

    auto_items = [r for r in audit_results if r.get("action") in ("keep", "demote", None)]

    if auto_items:
        a_rows = ""
        for r in auto_items[:10]:
            action = r.get("action", "")
            if not action and "error" in r:
                action = "error"
            cls = "ok" if action == "keep" else ("warn" if action == "demote" else "err")
            reason = (r.get("reason") or r.get("error", ""))[:80]
            a_rows += (
                f'<tr><td class="mem-name">{r["file"][:30]}</td>'
                f'<td class="{cls}">{action}</td>'
                f'<td style="font-size:12px;color:#636e72">{reason}</td></tr>\n'
            )
        if a_rows:
            parts.append(
                f'<br><table class="data-table">'
                f'<col style="width:35%"><col style="width:10%"><col style="width:55%">'
                f'<tr><th>文件</th><th>操作</th><th>说明</th></tr>{a_rows}</table>'
            )

    if flag_items:
        flag_rows = "".join(
            f'<tr><td class="mem-name">{r["file"][:30]}</td>'
            f'<td style="font-size:12px;color:#636e72">{(r.get("reason") or r.get("error",""))[:60]}</td></tr>\n'
            for r in flag_items
        )
        parts.append(
            f'<br><div style="font-size:12px;font-weight:700;color:#e17055;margin-top:8px">'
            f'待审核 ({len(flag_items)} 条) '
            f'<span style="font-weight:400;font-size:11px;color:#b2bec3">'
            f'需确认后执行 memory_review confirm</span></div>'
            f'<table class="data-table">'
            f'<col style="width:40%"><col style="width:60%">'
            f'<tr><th>文件</th><th>原因</th></tr>{flag_rows}</table>'
        )

    if consolidations:
        c_rows = "".join(
            f'<tr><td class="mem-name">{(c.get("source") or "—")[:20]}</td>'
            f'<td class="mem-name">{(c.get("target") or "—")[:20]}</td>'
            f'<td style="font-size:12px;color:#636e72">'
            f'{(c.get("reason") or c.get("error",""))[:60]}</td></tr>\n'
            for c in consolidations[:5]
        )
        parts.append(
            f'<br><div style="font-size:12px;font-weight:700;color:#6c5ce7;margin-top:8px">'
            f'记忆合并 ({len(consolidations)} 对)</div>'
            f'<table class="data-table">'
            f'<tr><th>来源</th><th>目标</th><th>说明</th></tr>{c_rows}</table>'
        )

    if contradictions:
        x_rows = "".join(
            f'<tr><td class="mem-name">{(c.get("source") or "—")[:20]}</td>'
            f'<td class="mem-name">{(c.get("target") or "—")[:20]}</td>'
            f'<td style="font-size:12px;color:#d63031">{c.get("topic","")[:40]}</td>'
            f'<td style="font-size:12px;color:#636e72">{c.get("claim1","")[:40]} vs {c.get("claim2","")[:40]}</td></tr>\n'
            for c in contradictions
        )
        parts.append(
            f'<br><div style="font-size:12px;font-weight:700;color:#d63031;margin-top:8px">'
            f'记忆矛盾 ({len(contradictions)} 处)</div>'
            f'<table class="data-table">'
            f'<col style="width:25%"><col style="width:25%"><col style="width:20%"><col style="width:30%">'
            f'<tr><th>来源</th><th>目标</th><th>主题</th><th>矛盾</th></tr>{x_rows}</table>'
        )

    if completeness_issues:
        comp_rows = "".join(
            f'<tr><td class="mem-name">{c["name"][:28]}</td>'
            f'<td style="font-size:12px;color:#636e72">{c["segment"]}</td>'
            f'<td style="font-size:12px;color:#d63031">{", ".join(c.get("missing_elements",[]))}</td></tr>\n'
            for c in completeness_issues[:12]
        )
        parts.append(
            f'<br><div style="font-size:12px;font-weight:700;color:#e17055;margin-top:8px">'
            f'完整性不符 ({len(completeness_issues)} 条'
            + (f'，{result["completeness_undetermined"]} 条判定失败' if result.get("completeness_undetermined") else '')
            + ')</div>'
            f'<div style="font-size:11px;color:#b2bec3;margin-bottom:2px">'
            f'已判定 {result.get("completeness_judged", 0)} 条'
            f'，本次新判 {result.get("completeness_new", 0)} 条（LLM 语义判定）</div>'
            f'<table class="data-table">'
            f'<col style="width:30%"><col style="width:15%"><col style="width:55%">'
            f'<tr><th>文件</th><th>段</th><th>缺少要素</th></tr>{comp_rows}</table>'
        )

    overflow = result.get("index_overflow", [])
    if overflow:
        o_rows = "".join(
            f'<tr><td class="mem-name">{o["ns"]}/{o["name"]}</td>'
            f'<td style="font-size:12px;color:#636e72">{o["chars"]} 字</td>'
            f'<td style="font-size:12px;color:#e17055">{"、".join(o["suggest"])}</td></tr>\n'
            for o in overflow[:12]
        )
        parts.append(
            f'<br><div style="font-size:12px;font-weight:700;color:#e17055;margin-top:8px">'
            f'_index 内容溢出 ({len(overflow)} 条)</div>'
            f'<table class="data-table">'
            f'<col style="width:40%"><col style="width:15%"><col style="width:45%">'
            f'<tr><th>文件</th><th>篇幅</th><th>建议迁往</th></tr>{o_rows}</table>'
        )

    missing_desc = result.get("missing_desc", [])
    if missing_desc:
        md_rows = "".join(f'<tr><td class="mem-name">{n[:60]}</td></tr>\n' for n in missing_desc[:12])
        parts.append(
            f'<br><div style="font-size:12px;font-weight:700;color:#e17055;margin-top:8px">'
            f'缺 description ({len(missing_desc)} 条)</div>'
            f'<table class="data-table"><col style="width:100%">'
            f'<tr><th>文件</th></tr>{md_rows}</table>'
        )

    if path_issues:
        p_rows = "".join(
            f'<tr><td class="mem-name">{p["name"][:28]}</td>'
            f'<td style="font-size:11px;color:#d63031">{p["ns"]}</td>'
            f'<td style="font-size:11px;color:#636e72">{", ".join(p.get("broken_paths",[])[:3])}</td></tr>\n'
            for p in path_issues[:8]
        )
        parts.append(
            f'<br><div style="font-size:12px;font-weight:700;color:#d63031;margin-top:8px">'
            f'路径不可达 ({len(path_issues)} 条)</div>'
            f'<table class="data-table">'
            f'<col style="width:30%"><col style="width:15%"><col style="width:55%">'
            f'<tr><th>文件</th><th>空间</th><th>路径</th></tr>{p_rows}</table>'
        )

    if model_disagreements:
        m_rows = "".join(
            f'<tr><td class="mem-name">{d["file"][:28]}</td>'
            f'<td><span class="warn">{d["flash_action"]}</span></td>'
            f'<td><span class="err">{d["qwen_action"]}</span></td>'
            f'<td style="font-size:11px;color:#636e72">flash: {d["flash_reason"][:40]}</td></tr>\n'
            for d in model_disagreements[:10]
        )
        parts.append(
            f'<br><div style="font-size:12px;font-weight:700;color:#e17055;margin-top:8px">'
            f'模型审核分歧 ({len(model_disagreements)} 条)</div>'
            f'<table class="data-table">'
            f'<col style="width:28%"><col style="width:10%"><col style="width:12%"><col style="width:50%">'
            f'<tr><th>文件</th><th>flash</th><th>qwen</th><th>原因</th></tr>{m_rows}</table>'
        )

    return "".join(parts)


# ═══════════════════════════════════════════════════════
# Main entry
# ═══════════════════════════════════════════════════════

def run_memory_health(llm_enabled: bool = False) -> dict:
    """Run memory health check and return structured result dict.

    Auto-cleanup:
      L1 — orphan files (>24h) deleted, broken links removed
      L3 — merge candidates applied, demote_count auto-incremented
      flag — REVIEW REQUIRED (shown in report, not auto-applied)

    Returns:
        dict with keys: stats, orphans, broken_links, overview,
        audit_results, flag_items, consolidations, contradictions,
        completeness_issues, path_issues, model_disagreements,
        cleaned, fixed_links
    """
    fm_cache = _build_fm_cache()
    if not fm_cache:
        return {"error": "memory directory not found", "stats": {}}

    stats = _compute_stats(fm_cache)
    dup_fixed = _fix_dup_frontmatter(_check_dup_frontmatter(fm_cache))
    if dup_fixed:
        fm_cache = _build_fm_cache()
    orphans = _check_orphans(fm_cache)
    broken = _check_broken_links(fm_cache)
    cleaned = _cleanup_orphans(orphans)
    fixed_links = _fix_broken_links(broken, fm_cache)
    segment_refs = _check_segment_references(fm_cache)
    ns_alias = _check_ns_alias(fm_cache)

    result: dict[str, Any] = {
        "stats": stats,
        "orphans": orphans,
        "broken_links": broken,
        "cleaned": len(cleaned),
        "fixed_links": fixed_links,
        "segment_refs": segment_refs,
        "audit_results": [],
        "flag_items": [],
        "consolidations": [],
        "contradictions": [],
        "completeness_issues": [],
        "completeness_undetermined": 0,
        "completeness_judged": 0,
        "completeness_new": 0,
        "path_issues": [],
        "model_disagreements": [],
        "missing_desc": _check_missing_desc(fm_cache),
        "ns_alias": ns_alias,
        "index_overflow": _check_index_overflow(fm_cache),
        "sensitive": [{"name": fm.get("name", ""), "ns": fm.get("namespace") or fm["path"].parent.name,
                       "kinds": _sensitive_scan(_strip_audit(fm.get("_body", "")))}
                      for fm in fm_cache if _sensitive_scan(_strip_audit(fm.get("_body", "")))],
        "fixed_frontmatter": dup_fixed,
    }

    if llm_enabled:
        # 互不依赖的 LLM 阶段并行(deep/consolidation/contradiction 只读内存快照 fm_cache)。
        # multi_model_audit 依赖 deep 结果,单独在其后跑。
        with ThreadPoolExecutor(max_workers=3) as ex:
            fut_deep = ex.submit(_deep_audit, fm_cache)
            fut_consol = ex.submit(_consolidation_pass, fm_cache)
            fut_contr = ex.submit(_detect_contradictions, fm_cache)
            audit_results = fut_deep.result()
            consolidations = fut_consol.result()
            contradictions = fut_contr.result()
        result["audit_results"] = audit_results
        result["flag_items"] = [r for r in audit_results if r.get("action") == "flag"]
        result["consolidations"] = consolidations
        result["contradictions"] = contradictions
        comp = _check_completeness(fm_cache)
        result["completeness_issues"] = comp["issues"]
        result["completeness_undetermined"] = comp["undetermined"]
        result["completeness_judged"] = comp["judged"]
        result["completeness_new"] = comp["new"]
        result["path_issues"] = _verify_file_paths(fm_cache)
        result["model_disagreements"] = _multi_model_audit(fm_cache, flash_results=audit_results)

        all_issues = (result["completeness_issues"] + result["path_issues"]
                      + result["model_disagreements"])
        _write_review_json(result["flag_items"], all_issues)
        _create_memory_review_tasks(result["flag_items"], all_issues)

    return result


def health_snapshot() -> dict:
    """Lightweight L1 snapshot for extraction prompt (no auto-cleanup, no LLM)."""
    fm_cache = _build_fm_cache()
    return {
        "segment_refs": _check_segment_references(fm_cache),
        "stats": _compute_stats(fm_cache),
    }
