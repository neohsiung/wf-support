# 由 dev-standard v0.24.0 產生，請勿手改；要改請改 dev-standard 的 components/pr-checks，再跑 sync.py update
"""七項 PR 檢查＋CI＋R2 reviewer 條件。純函式，不碰網路、不起子行程。

資料由 gh.py 取得，決策在 merge.py。repo 差異全在 PR.cfg（來自 .dev-standard/risk.json）。
"""
from __future__ import annotations

import fnmatch
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from pr_checks import risk

MAX_BODY = 100_000
BAD_ACCEPT = re.compile(r"驗收.*(沒過|驗不了)")
DERIVED = re.compile(r"(?m)^DERIVED[:：][^\n]*$")
GENERAL = re.compile(r"通用\s*[？?：:]\s*(?:是|否)(?!\s*[／｜|]\s*[是否])")
ISSUE = re.compile(r"(?i)\b(?:refs|closes)\s+[\w./-]*#\d+")
NO_ISSUE = re.compile(r"(?i)no-issue")
OK_CI = ("SUCCESS", "SKIPPED", "NEUTRAL")


@dataclass(frozen=True)
class CIRun:
    """一筆 CI 結果出自哪一次執行；只有判「取消是否已被取代」時用得到。"""
    workflow: object          # (workflow_id, event, head_branch)；None＝不明
    run_id: str
    started: object           # ISO 8601 字串
    completed: object
    run_number: object        # 觸發順序；重跑同一個 run 不變


@dataclass
class PR:
    number: int
    head_sha: str
    title: str
    body: str
    files: list
    draft: bool
    mergeable: bool
    cfg: dict
    classifier_level: object = None          # classifier 的結論 R0–R3，沒設 classifier 為 None
    ci: list = field(default_factory=list)   # [(名稱, 結論) 或 (名稱, 結論, CIRun)]
    comments: list = field(default_factory=list)  # [(作者, 內文)]
    other_pr_files: dict = field(default_factory=dict)  # {PR 編號: [檔]}
    other_pr_meta: dict = field(default_factory=dict)   # {PR 編號: {head_ref, base_ref, head_sha, ancestor}}；缺就當作沒有疊鏈關係
    head_ref: object = None                  # 本 PR 的 head 分支；None＝不明（不認疊鏈）
    automerge_off: bool = False
    trusted: tuple = ()
    base: object = None                      # PR 的 base 分支；None＝不明
    default_branch: object = None            # repo 預設分支；None＝不明（不明就不自動合併）
    bootstrap: bool = False                  # base 還沒有 risk.json，暫用本 PR 加入的版本


@dataclass
class Result:
    name: str
    ok: bool
    detail: str = ""


def declared(pr: PR):
    return risk.declared_level(pr.body)


def computed(pr: PR) -> str:
    return risk.classify(pr.files, pr.cfg, pr.classifier_level)[0]


def effective(pr: PR) -> str:
    """合併決定用的級：宣告與路徑算出的取高。"""
    return risk.effective(declared(pr), computed(pr))


def has_marker(pr: PR, kind: str) -> bool:
    """受信任作者在當前 head 上留的獨立一行 `<kind> <sha 前 7 碼以上>`。head 一變就失效。"""
    for author, text in pr.comments:
        if author not in pr.trusted:
            continue
        for sha in re.findall(rf"^{re.escape(kind)}[ \t]+([0-9a-fA-F]{{7,40}})[ \t]*$", text, re.M):
            if pr.head_sha.lower().startswith(sha.lower()):
                return True
    return False


def misplaced_hint(pr: PR, kind: str) -> str:
    """受信任作者留了 `<kind>` 但不在行首（例如前面有 `[ops→all]` 前綴）時回提示，否則回空字串。

    只用在 has_marker 已經找不到的時候，讓作者知道是格式錯，不是沒留。不改變判定。
    """
    for author, text in pr.comments:
        if author not in pr.trusted:
            continue
        if any(kind in line and not line.startswith(kind) for line in text.splitlines()):
            return f"；偵測到不在行首的 `{kind}`，標記要單獨一行（前面不能有前綴、引用符號或其他字）"
    return ""


