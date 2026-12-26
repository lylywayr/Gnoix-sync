#!/usr/bin/env python3
"""gnosync (GitHub Actions 版) — 每天把 <login>/Gnoix fork 与上游 oilycn/Gnoix 同步。

由 Gnoix-sync 仓库的 .github/workflows/sync.yml 定时触发:
  * GH_TOKEN   = PAT (secrets.GH_PAT), 用于读上游状态 / merge-upstream / 补 tag / 重建 fork
  * GITHUB_TOKEN = 本仓库 workflow token (actions: write), 用于停止条件时禁用本 workflow
  * 上游用不可变 repo id (1427858501) 定位
  * 上游 404/410 (删库) 或 archived/disabled -> 写 STOPPED + state.stopped, 并 PUT .../actions/workflows/sync.yml/disable
  * 默认分支: merge-upstream 快进; 409/422 冲突时回退 git fetch --depth=1 + force push
  * 标签: 上游有、fork 没有的 tag 用 git refs API 补建
  * 每次运行写 state.json / sync.log, 由 workflow 提交回仓库 (保持仓库活跃, 避免 60 天无活动被停 schedule)
环境变量: UPSTREAM_ID_OVERRIDE (测试用), DRY_RUN=1 (stop 测试, 不禁用 workflow)
"""
import base64
import http.client
import json
import os
import ssl
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATE = BASE / "state.json"
LOG = BASE / "sync.log"
STOP_MARK = BASE / "STOPPED"
REPO_DIR = BASE / ".gitwork"

DEFAULT_UPSTREAM_ID = 1427858501          # oilycn/Gnoix
FORK_NAME = "Gnoix"
WORKFLOW_FILE = "sync.yml"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(event, **kw):
    rec = {"ts": now_iso(), "event": event}
    rec.update(kw)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(json.dumps(rec, ensure_ascii=False))


def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE)


def api(method, path, token, payload=None, ok=(200, 201, 202, 204),
        accept=(404, 409, 410, 422), tries=8, per_try=30):
    """GitHub REST call with retries on TLS reset / 5xx / secondary rate limit."""
    url = path if path.startswith("http") else "https://api.github.com" + path
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "gnosync-actions/1.0",
        "Content-Type": "application/json",
    }
    last = None
    for attempt in range(1, tries + 1):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=per_try) as r:
                code, body = r.status, r.read()
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read()
        except (urllib.error.URLError, ssl.SSLError, OSError, TimeoutError,
                ConnectionError, http.client.HTTPException) as e:
            last = f"{type(e).__name__}: {e}"
            time.sleep(min(3 + attempt * 2, 20))
            continue
        try:
            parsed = json.loads(body) if body else None
        except Exception:
            parsed = {"raw": body[:300].decode("utf-8", "replace")}
        if code == 403 and isinstance(parsed, dict) and "rate limit" in json.dumps(parsed).lower():
            last = "403 rate limit"
            time.sleep(min(20 + attempt * 10, 60))
            continue
        if code in ok or code in accept:
            return code, parsed
        last = f"HTTP {code}: {str(parsed)[:200]}"
        if 500 <= code < 600:
            time.sleep(min(3 + attempt * 2, 20))
            continue
        return code, parsed
    raise RuntimeError(f"api failed {method} {path}: {last}")


def disable_workflow(repo_slug, dry):
    if dry:
        log("disable_workflow_dry_run", repo=repo_slug)
        return
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if not tok:
        log("disable_workflow_no_token")
        return
    code, rsp = api("PUT", f"/repos/{repo_slug}/actions/workflows/{WORKFLOW_FILE}/disable",
                    token=tok, ok=(204, 200))
    log("disable_workflow", repo=repo_slug, code=code)


def do_stop(reason, repo_slug, dry):
    if dry:
        log("stop_dry_run", reason=reason)
        return 0
    st = load_state()
    st.update(stopped=True, stopped_reason=reason, stopped_at=now_iso())
    save_state(st)
    STOP_MARK.write_text(now_iso() + " " + reason + "\n", encoding="utf-8")
    log("stop", reason=reason)
    disable_workflow(repo_slug, dry)
    return 0


