#!/usr/bin/env python3
"""Bounded local task dispatcher (see docs/local-dispatcher.md).

Stdlib only. GitHub is reached only through the `gh` CLI. With no eligible work a pass makes
one `gh issue list` call and never starts an LLM. Commands: run-once, status, cancel, reset, approve.
"""
import argparse
import fcntl
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_CONFIG = "~/.config/hs11-dispatch/config.json"
PROMPT_PATH = Path(__file__).with_name("dispatch_prompt.md")
PERMISSION_MODES = {"default", "acceptEdits", "auto"}
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
LABEL_RE = re.compile(r"^[A-Za-z0-9_.: -]+$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
QUOTA_RE = re.compile(r"usage limit|rate limit|limit reached|quota exceeded|resets at", re.I)
QUOTA_TAIL_BYTES = 8192
SECRET_ENV_RE = re.compile(r"TOKEN|SECRET|PASSWORD|API_KEY|GH_|GITHUB_", re.I)
MAX_RUNTIME_CAP = 18000
MAX_SCOPE_CHARS = 4000
AGENT_LINE = "Agent: local dispatcher (Claude via CLI)"
TERMINAL = ("done", "failed", "cancelled")


GH_TIMEOUT = 120
TICK = 0.2  # supervision poll interval: the resolution of the worker's recorded exit time
TOKEN_RES = [re.compile(p) for p in (rb"gh[pousr]_[A-Za-z0-9]{20,}", rb"github_pat_[A-Za-z0-9_]{20,}",
                                      rb"sk-ant-[A-Za-z0-9_-]{20,}", rb"xox[abpr]-[A-Za-z0-9-]{10,}")]


class ConfigError(Exception):
    pass


class Expired(Exception):
    pass


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    print(f"{iso(utcnow())} dispatch: {msg}", flush=True)


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (TypeError, ValueError):
        return False
    return True


def body_hash(body):
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


def load_config(path):
    p = Path(path).expanduser()
    try:
        raw = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read config {p}: {e}")
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    c = dict(raw)
    c["config_path"] = p
    repo = c.get("repo")
    if not isinstance(repo, str) or not REPO_RE.match(repo):
        raise ConfigError("repo must be exactly 'owner/name'")
    c["enabled"] = c.get("enabled", False) is True
    tasks = c.get("tasks", {})
    if not isinstance(tasks, dict):
        raise ConfigError("tasks must be an object keyed by issue number")
    parsed = {}
    for k, v in tasks.items():
        if not str(k).isdigit() or int(k) <= 0 or not isinstance(v, dict):
            raise ConfigError("tasks keys must be positive issue numbers")
        scope, h = v.get("scope"), v.get("issue_body_sha256")
        if not isinstance(scope, str) or not scope.strip() or len(scope) > MAX_SCOPE_CHARS:
            raise ConfigError(f"tasks[{k}].scope must be non-empty text up to {MAX_SCOPE_CHARS} chars")
        if not isinstance(h, str) or not SHA_RE.match(h):
            raise ConfigError(f"tasks[{k}].issue_body_sha256 must be a sha256 hex digest")
        parsed[int(k)] = {"scope": scope, "issue_body_sha256": h}
    c["tasks"] = parsed
    allow = c.get("issue_allowlist", [])
    if not isinstance(allow, list) or not all(isinstance(i, int) and not isinstance(i, bool) and i > 0
                                              for i in allow):
        raise ConfigError("issue_allowlist must be a list of positive integers")
    c["issue_allowlist"] = sorted(set(allow) | set(parsed))
    for k, d in (("ready_label", "agent:ready"), ("claimed_label", "agent:claimed"),
                 ("cancel_label", "agent:cancel")):
        c[k] = c.get(k, d)
        if not isinstance(c[k], str) or not LABEL_RE.match(c[k]):
            raise ConfigError(f"invalid {k}")
    c["max_runtime_s"] = c.get("max_runtime_s", MAX_RUNTIME_CAP)
    if not isinstance(c["max_runtime_s"], (int, float)) or not 0 < c["max_runtime_s"] <= MAX_RUNTIME_CAP:
        raise ConfigError(f"max_runtime_s must be in (0, {MAX_RUNTIME_CAP}]")
    c["max_attempts"] = c.get("max_attempts", 2)
    if not isinstance(c["max_attempts"], int) or not 1 <= c["max_attempts"] <= 3:
        raise ConfigError("max_attempts must be 1..3")
    c["quota_backoff_s"] = c.get("quota_backoff_s", 1800)
    c["poll_s"] = c.get("poll_s", 45)
    c["kill_grace_s"] = c.get("kill_grace_s", 10)
    c["caffeinate"] = c.get("caffeinate", True) is True
    c["model"] = c.get("model", "opus")
    if not isinstance(c["model"], str) or not re.match(r"^[A-Za-z0-9_.\[\]-]+$", c["model"]):
        raise ConfigError("invalid model")
    c["permission_mode"] = c.get("permission_mode", "auto")
    if c["permission_mode"] not in PERMISSION_MODES:
        raise ConfigError(f"permission_mode must be one of {sorted(PERMISSION_MODES)}")
    cmd = c.get("claude_cmd", ["claude", "-p"])
    if not isinstance(cmd, list) or not cmd or not all(isinstance(a, str) for a in cmd):
        raise ConfigError("claude_cmd must be a non-empty list of strings")
    if any(a.startswith("--dangerously") or "bypassPermissions" in a for a in cmd):
        raise ConfigError("claude_cmd must not bypass permissions")
    c["claude_cmd"] = cmd
    auth = c.get("auth_cmd", [cmd[0], "auth", "status"])
    if not isinstance(auth, list) or not all(isinstance(a, str) for a in auth):
        raise ConfigError("auth_cmd must be a list of strings")
    c["auth_cmd"] = auth
    c["state_dir"] = Path(c.get("state_dir", "~/.local/state/hs11-dispatch")).expanduser()
    c["worktree_root"] = Path(c.get("worktree_root", "~/.local/share/hs11-dispatch/worktrees")).expanduser()
    c["repo_checkout"] = Path(c.get("repo_checkout", Path(__file__).resolve().parents[2])).expanduser()
    until = c.get("active_until")
    c["active_until_dt"] = None
    if until:
        try:
            dt = datetime.fromisoformat(until)
        except (TypeError, ValueError):
            raise ConfigError("active_until is not an ISO datetime")
        if dt.tzinfo is None:
            raise ConfigError("active_until needs a UTC offset")
        c["active_until_dt"] = dt
    return c


def _killpg_quiet(pgid):
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


_GH_PROCS = set()  # in-flight gh subprocesses (each in its own process group), killed at cleanup
_GH_LOCK = threading.Lock()
_GH_DENY = set()  # watchdog thread idents closed by cleanup


def default_gh(args, input=None, timeout=GH_TIMEOUT):
    env = dict(os.environ, GH_HOST="github.com")
    with _GH_LOCK:  # spawn and register atomically, so a cleanup sweep never misses a live lookup
        if threading.get_ident() in _GH_DENY:
            raise RuntimeError("gh lookups are closed for this watchdog")
        p = subprocess.Popen(["gh", *map(str, args)], stdin=subprocess.PIPE if input is not None else None,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                             start_new_session=True)
        _GH_PROCS.add(p)
    try:
        out, _ = p.communicate(input=input, timeout=timeout)
    except BaseException:
        _killpg_quiet(p.pid)
        try:
            p.communicate(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        with _GH_LOCK:
            _GH_PROCS.discard(p)
    return p.returncode, out


def kill_gh_procs(close_thread=None):
    """Kill in-flight gh lookups. With close_thread, that (watchdog) thread may start no new lookup afterwards:
    the deny entry and the snapshot are taken under the same lock that guards spawning."""
    with _GH_LOCK:
        if close_thread is not None and close_thread.ident is not None:
            _GH_DENY.add(close_thread.ident)
        procs = list(_GH_PROCS)
    for p in procs:
        _killpg_quiet(p.pid)


def git(args, cwd=None):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=300)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def remote_matches(url, repo):
    """True only for github.com/<repo> over https or ssh."""
    u = re.escape(repo)
    return bool(re.fullmatch(rf"(https://github\.com/|git@github\.com:|ssh://git@github\.com/){u}(\.git)?/?", url))


def secret_values():
    return [v.encode() for k, v in os.environ.items() if SECRET_ENV_RE.search(k) and len(v) >= 8]


def redact(data, secrets):
    for v in secrets:
        data = data.replace(v, b"[REDACTED]")
    for rx in TOKEN_RES:
        data = rx.sub(b"[REDACTED]", data)
    return data


def pump_redacted(src, dst, secrets):
    try:
        for line in iter(lambda: src.readline(65536), b""):
            dst.write(redact(line, secrets))
            dst.flush()
    except (OSError, ValueError):
        pass
    finally:
        src.close()


def worker_env():
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV_RE.search(k)}
    cfg = [("commit.gpgsign", "false"), ("credential.https://github.com.helper", "!gh auth git-credential")]
    env["GIT_CONFIG_COUNT"] = str(len(cfg))
    for i, (k, v) in enumerate(cfg):
        env[f"GIT_CONFIG_KEY_{i}"] = k
        env[f"GIT_CONFIG_VALUE_{i}"] = v
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