def check_scope(pr):
    ok = has_marker(pr, "SCOPE: OK")
    return Result("1-範圍相符", ok, "" if ok else f"缺 `SCOPE: OK {pr.head_sha[:8]}` 留言（說明與改動對得上，head 變了要重留）" + misplaced_hint(pr, "SCOPE: OK"))


def check_risk(pr):
    ok, msg = risk.check(pr.files, pr.body, pr.cfg, pr.classifier_level)
    if ok and not pr.cfg["r3_globs"] and not pr.cfg["classifier"]:
        msg += "；警告：risk.json 的 r3_globs 與 classifier 都是空的，R3 只能靠宣告"
    return Result("2-風險級", ok, msg)


def check_files(pr):
    pats = risk.BUILTIN_FORBIDDEN + pr.cfg["forbidden"]
    bad = [f for f in pr.files if any(re.search(p, risk.norm(f)) for p in pats)]
    m = re.search(r"^範圍：(.+)$", pr.body, re.M)
    if m:
        globs = [g.strip() for g in re.split(r"[,，]", m.group(1)) if g.strip()]
        bad += [f for f in pr.files if not any(fnmatch.fnmatch(f, g) for g in globs)]
    bad = sorted(set(bad))
    return Result("3-檔案範圍", not bad, "" if not bad else "不在允許範圍：" + "、".join(bad))


def check_outward(pr):
    hit = [f for f in pr.files if risk.is_outward(f, pr.cfg)]
    d = declared(pr)
    if hit and d not in ("R2", "R3"):
        return Result("4-對外影響", False, "改到對外／上架／部署檔，宣告至少 R2：" + "、".join(hit))
    return Result("4-對外影響", True)


def stacked_by_refs(base, head_ref, meta: dict) -> bool:
    """疊鏈的分支名判準（純函式，gh.py 用它決定要不要再呼叫 compare API）：
    本 PR 的 base 是對方的 head 分支（我疊在它上面），或對方的 base 是本 PR 的 head 分支（它疊在我上面）。"""
    if base and meta.get("head_ref") and base == meta["head_ref"]:
        return True
    return bool(head_ref and meta.get("base_ref") and head_ref == meta["base_ref"])


def is_stacked(pr: PR, n) -> bool:
    """同一疊鏈＝對方的 head 是本 PR head 的祖先（gh.py 查出 ancestor），或分支名銜接。疊鏈必然共用檔案，不算衝突。"""
    meta = pr.other_pr_meta.get(n)
    return bool(meta) and (bool(meta.get("ancestor")) or stacked_by_refs(pr.base, pr.head_ref, meta))


def check_conflict(pr):
    """與其他開著的非 draft PR 改同檔：編號小（較老）的先合、通過；編號大的紅燈並指出該等誰。
    其他 PR 比我新就不擋我（輪到它們等我）。疊鏈照舊不算衝突。"""
    mine = set(pr.files)
    overlap = {n: sorted(mine & set(fs)) for n, fs in pr.other_pr_files.items() if mine & set(fs)}
    stacked = sorted(n for n in overlap if is_stacked(pr, n))
    clash = {n: fs for n, fs in overlap.items() if n not in stacked and n < pr.number}
    note = "疊鏈：" + "、".join(f"#{n}" for n in stacked) + "（依序合，不算衝突）" if stacked else ""
    if clash:
        waits = "；".join(f"等 #{n} 先合，再併 main 重跑（共用：{', '.join(fs)}）" for n, fs in sorted(clash.items()))
        return Result("5-無衝突", False, waits + ("；" + note if note else ""))
    return Result("5-無衝突", True, note)


def check_derived(pr):
    lines = DERIVED.findall(pr.body)
    if not lines:
        return Result("6-DERIVED", False, "PR 內文缺 `DERIVED:` 行")
    if not any(GENERAL.search(x) for x in lines):
        return Result("6-DERIVED", False, "DERIVED 行沒有填好的 `通用：是|否`（範本的 <是｜否> 佔位不算）")
    return Result("6-DERIVED", True)