def git_force_reset(login, up_full, branch, token):
    """Fallback: shallow fetch upstream branch + force push to fork.

    认证走 GIT_CONFIG_* 环境变量注入 Authorization 头, 不写 remote URL / 配置文件。
    """
    REPO_DIR.mkdir(parents=True, exist_ok=True)

    def g(*args, timeout=600):
        try:
            return subprocess.run(["git", *args], cwd=REPO_DIR, capture_output=True,
                                  text=True, timeout=timeout)
        except Exception as e:
            class R:
                returncode = -1
                stdout = ""
                stderr = str(e)
            return R()

    if not (REPO_DIR / ".git").exists():
        r = g("init", "-b", branch)
        if r.returncode != 0:
            log("git_init_failed", err=r.stderr.strip()[:300])
            return False
    if g("remote", "get-url", "origin").returncode != 0:
        g("remote", "add", "origin", f"https://github.com/{login}/{FORK_NAME}.git")

    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = os.environ.copy()
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
    env["GIT_CONFIG_VALUE_0"] = "AUTHORIZATION: basic " + auth

    def ge(*args, timeout=600):
        global_env = env
        try:
            return subprocess.run(["git", *args], cwd=REPO_DIR, capture_output=True,
                                  text=True, timeout=timeout, env=global_env)
        except Exception as e:
            class R:
                returncode = -1
                stdout = ""
                stderr = str(e)
            return R()

    ok = False
    for attempt in range(1, 4):
        r = ge("fetch", "--depth=1", f"https://github.com/{up_full}.git",
               f"refs/heads/{branch}:refs/gnosync/upstream")
        if r.returncode == 0:
            ok = True
            break
        log("git_fetch_retry", attempt=attempt, err=r.stderr.strip()[:300])
        time.sleep(5)
    if not ok:
        return False
    for attempt in range(1, 4):
        r = ge("push", "--force", "origin", f"refs/gnosync/upstream:refs/heads/{branch}")
        if r.returncode == 0:
            return True
        log("git_push_retry", attempt=attempt, err=r.stderr.strip()[:300])
        time.sleep(5)
    return False


def list_tags(token, repo_path):
    tags, page = {}, 1
    while True:
        c, d = api("GET", f"{repo_path}/tags?per_page=100&page={page}", token=token,
                   accept=(404, 409, 410, 422, 451))
        if c != 200 or not isinstance(d, list) or not d:
            break
        for t in d:
            tags[t["name"]] = t["commit"]["sha"]
        if len(d) < 100:
            break
        page += 1
    return tags


def sync_tags(token, fork_full, upstream_id):
    up_tags = list_tags(token, f"/repositories/{upstream_id}")
    fk_tags = list_tags(token, f"/repos/{fork_full}")
    created, failed = [], []
    for name, sha in up_tags.items():
        if name in fk_tags:
            continue
        c, r = api("POST", f"/repos/{fork_full}/git/refs", token=token,
                   payload={"ref": f"refs/tags/{name}", "sha": sha},
                   ok=(201,), accept=(409, 422))
        if c == 201:
            created.append(name)
        else:
            failed.append(f"{name}:{c}")
    return created, failed


