"""Tests for _health completeness judging. Run: python3 test_completeness.py"""
import json
import tempfile
from pathlib import Path

import _health

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  FAIL [{name}]: {detail}")


orig_call = _health._call_llm
orig_state = _health._COMPLETENESS_STATE
orig_dismissed = _health.DISMISSED_FILE
replies = {}
_health._call_llm = lambda prompt, **kw: replies.get("reply", '{"verdict":"complete"}')

# truncated body: LLM says incomplete due to truncation -> must be complete
replies["reply"] = '{"verdict":"incomplete","missing":"正文被截断"}'
fm = {"name": "x", "description": "", "segment": "deps", "_body": "长" * 2000}
v = _health._completeness_entry(fm)
check("truncated-not-incomplete", v["verdict"] == "complete", v)

# short body: genuine incomplete preserved
fm = {"name": "x", "description": "", "segment": "design", "_body": "只有一句话"}
v = _health._completeness_entry(fm)
check("short-incomplete", v["verdict"] == "incomplete" and "截断" in v["missing"], v)

# design advisory goes to note, verdict complete when complete
replies["reply"] = '{"verdict":"complete","note":"可为 sop 段"}'
v = _health._completeness_entry(fm)
check("advisory-note", v["verdict"] == "complete" and v["advisory"] == "可为 sop 段", v)

# error verdict is forced re-judge next round
tmp = Path(tempfile.mkdtemp())
f = tmp / "design" / "a.md"
f.parent.mkdir()
f.write_text("body")
_health._COMPLETENESS_STATE = tmp / ".state.json"
_health.DISMISSED_FILE = tmp / ".dismissed"
_health._COMPLETENESS_STATE.write_text(json.dumps({str(f): {"mtime": f.stat().st_mtime, "verdict": "error"}}))
replies["reply"] = '{"verdict":"complete"}'
fmc = [{"name": "a", "segment": "design", "path": f, "namespace": "", "_body": "x"}]
r = _health._check_completeness(fmc)
check("error-rejudged", r["new"] == 1, r)

# mtime match + non-error -> not re-judged
r = _health._check_completeness(fmc)
check("cached-skip", r["new"] == 0, r)

# dismissed incomplete not counted
_health._COMPLETENESS_STATE.write_text(json.dumps({str(f): {"mtime": f.stat().st_mtime, "verdict": "incomplete", "missing": "m"}}))
_health.DISMISSED_FILE.write_text("a\n")
check("dismissed-excluded", _health._check_completeness(fmc)["issues"] == [])
_health.DISMISSED_FILE.write_text("")

_health._call_llm = orig_call
_health._COMPLETENESS_STATE = orig_state
_health.DISMISSED_FILE = orig_dismissed
print(f"passed={passed} failed={failed}")
raise SystemExit(1 if failed else 0)