class Dispatcher:
    def __init__(self, cfg, gh=default_gh, now=utcnow):
        self.c = cfg
        self.gh = gh
        self.now = now
        self.state = cfg["state_dir"]
        self._lock_fd = None

    # ---- local state -------------------------------------------------
    def task_path(self, n):
        return self.state / "tasks" / f"{n}.json"

    def read_task(self, n):
        try:
            return json.loads(self.task_path(n).read_text())
        except (OSError, ValueError):
            return None

    def write_task(self, n, rec):
        p = self.task_path(n)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, indent=2, sort_keys=True))
        os.replace(tmp, p)

    def disabled(self):
        return (not self.c["enabled"]) or (self.state / "DISABLED").exists()

    def expired(self):
        until = self.c["active_until_dt"]
        return until is None or until <= self.now()

    def backoff_until(self):
        try:
            return datetime.fromisoformat((self.state / "backoff_until").read_text().strip())
        except (OSError, ValueError):
            return None

    def set_backoff(self, seconds):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "backoff_until").write_text(iso(self.now() + timedelta(seconds=seconds)))

    def cancel_requested(self, n):
        return (self.state / "cancel" / str(n)).exists()

    # ---- lock (flock: the kernel drops it if we die) ----------------
    def lock_held_elsewhere(self):
        """Read-only probe; creates nothing."""
        p = self.state / "lock"
        if not p.exists():
            return False
        fd = os.open(p, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        finally:
            os.close(fd)
        return False

    def acquire_lock(self):
        self.state.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.state / "lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._lock_fd = fd
        return True

    def release_lock(self):
        if self._lock_fd is not None:
            os.close(self._lock_fd)  # closing drops the flock
            self._lock_fd = None

    # ---- GitHub (via gh only, always github.com) --------------------
    @property
    def repo_arg(self):
        return f"github.com/{self.c['repo']}"

    def remaining(self):
        until = self.c["active_until_dt"]
        return None if until is None else (until - self.now()).total_seconds()

    def call(self, args, bounded=True, input=None, limit=None):
        """Run gh; bounded calls never outlive active_until (nor `limit` seconds, if given)."""
        timeout = GH_TIMEOUT
        if bounded:
            rem = self.remaining()
            if rem is None or rem <= 0:
                raise Expired("active window ended")
            timeout = min(GH_TIMEOUT, rem)
            if limit is not None:
                timeout = min(timeout, max(limit, 0.01))
        return self.gh(args, input=input, timeout=timeout)

    def list_ready(self):
        rc, out = self.call(["issue", "list", "--repo", self.repo_arg, "--label", self.c["ready_label"],
                             "--state", "open", "--limit", "100",
                             "--json", "number,title,labels,updatedAt"])
        if rc != 0:
            raise RuntimeError("gh issue list failed")
        return json.loads(out or "[]")

    def view(self, n, fields, bounded=True, limit=None):
        rc, out = self.call(["issue", "view", n, "--repo", self.repo_arg, "--json", fields], bounded,
                            limit=limit)
        if rc != 0:
            return None
        return json.loads(out)

    def issue_labels(self, n, limit=None):
        v = self.view(n, "labels", limit=limit)
        return None if v is None else {l["name"] for l in v.get("labels", [])}

    def edit_labels(self, n, add=None, remove=None, bounded=True):
        args = ["issue", "edit", n, "--repo", self.repo_arg]
        if add:
            args += ["--add-label", add]
        if remove:
            args += ["--remove-label", remove]
        return self.call(args, bounded)[0] == 0

    def comment(self, n, lines, bounded=True):
        return self.call(["issue", "comment", n, "--repo", self.repo_arg, "--body", "\n".join(lines)],
                         bounded)[0] == 0

    def restore_ready(self, n, rec):
        """Hand the issue back to the queue (best effort, not bounded by the window)."""
        try:
            ok = self.edit_labels(n, add=self.c["ready_label"], remove=self.c["claimed_label"], bounded=False)
            v = self.view(n, "updatedAt", bounded=False)
            rec["claim_key"] = f"{n}:{v.get('updatedAt', '')}" if v else rec.get("claim_key")
            return ok
        except Exception as e:  # noqa: BLE001 - best effort
            log(f"restore of #{n} failed ({e.__class__.__name__})")
            return False

    def check_issue(self, n, claimed):
        """Fresh read of the issue. Returns None if fine, else (kind, message).

        kind: 'cancelled' (cancel label), 'changed' (closed / not ready / body differs), 'block'
        (lookup failed). Any exception from the lookup is a block.
        """
        c = self.c
        try:
            v = self.view(n, "state,labels,body")
        except Expired:
            return "block", "active window ended during lookup"
        except Exception as e:  # noqa: BLE001
            return "block", f"lookup failed ({e.__class__.__name__})"
        if v is None:
            return "block", "lookup failed"
        labels = {l["name"] for l in v.get("labels", [])}
        if c["cancel_label"] in labels:
            return "cancelled", "cancel label present"
        if str(v.get("state", "OPEN")).upper() != "OPEN":
            return "changed", "issue is not open"
        t = c["tasks"].get(n)
        if not t or body_hash(v.get("body")) != t["issue_body_sha256"]:
            return "changed", "issue body differs from the approved hash"
        if claimed:
            if c["claimed_label"] not in labels or c["ready_label"] in labels:
                return "labels", "claim labels are not as expected"
        elif c["ready_label"] not in labels:
            return "changed", "ready label is gone"
        return None

    # ---- selection ---------------------------------------------------
    def select(self):
        """Lowest-numbered eligible issue as (number, claim_key) or None."""
        excluded = {self.c["claimed_label"], self.c["cancel_label"]}
        cands = []
        for it in self.list_ready():
            n = it.get("number")
            labels = {l.get("name") for l in it.get("labels", [])}
            if n not in self.c["issue_allowlist"] or labels & excluded:
                continue
            if self.cancel_requested(n):
                log(f"#{n} has a local cancel marker; run `reset {n}` to clear it")
                continue
            rec = self.read_task(n)
            if rec:
                if rec.get("status") == "running" and pid_alive(rec.get("pid")):
                    continue
                if rec.get("status") in TERMINAL or rec.get("attempts", 0) >= self.c["max_attempts"]:
                    continue  # per issue number; only `reset <n>` clears this
            cands.append((n, f"{n}:{it.get('updatedAt', '')}"))
        for n, key in sorted(cands):
            err = self.check_approval(n)
            if err is None:
                return n, key
            log(err)
        return None

    def check_approval(self, n):
        t = self.c["tasks"].get(n)
        if not t:
            return (f"#{n} is allowlisted but has no approved scope; run: dispatch.py approve {n} "
                    "--scope-file <file>")
        v = self.view(n, "body")
        if v is None:
            return f"#{n}: could not read the issue body; skipping"
        if body_hash(v.get("body")) != t["issue_body_sha256"]:
            return (f"#{n}: issue body changed since owner approval; review it, then re-approve with: "
                    f"dispatch.py approve {n} --scope-file <file>")
        return None

    # ---- run ---------------------------------------------------------
    def run_once(self, dry_run=False):
        if self.disabled():
            log("disabled (config enabled=false or DISABLED file); nothing to do")
            return 0
        if self.expired():
            log("active_until missing or past; nothing to do")
            return 0
        bo = self.backoff_until()
        if bo and bo > self.now():
            log(f"backing off until {iso(bo)}")
            return 0
        if dry_run:
            if self.lock_held_elsewhere():
                log("dry-run: another run holds the lock")
                return 0
        elif not self.acquire_lock():
            log("another run holds the lock; exiting")
            return 0
        try:
            return self._pass(dry_run)
        except Expired:
            log("active window ended during the pass; stopping")
            return 0
        finally:
            self.release_lock()

    def _pass(self, dry_run):
        c = self.c
        if not dry_run:
            self.reconcile()
        try:
            pick = self.select()
        except (RuntimeError, ValueError) as e:
            log(f"query failed: {e}")
            return 1
        if not pick:
            log("no eligible issue; no LLM started")
            return 0
        n, key = pick
        branch = f"dispatch/issue-{n}"
        if dry_run:
            log(f"dry-run: would claim #{n} (key {key}), worktree "
                f"{c['worktree_root'] / f'issue-{n}'}, branch {branch}; no changes made")
            return 0
        rc = subprocess.run(c["auth_cmd"], stdin=subprocess.DEVNULL, capture_output=True).returncode \
            if shutil.which(c["auth_cmd"][0]) or os.path.isabs(c["auth_cmd"][0]) else 127
        if rc != 0:
            self.set_backoff(c["quota_backoff_s"])
            log(f"claude is not authenticated (auth check exit {rc}); run `claude` interactively and "
                "log in again. Backing off.")
            return 1
        prev = self.read_task(n) or {}
        if prev.get("attempts", 0) >= c["max_attempts"]:
            return 0
        checkout = c["repo_checkout"]
        rc, url, _ = git(["config", "--get", "remote.origin.url"], cwd=checkout)
        if rc != 0 or not remote_matches(url, c["repo"]):
            log(f"repo_checkout origin does not match github.com/{c['repo']}; refusing")
            return 1
        rc, _, _ = git(["fetch", "origin", "main"], cwd=checkout)
        rc2, base, _ = git(["rev-parse", "origin/main"], cwd=checkout)
        if rc != 0 or rc2 != 0 or not re.fullmatch(r"[0-9a-f]{40}", base):
            log("git fetch/rev-parse of origin/main failed; not claiming")
            return 1
        # fresh re-read right before claiming: open, ready, not cancelled, approved body
        if self.cancel_requested(n):
            log(f"#{n} has a local cancel marker; not claiming")
            return 0
        pre = self.check_issue(n, claimed=False)
        if pre:
            log(f"not claiming #{n}: {pre[1]}")
            return 0
        run_id = f"{self.now().strftime('%Y%m%dT%H%M%S')}-{n}"
        rec = {"status": "running", "attempts": prev.get("attempts", 0) + 1, "claim_key": key,
               "started_at": iso(self.now()), "pid": None, "branch": branch, "log": None,
               "run_id": run_id, "base": base}
        self.write_task(n, rec)
        verdict = None
        try:
            ok = self.edit_labels(n, add=c["claimed_label"], remove=c["ready_label"])
            ok = ok and self.comment(n, ["Status: claimed", AGENT_LINE, f"Run: {run_id}", f"Base: {base}",
                                         f"Branch: {branch}"])
            verdict = self.check_issue(n, claimed=True) if ok else ("block", "claim write failed")
        except Exception as e:  # noqa: BLE001 - timeouts etc.
            verdict = ("block", f"claim error ({e.__class__.__name__})")
        if verdict and verdict[0] in ("changed", "cancelled"):
            log(f"claim of #{n} released: {verdict[1]}")
            return self.settle(n, rec, "released" if verdict[0] == "changed" else "cancelled", None, 0)
        if verdict:
            log(f"claim of #{n} not confirmed: {verdict[1]}; restoring and aborting")
            return self.abort_claim(n, rec)
        log(f"claimed #{n} run {run_id} base {base[:12]}")
        wt = c["worktree_root"] / f"issue-{n}"
        try:
            err = self.ensure_worktree(wt, branch, base)
            block = None if err else self.prelaunch_block(n)
        except Exception as e:  # noqa: BLE001 - post-claim, pre-launch failures hand the issue back
            err, block = f"unexpected {e.__class__.__name__}", None
        if err:
            log(f"worktree refused: {err}")
            return self.abort_claim(n, rec)
        if block:
            log(f"not launching #{n}: {block[1]}")
            status = {"cancelled": "cancelled", "changed": "released"}.get(block[0], "stopped")
            return self.settle(n, rec, status, None, 0)
        return self.launch(n, rec, wt)

    def abort_claim(self, n, rec):
        rec["status"] = "refused"
        self.restore_ready(n, rec)
        self.write_task(n, rec)
        return 1

    def fresh_config_block(self, n):
        """Local checks using the config as it is on disk now. Returns (kind, msg) or None."""
        try:
            fresh = load_config(self.c["config_path"])
        except ConfigError:
            return "block", "config unreadable"
        if not fresh["enabled"]:
            return "block", "enabled is false in the config on disk"
        if fresh["tasks"].get(n) != self.c["tasks"].get(n):
            return "block", "approval changed or removed in the config on disk"
        until = fresh["active_until_dt"]
        self.c["active_until_dt"] = until
        if until is None or until <= self.now():
            return "block", "active window ended"
        if (self.state / "DISABLED").exists():
            return "block", "DISABLED file present"
        if self.cancel_requested(n):
            return "cancelled", "local cancel marker present"
        return None

    def prelaunch_block(self, n):
        """Final guard: network lookup first, then local state re-read after it."""
        r = self.check_issue(n, claimed=True)
        if r:
            return r
        return self.fresh_config_block(n)

    def reconcile(self):
        d = self.state / "tasks"
        if not d.exists():
            return
        for p in d.glob("*.json"):
            rec = self.read_task(p.stem)
            if rec and rec.get("status") == "running" and not pid_alive(rec.get("pid")):
                rec["status"] = "failed"
                self.write_task(p.stem, rec)
                log(f"task #{p.stem} was running but its process is gone; marked failed")

    def worktrees_of(self, checkout):
        rc, out, _ = git(["worktree", "list", "--porcelain"], cwd=checkout)
        if rc != 0:
            return set()
        return {os.path.realpath(l[len("worktree "):]) for l in out.splitlines() if l.startswith("worktree ")}

    def ensure_worktree(self, wt, branch, base):
        checkout = self.c["repo_checkout"]
        if wt.exists():
            if os.path.realpath(wt) not in self.worktrees_of(checkout):
                return "existing path is not a worktree of repo_checkout"
            rc, out, _ = git(["status", "--porcelain"], cwd=wt)
            rc2, cur, _ = git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=wt)
            if rc != 0 or rc2 != 0 or cur != branch:
                return "existing worktree is not on the expected branch"
            if out:
                return "existing worktree is not clean"
            return self.pin_head(wt, base)
        wt.parent.mkdir(parents=True, exist_ok=True)
        rc, _, _ = git(["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=checkout)
        if rc == 0:
            if git(["merge-base", "--is-ancestor", branch, base], cwd=checkout)[0] != 0:
                return f"branch {branch} has commits beyond origin/main; left untouched"
            if git(["worktree", "add", str(wt), branch], cwd=checkout)[0] != 0:
                return "git worktree add failed"
            return self.pin_head(wt, base)
        rc, _, _ = git(["worktree", "add", "-b", branch, str(wt), base], cwd=checkout)
        return self.pin_head(wt, base) if rc == 0 else "git worktree add failed"

    def pin_head(self, wt, base):
        """HEAD must equal the fetched origin/main; fast-forward only if it has no local commits."""
        rc, head, _ = git(["rev-parse", "HEAD"], cwd=wt)
        if rc != 0:
            return "cannot read worktree HEAD"
        if head == base:
            return None
        if git(["merge-base", "--is-ancestor", head, base], cwd=wt)[0] != 0:
            return "worktree has local commits beyond origin/main; left untouched"
        if git(["merge", "--ff-only", base], cwd=wt)[0] != 0:
            return "could not fast-forward the worktree"
        rc, head, _ = git(["rev-parse", "HEAD"], cwd=wt)
        return None if head == base else "worktree HEAD does not match origin/main"

    def build_prompt(self, n, branch, base):
        text = PROMPT_PATH.read_text()
        for k, v in (("{issue}", str(int(n))), ("{repo}", self.c["repo"]), ("{branch}", branch),
                     ("{base}", base)):
            text = text.replace(k, v)
        return text.replace("{scope}", self.c["tasks"][n]["scope"])  # trusted local config, last

    def local_checks(self, n):
        """Cheap, network-free checks run by the supervision loop every tick."""
        c = self.c
        try:
            fresh = load_config(c["config_path"])
        except ConfigError:
            return "stopped"
        if not fresh["enabled"] or fresh["tasks"].get(n) != c["tasks"].get(n):
            return "stopped"  # disabled, or the approved scope/body hash is no longer the one we run under
        c["active_until_dt"] = fresh["active_until_dt"]  # the window on disk is authoritative
        if self.expired():  # a missing, null or invalid active_until counts as expired
            return "expired"
        if (self.state / "DISABLED").exists():
            return "stopped"
        if self.cancel_requested(n):
            return "cancelled"
        return None

    def stop_reason(self, n, started_mono):
        """GitHub lookup only (runs in the watchdog thread): cancel label or lost claim."""
        c = self.c
        left = c["max_runtime_s"] - (time.monotonic() - started_mono)
        if left <= 0:
            return "timeout"
        try:
            labels = self.issue_labels(n, limit=left)
        except Expired:
            return "expired"
        if labels is not None and (c["cancel_label"] in labels or c["claimed_label"] not in labels):
            return "cancelled"
        return None

    def kill_group(self, proc):
        """Terminate the worker's whole process group (also after a normal exit), SIGKILL after grace.

        macOS reports EPERM instead of ESRCH for a group that only holds zombies; treat it as gone.
        """
        pgid = proc.pid
        gone = (ProcessLookupError, PermissionError)
        try:
            os.killpg(pgid, signal.SIGTERM)
        except gone:
            proc.poll()
            return
        deadline = time.monotonic() + self.c["kill_grace_s"]
        while time.monotonic() < deadline:
            proc.poll()  # reap the leader so an empty group can disappear
            try:
                os.killpg(pgid, 0)
            except gone:
                return
            time.sleep(0.05)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except gone:
            pass
        proc.wait()

    def open_log(self, n, attempt):
        logdir = self.state / "logs"
        logdir.mkdir(parents=True, exist_ok=True)
        os.chmod(logdir, 0o700)
        path = logdir / f"issue-{n}-{self.now().strftime('%Y%m%dT%H%M%S%f')}-a{attempt}.log"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        return path, os.fdopen(fd, "wb")

    def launch(self, n, rec, wt):
        c = self.c
        box = {"proc": None, "stop": False}  # "stop" is a plain flag: the handler takes no locks and never raises
        old = {}
        proc = pump = keep_awake = lf = None
        reason = None
        header = b""
        logfile = None
        wd_thread = None
        exit_time = None  # monotonic time of the first poll that saw the worker gone (0.2 s resolution)
        t0 = time.monotonic()
        try:
            if threading.current_thread() is threading.main_thread():
                def on_signal(signum, frame):
                    if box["stop"]:  # a repeated signal returns at once (no lock, so no re-entrant deadlock)
                        return
                    box["stop"] = True
                    p = box["proc"]
                    if p is not None:  # stop the worker right away; supervision notices the flag
                        try:
                            os.killpg(p.pid, signal.SIGTERM)
                        except OSError:
                            pass
                        t = threading.Timer(c["kill_grace_s"], lambda: _killpg_quiet(p.pid))
                        t.daemon = True
                        t.start()
                        box["timer"] = t
                for sig in (signal.SIGTERM, signal.SIGINT):
                    old[sig] = signal.signal(sig, on_signal)
            try:
                logfile, lf = self.open_log(n, rec["attempts"])
                prompt = self.build_prompt(n, rec["branch"], rec["base"])
                cmd = c["claude_cmd"] + [prompt, "--model", c["model"], "--permission-mode",
                                         c["permission_mode"], "--output-format", "text"]
                secrets = secret_values()
                header = (f"dispatcher: cwd {wt}\ndispatcher: worker "
                          f"{os.path.basename(c['claude_cmd'][0])} model={c['model']} "
                          f"permission_mode={c['permission_mode']}\n").encode()
                lf.write(header)
                lf.flush()
                t0 = time.monotonic()
                proc = subprocess.Popen(cmd, cwd=wt, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, env=worker_env(),
                                        start_new_session=True)
            except Exception as e:  # noqa: BLE001
                log(f"could not start claude: {e.__class__.__name__}")
                reason = "start_failed"
            box["proc"] = proc
            if box["stop"]:
                reason = "signal"
            if proc is not None and reason is None:
                try:
                    pump = threading.Thread(target=pump_redacted, args=(proc.stdout, lf, secrets),
                                            daemon=True)
                    pump.start()

                    rec.update(pid=proc.pid, log=str(logfile))
                    self.write_task(n, rec)
                    if c["caffeinate"] and sys.platform == "darwin" and shutil.which("caffeinate"):
                        keep_awake = subprocess.Popen(["caffeinate", "-i", "-w", str(proc.pid)],
                                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                      stderr=subprocess.DEVNULL)
                    # The loop never blocks on the network: GitHub lookups run in one background thread
                    # (at most one in flight) that posts to `results`. The loop itself polls the worker
                    # every TICK seconds and enforces the runtime cap and the window deadline.
                    results = queue.Queue()
                    in_flight = False
                    last_check = time.monotonic()

                    def watchdog_check():
                        try:
                            results.put(("ok", self.stop_reason(n, t0)))
                        except BaseException as e:  # noqa: BLE001 - reported to the loop
                            results.put(("err", e))
                    while True:
                        if box["stop"]:
                            log("dispatcher received a stop signal; stopping worker")
                            reason = "signal"
                            break
                        polled = proc.poll()
                        now = time.monotonic()  # sampled after the poll: it is the observed exit time
                        if box["stop"]:  # also when the poll just reaped a worker our handler killed
                            log("dispatcher received a stop signal; stopping worker")
                            reason = "signal"
                            break
                        if polled is not None:
                            exit_time = now
                            break
                        if now - t0 >= c["max_runtime_s"]:
                            log(f"stopping #{n}: runtime cap")
                            reason = "timeout"
                            break
                        local = self.local_checks(n)  # every tick, independent of any GitHub lookup
                        if local:
                            log(f"stopping #{n}: {local}")
                            reason = local
                            break
                        try:
                            kind, val = results.get_nowait()
                            in_flight = False
                        except queue.Empty:
                            kind = val = None
                        if kind == "err":
                            if proc.poll() is not None:  # worker already gone: its exit decides
                                exit_time = time.monotonic()
                                log(f"watchdog error ({val.__class__.__name__}) after worker exit; ignored")
                                break
                            log(f"watchdog error ({val.__class__.__name__}); stopping worker")
                            reason = "error"
                            break
                        if kind == "ok" and val and val not in ("timeout", "expired"):
                            log(f"stopping #{n}: {val}")  # deadlines are enforced by this loop itself
                            reason = val
                            break
                        if not in_flight and now - last_check >= c["poll_s"]:
                            last_check = now
                            in_flight = True
                            wd_thread = threading.Thread(target=watchdog_check, daemon=True)
                            wd_thread.start()
                        time.sleep(TICK)
                except Exception as e:  # noqa: BLE001 - never leave the worker unsupervised
                    log(f"supervision error ({e.__class__.__name__}); stopping worker")
                    reason = "error"
        finally:
            try:
                if proc is not None:
                    self.kill_group(proc)  # always, so orphaned grandchildren cannot outlive the lock
                if keep_awake:
                    keep_awake.terminate()
                kill_gh_procs(wd_thread)  # nothing of ours outlives the dispatcher; the watchdog can start no more
                if wd_thread is not None:
                    wd_thread.join(timeout=1)
                    if not wd_thread.is_alive():
                        with _GH_LOCK:
                            _GH_DENY.discard(wd_thread.ident)  # idents are reused by later threads
                if pump:
                    pump.join(timeout=5)
                if lf:
                    try:
                        lf.close()
                    except OSError as e:  # a log close failure must not skip settlement
                        log(f"log close failed ({e.__class__.__name__})")
            except Exception as e:  # noqa: BLE001 - cleanup errors never skip settlement or handler restore
                log(f"cleanup error ({e.__class__.__name__}); settling anyway")
                if proc is not None:
                    _killpg_quiet(proc.pid)
            finally:
                if box.get("timer"):
                    box["timer"].cancel()
        # The lock-free stop handler stays installed through classification and settlement, so a signal here is
        # recorded (box["stop"]) instead of terminating the dispatcher with the issue still claimed.
        try:
            return self._classify_and_settle(n, rec, c, box, proc, reason, exit_time, t0, logfile, header)
        finally:
            for sig, h in old.items():
                signal.signal(sig, h)

    def _classify_and_settle(self, n, rec, c, box, proc, reason, exit_time, t0, logfile, header):
        if proc is None:
            rec["status"] = "stopped" if reason == "signal" else "refused"
            self.restore_ready(n, rec)
            self.write_task(n, rec)
            return 1
        if box["stop"]:
            reason = "signal"  # a stop request before settlement always wins
        code = proc.returncode
        end = exit_time if exit_time is not None else time.monotonic()
        duration = int(end - t0)
        if reason is None and exit_time is not None and exit_time - t0 > c["max_runtime_s"]:
            reason = "timeout"  # first observed exit came after the cap
        quota = False
        if reason is None and code != 0:
            try:
                with open(logfile, "rb") as f:
                    f.seek(len(header))
                    data = f.read()[-QUOTA_TAIL_BYTES:]
                quota = bool(QUOTA_RE.search(data.decode(errors="replace")))
            except OSError:
                pass
        if box["stop"]:  # a stop signal that arrived during classification still wins
            reason, quota = "signal", False
        if quota:
            status = "quota_backoff"
        elif reason == "cancelled":
            status = "cancelled"
        elif reason in ("stopped", "expired", "signal"):
            status = "stopped"
        elif reason in ("timeout", "error"):
            status = "failed"
        else:
            status = "done" if code == 0 else "failed"
        return self.settle(n, rec, status, reason, code, duration)

    def settle(self, n, rec, status, reason, code, duration=0):
        c = self.c
        restore = status in ("quota_backoff", "stopped")
        if status == "quota_backoff":
            self.set_backoff(c["quota_backoff_s"])
        rec["status"] = status
        shown = "failed (runtime cap)" if reason == "timeout" else status
        ok = True
        try:  # queue labels first: a failed comment must never leave the claim in place
            if restore:
                ok = self.restore_ready(n, rec) and ok
            elif status in ("cancelled", "released"):
                ok = self.edit_labels(n, remove=c["claimed_label"], bounded=False) and ok
        except Exception as e:  # noqa: BLE001
            log(f"warning: label update for #{n} failed ({e.__class__.__name__})")
            ok = False
        try:
            ok = self.comment(n, [f"Status: {shown}", AGENT_LINE, f"Run: {rec['run_id']}",
                                  f"Exit code: {code}", f"Branch: {rec['branch']}",
                                  f"Duration: {duration}s"], bounded=False) and ok
        except Exception as e:  # noqa: BLE001
            log(f"warning: result comment for #{n} failed ({e.__class__.__name__})")
            ok = False
        if not ok:
            log(f"warning: could not fully update GitHub for #{n}")
        self.write_task(n, rec)
        log(f"#{n} finished: {status} exit {code} after {duration}s; log {rec.get('log')}")
        return 0 if status in ("done", "quota_backoff", "cancelled", "stopped", "released") else 1


def cmd_status(cfg):
    st = cfg["state_dir"]
    print(f"repo: {cfg['repo']}  enabled: {cfg['enabled']}  active_until: {cfg.get('active_until')}")
    print(f"approved tasks: {sorted(cfg['tasks'])}  allowlist: {cfg['issue_allowlist']}")
    print(f"DISABLED file: {(st / 'DISABLED').exists()}")
    d = Dispatcher(cfg)
    bo = d.backoff_until()
    print(f"backoff_until: {iso(bo) if bo else 'none'}")
    print(f"lock: {'held' if d.lock_held_elsewhere() else 'free'}")
    tdir = st / "tasks"
    for p in sorted(tdir.glob("*.json"), key=lambda q: int(q.stem)) if tdir.exists() else []:
        r = d.read_task(p.stem) or {}
        print(f"#{p.stem}: {r.get('status')} attempts={r.get('attempts')} branch={r.get('branch')} "
              f"log={r.get('log')}")
    return 0


def cmd_approve(cfg, n, scope_file, gh=default_gh):
    scope = Path(scope_file).expanduser().read_text().strip()
    if not scope or len(scope) > MAX_SCOPE_CHARS:
        print(f"scope file must be non-empty and at most {MAX_SCOPE_CHARS} characters", file=sys.stderr)
        return 2
    rc, out = gh(["issue", "view", n, "--repo", f"github.com/{cfg['repo']}", "--json", "body"])
    if rc != 0:
        print("could not read the issue body via gh", file=sys.stderr)
        return 1
    h = body_hash(json.loads(out).get("body"))
    path = cfg["config_path"]
    raw = json.loads(path.read_text())
    raw.setdefault("tasks", {})[str(n)] = {"scope": scope, "issue_body_sha256": h}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, indent=2))
    os.replace(tmp, path)
    print(f"approved #{n}: body sha256 {h}; scope text recorded in {path}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run-once", "status", "cancel", "reset", "approve"):
        p = sub.add_parser(name)
        p.add_argument("--config", default=DEFAULT_CONFIG)
        if name == "run-once":
            p.add_argument("--dry-run", action="store_true")
        if name in ("cancel", "reset", "approve"):
            p.add_argument("issue", type=int)
        if name == "approve":
            p.add_argument("--scope-file", required=True)
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
    except ConfigError as e:
        print(f"dispatch: config refused: {e}", file=sys.stderr)
        return 2
    if a.cmd == "status":
        return cmd_status(cfg)
    if a.cmd == "approve":
        return cmd_approve(cfg, a.issue, a.scope_file)
    if a.cmd == "reset":
        (cfg["state_dir"] / "tasks" / f"{a.issue}.json").unlink(missing_ok=True)
        (cfg["state_dir"] / "cancel" / str(a.issue)).unlink(missing_ok=True)
        print(f"local task state and cancel marker for #{a.issue} cleared")
        return 0
    if a.cmd == "cancel":
        d = cfg["state_dir"] / "cancel"
        d.mkdir(parents=True, exist_ok=True)
        (d / str(a.issue)).write_text(iso(utcnow()))
        print(f"cancel requested for #{a.issue}; the watchdog stops it within one poll interval")
        return 0
    return Dispatcher(cfg).run_once(dry_run=a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