def run():
    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        raise RuntimeError("GH_TOKEN secret missing")
    repo_slug = os.environ.get("GITHUB_REPOSITORY", "").strip() or "unknown"
    dry = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
    upstream_id = os.environ.get("UPSTREAM_ID_OVERRIDE", "").strip() or str(DEFAULT_UPSTREAM_ID)
    log("start", repo=repo_slug, upstream_id=upstream_id, dry_run=dry)

    st = load_state()
    if st.get("stopped"):
        log("skip", reason="stopped", detail=st.get("stopped_reason"))
        return 0

    # 1. upstream state (by immutable repo id)
    code, up = api("GET", f"/repositories/{upstream_id}", token=token)
    if code in (404, 410):
        return do_stop(f"upstream deleted (repo id {upstream_id}, HTTP {code})", repo_slug, dry)
    if code != 200:
        raise RuntimeError(f"upstream lookup HTTP {code}: {str(up)[:200]}")
    if up.get("archived"):
        return do_stop("upstream archived", repo_slug, dry)
    if up.get("disabled"):
        return do_stop("upstream disabled", repo_slug, dry)
    up_full = up["full_name"]
    branch = up["default_branch"]

    # 2. fork present?
    code, me = api("GET", "/user", token=token)
    login = me["login"]
    fork_full = f"{login}/{FORK_NAME}"
    code, fk = api("GET", f"/repos/{fork_full}", token=token)
    if code == 404:
        c, r = api("POST", f"/repos/{up_full}/forks", token=token, payload={},
                   ok=(202, 201), accept=(403, 404, 422))
        log("fork_create", status=c, msg="" if c in (201, 202) else str(r)[:200])
        if c not in (201, 202):
            raise RuntimeError(f"fork create HTTP {c}: {str(r)[:200]}")
        for _ in range(24):
            time.sleep(5)
            code, fk = api("GET", f"/repos/{fork_full}", token=token)
            if code == 200:
                break
        if code != 200:
            raise RuntimeError(f"fork not ready after create, HTTP {code}")
    elif code != 200:
        raise RuntimeError(f"fork lookup HTTP {code}: {str(fk)[:200]}")

    # 3. branch head compare
    c, ub = api("GET", f"/repositories/{upstream_id}/branches/{branch}", token=token)
    if c != 200:
        raise RuntimeError(f"upstream branch HTTP {c}: {str(ub)[:200]}")
    up_sha = ub["commit"]["sha"]
    c, fb = api("GET", f"/repos/{fork_full}/branches/{branch}", token=token)
    fork_sha = fb["commit"]["sha"] if c == 200 else None

    branch_result = ""
    if fork_sha == up_sha:
        branch_result = "up-to-date"
    else:
        c, r = api("POST", f"/repos/{fork_full}/merge-upstream", token=token,
                   payload={"branch": branch}, ok=(200,), accept=(409, 422))
        if c == 200:
            branch_result = "fast-forward"
        else:
            log("merge_upstream_conflict", code=c, resp=str(r)[:200])
            if git_force_reset(login, up_full, branch, token):
                branch_result = "force-reset"
            else:
                branch_result = f"failed-{c}"

    new_fork_sha = None
    for _ in range(4):
        c, fb2 = api("GET", f"/repos/{fork_full}/branches/{branch}", token=token)
        new_fork_sha = fb2["commit"]["sha"] if c == 200 else None
        if new_fork_sha == up_sha:
            break
        time.sleep(3)

    # 4. tags
    created, failed = sync_tags(token, fork_full, upstream_id)

    branch_ok = branch_result in ("up-to-date", "fast-forward", "force-reset") and new_fork_sha == up_sha
    st = load_state()
    st.update(
        last_checked=now_iso(),
        upstream=up_full,
        upstream_id=upstream_id,
        upstream_sha=up_sha,
        fork=fork_full,
        fork_sha=new_fork_sha,
        last_branch_result=branch_result,
        last_tags_created=created,
        last_tags_failed=failed,
        runs=int(st.get("runs", 0)) + 1,
        ok=(branch_ok and not failed),
    )
    save_state(st)
    log("sync", branch=branch_result, upstream_sha=up_sha[:12],
        fork_sha=(new_fork_sha or "none")[:12], tags_created=created,
        tags_failed=failed, in_sync=(new_fork_sha == up_sha))
    return 0 if st["ok"] else 1


def main():
    try:
        return run()
    except Exception as e:
        log("error", err=f"{type(e).__name__}: {e}", tb=traceback.format_exc()[-800:])
        return 1


if __name__ == "__main__":
    sys.exit(main())