def check_refs(pr):
    """選用（risk.json 的 require_issue_ref）：有 Refs／Closes #N，或寫 no-issue。"""
    if not pr.cfg["require_issue_ref"]:
        return None
    ok = bool(ISSUE.search(pr.body) or NO_ISSUE.search(pr.body))
    return Result("6b-Refs", ok, "" if ok else "沒有 `Refs #N` 或 `Closes #N`（沒有對應 issue 請寫 no-issue）")


def check_acceptance(pr):
    bad = BAD_ACCEPT.findall(pr.body)
    return Result("7-驗收", not bad, "" if not bad else "驗收有「沒過」或「驗不了」")


def _when(value):
    """ISO 8601 → datetime；缺、看不懂、或 GitHub 表示「沒有」的零值都回 None。"""
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.year > 1 and t.tzinfo else None


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _repeated_names(entries) -> set:
    """同一個 run 裡多於一筆的 job 名：分不出哪個對哪個，該名一律不取代。"""
    seen = Counter((e[2].run_id, e[0]) for e in entries if len(e) > 2 and e[2] is not None)
    return {name for (_, name), n in seen.items() if n > 1}


def _replaces(new, old) -> bool:
    """new 能不能取代被取消的 old（DD-2026-1248）。任一條件證明不了就是不能。
    新舊看 run_number（觸發順序）：重跑舊 run 會拿到新的起訖時間。
    「成功在取消那次結束後才開始」是 concurrency 取消舊 run 的順序；兩次重疊不算被取代。"""
    if len(new) < 3 or len(old) < 3 or new[1].upper() != "SUCCESS" or new[0] != old[0]:
        return False
    a, b = old[2], new[2]
    if a is None or b is None or a.workflow is None or a.workflow != b.workflow:
        return False
    first, later = _number(a.run_number), _number(b.run_number)
    if first is None or later is None or later <= first:
        return False
    began, ended, after = _when(a.started), _when(a.completed), _when(b.started)
    return None not in (began, ended, after) and after > began and after >= ended


def check_ci(pr):
    """每一筆都要過；唯一例外是 CANCELLED 且有取代它的成功，略過哪幾筆寫在說明欄。"""
    kept, dropped, repeated = [], [], _repeated_names(pr.ci)
    for e in pr.ci:
        cancelled = e[1].upper() == "CANCELLED" and e[0] not in repeated
        new = next((n for n in pr.ci if _replaces(n, e)), None) if cancelled else None
        if new is None:
            kept.append((e[0], e[1]))
        else:
            dropped.append(f"{e[0]}（run {e[2].run_id} 取消，run {new[2].run_id} 成功）")
    ok = bool(kept) and all(s.upper() in OK_CI for _, s in kept)
    notes = [] if ok else ["CI 未全綠或沒有任何檢查：" + str(kept)]
    if dropped:
        notes.append("略過已被取代的取消：" + "、".join(dropped))
    return Result("CI 全綠", ok, "；".join(notes))


def check_r2_review(pr):
    if risk.ORDER.index(effective(pr)) < 2:
        return Result("R2-reviewer", True, "非 R2，不需要")
    ok = has_marker(pr, "REVIEW: PASS")
    return Result("R2-reviewer", ok, "" if ok else f"R2 缺受信任作者的 `REVIEW: PASS {pr.head_sha[:8]}` 留言" + misplaced_hint(pr, "REVIEW: PASS"))


def run_all(pr: PR, ci_mode: bool = False):
    """ci_mode：只做靜態項；不看 CI 結論、留言標記、其他 PR。"""
    if len(pr.body) > MAX_BODY:  # 超長描述不進後面的 regex（避免退化）
        return [Result("0-描述長度", False, f"描述 {len(pr.body)} 字元，超過上限 {MAX_BODY}")]
    res = [check_risk(pr), check_files(pr), check_outward(pr), check_derived(pr), check_refs(pr), check_acceptance(pr)]
    res = [r for r in res if r is not None]
    if ci_mode:
        res += [Result("1-範圍相符", True, "CI 模式略過"), Result("5-無衝突", True, "CI 模式略過")]
    else:
        res += [check_scope(pr), check_conflict(pr), check_ci(pr), check_r2_review(pr)]
    return sorted(res, key=lambda r: r.name)
