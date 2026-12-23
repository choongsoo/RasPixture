"""GitHub update checker and atomic tarball updater with rollback safety."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from . import __version__

logger = logging.getLogger("raspixture.updater")

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_GITHUB_REPO = "choongsoo/RasPixture"
USER_AGENT = f"RasPixture/{__version__} (+https://github.com/choongsoo/RasPixture)"

# Code paths managed by the updater (data/, .venv/, and .git/ are NEVER touched)
MANAGED_FILES = ("main.py", "requirements.txt", "README.md", "CHANGELOG.md", "LICENSE", ".gitignore")
MANAGED_DIRS = ("raspixture", "static", "deploy", "tests")
PRESERVED_RELATIVE_PATHS = {
    "deploy/launch_kiosk.sh",
}


def normalize_github_repo(raw: str | None) -> str:
    """Normalize 'owner/repo', HTTPS URL, or SSH URL into 'owner/repo'."""
    s = (raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"^https?://(www\.)?github\.com/", "", s, flags=re.I)
    s = re.sub(r"^git@github\.com:", "", s, flags=re.I)
    s = s.rstrip("/")
    if s.endswith(".git"):
        s = s[:-4]
    parts = [p for p in s.split("/") if p]
    if len(parts) < 2:
        return ""
    owner, repo = parts[0], parts[1]
    if not re.match(r"^[A-Za-z0-9_.-]+$", owner) or not re.match(r"^[A-Za-z0-9_.-]+$", repo):
        return ""
    return f"{owner}/{repo}"


def parse_semver(tag: str | None) -> tuple[int, ...] | None:
    """Parse a tag like 'v1.2.3' or '1.2.3' into a numeric tuple for comparison."""
    s = (tag or "").strip()
    if s.lower().startswith("v"):
        s = s[1:]
    m = re.match(r"^(\d+(?:\.\d+)*)", s)
    if not m:
        return None
    return tuple(int(x) for x in m.group(1).split("."))


def is_newer_version(remote_tag: str, local_tag: str) -> bool:
    """Return True if remote_tag represents a newer version than local_tag."""
    r = (remote_tag or "").strip()
    l = (local_tag or "").strip()
    if not r:
        return False
    if r == l:
        return False
    rv = parse_semver(r)
    lv = parse_semver(l)
    if rv is not None and lv is not None:
        max_len = max(len(rv), len(lv))
        rv_pad = rv + (0,) * (max_len - len(rv))
        lv_pad = lv + (0,) * (max_len - len(lv))
        return rv_pad > lv_pad
    return r != l


def detect_git_remote_repo(base_dir: Path) -> str:
    """Attempt to extract 'owner/repo' from local git origin remote."""
    if not (base_dir / ".git").exists():
        return ""
    if shutil.which("git"):
        try:
            out = subprocess.check_output(
                ["git", "-C", str(base_dir), "remote", "get-url", "origin"],
                text=True,
                timeout=3,
                stderr=subprocess.DEVNULL,
            ).strip()
            repo = normalize_github_repo(out)
            if repo:
                return repo
        except Exception:
            pass
    git_cfg = base_dir / ".git" / "config"
    if git_cfg.is_file():
        try:
            text = git_cfg.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"url\s*=\s*(.+github\.com[:/][^\s]+)", text)
            if m:
                return normalize_github_repo(m.group(1).strip())
        except OSError:
            pass
    return ""


def parse_changelog_markdown(text: str, max_entries: int = 12) -> list[dict[str, Any]]:
    """Parse structured '## vX.Y.Z — YYYY-MM-DD' sections and bullet points from CHANGELOG.md."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        heading_match = re.match(r"^##\s+(.+)$", line)
        if heading_match:
            if current is not None:
                entries.append(current)
                if len(entries) >= max_entries:
                    current = None
                    break
            heading = heading_match.group(1).strip()
            parts = re.split(r"\s+[—–-]\s+", heading, maxsplit=1)
            ver = parts[0].strip()
            dt = parts[1].strip() if len(parts) > 1 else ""
            current = {
                "version": ver,
                "date": dt,
                "title": heading,
                "items": [],
            }
            continue
        if current is not None and re.match(r"^[-*]\s+", line):
            item_text = re.sub(r"^[-*]\s+", "", line).strip()
            if item_text:
                current["items"].append(item_text)
    if current is not None and len(entries) < max_entries:
        entries.append(current)
    return entries


def _read_package_version(root_dir: Path) -> str:
    """Read __version__ from <root_dir>/raspixture/__init__.py on disk."""
    init_file = root_dir / "raspixture" / "__init__.py"
    if not init_file.is_file():
        return ""
    try:
        text = init_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
    return m.group(1).strip() if m else ""


def _git_output(base_dir: Path, args: list[str]) -> str:
    if not (base_dir / ".git").exists() or not shutil.which("git"):
        return ""
    try:
        return subprocess.check_output(
            ["git", "-C", str(base_dir), *args],
            text=True,
            timeout=3,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return ""


def _safe_extract_tarball(tar_path: Path, dest_dir: Path) -> Path:
    """Safely extract a GitHub tarball while rejecting path traversal or escaping symlinks."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(tar_path, "r:gz") as tf:
        members = tf.getmembers()
        if not members:
            raise RuntimeError("Downloaded archive is empty.")
        for member in members:
            member_path = (dest_dir / member.name).resolve()
            if not str(member_path).startswith(str(dest_resolved) + os.sep) and member_path != dest_resolved:
                raise RuntimeError(f"Unsafe path in update archive: {member.name}")
            if member.issym() or member.islnk():
                link_target = (member_path.parent / member.linkname).resolve()
                if not str(link_target).startswith(str(dest_resolved) + os.sep) and link_target != dest_resolved:
                    raise RuntimeError(f"Unsafe symlink in update archive: {member.name}")
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest_dir, filter="data")
        else:
            tf.extractall(dest_dir)

    subdirs = [p for p in dest_dir.iterdir() if p.is_dir()]
    if len(subdirs) == 1:
        return subdirs[0]
    return dest_dir


def trigger_service_restart() -> tuple[bool, str]:
    """Restart raspixture.service cleanly on Linux/Raspberry Pi."""
    if platform.system() != "Linux":
        return (
            False,
            "Update installed. Restart RasPixture manually to load the new version (automatic service restart is used on Raspberry Pi / systemd).",
        )

    candidates: list[list[str]] = []
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        if shutil.which("systemctl"):
            candidates.append(["systemctl", "restart", "raspixture.service"])
    else:
        if shutil.which("sudo") and shutil.which("systemctl"):
            candidates.append(["sudo", "-n", "systemctl", "restart", "raspixture.service"])
        if shutil.which("systemctl"):
            candidates.append(["systemctl", "restart", "raspixture.service"])

    for cmd in candidates:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
            if res.returncode == 0:
                return (True, "Restarting RasPixture service...")
        except Exception:
            pass

    if os.environ.get("INVOCATION_ID"):
        # Running under systemd (Restart=always): clean exit triggers automatic restart
        return (True, "Exiting cleanly so systemd restarts RasPixture...")

    return (
        False,
        "Update installed, but automatic systemd restart is not configured. Restart raspixture.service to apply.",
    )


class UpdateManager:
    """Checks a public GitHub repository for updates and installs them safely."""

    def __init__(
        self,
        base_dir: Path,
        data_dir: Path,
        session: requests.Session | None = None,
        timeout: int = 20,
    ) -> None:
        self.base_dir = base_dir
        self.data_dir = data_dir
        self.version_file = data_dir / "version.json"
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", USER_AGENT)
        self.session.headers.setdefault("Accept", "application/vnd.github+json")
        self.timeout = timeout
        self._cached_git_meta: dict[str, str] | None = None
        self._cached_local_version: dict[str, Any] | None = None
        self._cached_version_mtime: float | None = None
        self._cached_changelog: list[dict[str, Any]] | None = None
        self._cached_changelog_mtime: float | None = None

        self.state: dict[str, Any] = {
            "status": "idle",  # idle | checking | downloading | installing | restarting | updated | error
            "message": "",
            "last_checked_at": None,
            "last_error": None,
            "repo": "",
            "channel": "branch",
            "branch": "main",
            "update_available": False,
            "latest": None,
            "latest_changes": None,
            "pending_changes": [],
            "changelog": [],
            "commits_behind": 0,
            "restart_required": False,
        }

    def _get_git_meta(self, refresh: bool = False) -> dict[str, str]:
        if self._cached_git_meta is None or refresh:
            self._cached_git_meta = {
                "sha": _git_output(self.base_dir, ["rev-parse", "HEAD"]),
                "tag": _git_output(self.base_dir, ["describe", "--tags", "--exact-match"]),
                "branch": _git_output(self.base_dir, ["rev-parse", "--abbrev-ref", "HEAD"]),
                "date": _git_output(self.base_dir, ["log", "-1", "--format=%cI"]),
                "repo": detect_git_remote_repo(self.base_dir),
            }
        return self._cached_git_meta

    def invalidate_local_cache(self) -> None:
        self._cached_git_meta = None
        self._cached_local_version = None
        self._cached_version_mtime = None
        self._cached_changelog = None
        self._cached_changelog_mtime = None

    def get_local_changelog(self, refresh: bool = False) -> list[dict[str, Any]]:
        """Read and cache parsed entries from local CHANGELOG.md."""
        cl_path = self.base_dir / "CHANGELOG.md"
        cl_mtime: float | None = None
        if cl_path.is_file():
            try:
                cl_mtime = cl_path.stat().st_mtime
            except OSError:
                cl_mtime = None
        if (
            not refresh
            and self._cached_changelog is not None
            and cl_mtime == self._cached_changelog_mtime
        ):
            return list(self._cached_changelog)
        entries: list[dict[str, Any]] = []
        if cl_mtime is not None:
            try:
                entries = parse_changelog_markdown(cl_path.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                entries = []
        self._cached_changelog = entries
        self._cached_changelog_mtime = cl_mtime
        return list(entries)

    def _fetch_remote_changes_since(
        self,
        repo: str,
        ref: str,
        since_version: str = "",
    ) -> list[dict[str, Any]]:
        """Fetch remote CHANGELOG.md at ref and return entries newer than since_version."""
        if not repo or not ref:
            return []
        try:
            resp = self.session.get(
                f"{GITHUB_API_BASE}/repos/{repo}/contents/CHANGELOG.md?ref={ref}",
                headers={"Accept": "application/vnd.github.raw"},
                timeout=min(10, self.timeout),
            )
            if resp.status_code == 200 and resp.text:
                entries = parse_changelog_markdown(resp.text, max_entries=12)
                if not entries:
                    return []
                if since_version:
                    newer = [
                        e for e in entries
                        if e.get("version") and is_newer_version(str(e["version"]), since_version)
                    ]
                    if newer:
                        return newer
                return [entries[0]]
        except Exception:
            pass
        return []

    def effective_repo(self, updater_cfg: dict[str, Any]) -> str:
        configured = normalize_github_repo(updater_cfg.get("repo"))
        if configured:
            return configured
        detected = self._get_git_meta()["repo"]
        return detected or DEFAULT_GITHUB_REPO

    def get_local_version(self, refresh: bool = False) -> dict[str, Any]:
        ver_mtime: float | None = None
        if self.version_file.is_file():
            try:
                ver_mtime = self.version_file.stat().st_mtime
            except OSError:
                ver_mtime = None

        if (
            not refresh
            and self._cached_local_version is not None
            and ver_mtime == self._cached_version_mtime
        ):
            return dict(self._cached_local_version)

        stored: dict[str, Any] = {}
        if ver_mtime is not None:
            try:
                raw = json.loads(self.version_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    stored = raw
            except (OSError, json.JSONDecodeError):
                pass

        git_meta = self._get_git_meta(refresh=refresh)
        git_sha = git_meta["sha"]
        git_tag = git_meta["tag"]
        git_branch = git_meta["branch"]
        git_date = git_meta["date"]

        # Prefer version.json for commit/tag metadata, but read the actual installed package version
        # from disk so branch updates never get stuck showing the previous process's __version__.
        commit = str(stored.get("commit") or git_sha or "")
        tag = str(stored.get("tag") or git_tag or "")
        disk_version = _read_package_version(self.base_dir)
        version = str(tag or disk_version or __version__ or stored.get("version") or "")
        installed_at = stored.get("installed_at") or git_date or None
        source = "updater" if stored.get("commit") or stored.get("tag") else ("git" if git_sha else "package")

        info = {
            "version": version,
            "previous_version": str(stored.get("previous_version") or ""),
            "tag": tag,
            "commit": commit,
            "commit_short": commit[:7] if commit else "",
            "branch": str(stored.get("branch") or git_branch or ""),
            "installed_at": installed_at,
            "source": source,
            "detected_repo": git_meta["repo"],
        }
        self._cached_local_version = info
        self._cached_version_mtime = ver_mtime
        return dict(info)

    def status_payload(self, updater_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        local = self.get_local_version()
        repo = self.state.get("repo") or (self.effective_repo(updater_cfg) if updater_cfg else (local["detected_repo"] or DEFAULT_GITHUB_REPO))
        branch = str(self.state.get("branch") or (updater_cfg or {}).get("branch") or local.get("branch") or "main")
        all_notes = self.get_local_changelog()
        prev_ver = str(local.get("previous_version") or "").strip()
        recent_notes: list[dict[str, Any]] = []
        if all_notes:
            if prev_ver:
                recent_notes = [
                    e for e in all_notes
                    if e.get("version") and is_newer_version(str(e["version"]), prev_ver)
                ]
            if not recent_notes:
                recent_notes = [all_notes[0]]
        return {
            **self.state,
            "repo": repo,
            "local": local,
            "release_notes": all_notes,
            "recent_release_notes": recent_notes,
            "changelog_url": f"https://github.com/{repo}/blob/{branch}/CHANGELOG.md" if repo else "",
        }

    def _raise_github_error(self, resp: requests.Response, repo: str) -> None:
        if resp.status_code == 404:
            raise RuntimeError(
                f"GitHub repository '{repo}' (or branch/release) was not found (HTTP 404). Make sure it is a public repo and the name/branch is spelled correctly."
            )
        if resp.status_code in (403, 429):
            reset_ts = resp.headers.get("X-RateLimit-Reset")
            hint = ""
            if reset_ts and reset_ts.isdigit():
                dt = datetime.fromtimestamp(int(reset_ts), tz=timezone.utc).strftime("%H:%M UTC")
                hint = f" (resets around {dt})"
            raise RuntimeError(f"GitHub API rate limit exceeded (HTTP {resp.status_code}){hint}. Try again later.")
        resp.raise_for_status()

    def check(self, updater_cfg: dict[str, Any]) -> dict[str, Any]:
        """Query GitHub for the latest commit or release and compare against the local installation."""
        repo = self.effective_repo(updater_cfg)
        channel = str(updater_cfg.get("channel") or "branch")
        branch = str(updater_cfg.get("branch") or "main").strip() or "main"

        if not repo:
            self.state.update(
                {
                    "status": "idle",
                    "repo": "",
                    "channel": channel,
                    "branch": branch,
                    "update_available": False,
                    "latest": None,
                    "changelog": [],
                    "commits_behind": 0,
                    "last_error": "No GitHub repository configured. Enter 'owner/repo' in Software Updates settings.",
                    "message": "No GitHub repository configured",
                    "last_checked_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            return self.status_payload(updater_cfg)

        self.state.update(
            {
                "status": "checking",
                "repo": repo,
                "channel": channel,
                "branch": branch,
                "last_error": None,
                "message": f"Checking github.com/{repo}...",
            }
        )

        local = self.get_local_version()
        now_iso = datetime.now(timezone.utc).isoformat()

        try:
            if channel == "releases":
                result = self._check_release(repo, local)
            else:
                result = self._check_branch(repo, branch, local)

            self.state.update(
                {
                    "status": "idle",
                    "repo": repo,
                    "channel": channel,
                    "branch": branch,
                    "last_checked_at": now_iso,
                    "last_error": None,
                    "update_available": result["update_available"],
                    "latest": result["latest"],
                    "latest_changes": result.get("latest_changes"),
                    "pending_changes": result.get("pending_changes") or [],
                    "changelog": result["changelog"],
                    "commits_behind": result["commits_behind"],
                    "message": (
                        f"Update available: {result['latest']['display']}"
                        if result["update_available"]
                        else "RasPixture is up to date"
                    ),
                }
            )
        except Exception as exc:
            logger.warning("GitHub update check failed (%s): %s", repo, exc)
            self.state.update(
                {
                    "status": "error",
                    "repo": repo,
                    "channel": channel,
                    "branch": branch,
                    "last_checked_at": now_iso,
                    "last_error": str(exc),
                    "message": str(exc),
                }
            )

        return self.status_payload(updater_cfg)

    def _check_branch(self, repo: str, branch: str, local: dict[str, Any]) -> dict[str, Any]:
        resp = self.session.get(
            f"{GITHUB_API_BASE}/repos/{repo}/commits/{branch}",
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            self._raise_github_error(resp, f"{repo}@{branch}")
        data = resp.json()
        sha = str(data.get("sha") or "")
        if not sha:
            raise RuntimeError("GitHub returned an empty commit SHA.")
        commit_obj = data.get("commit") or {}
        raw_msg = str(commit_obj.get("message") or "").strip()
        summary = raw_msg.splitlines()[0] if raw_msg else ""
        committed_at = (
            (commit_obj.get("committer") or {}).get("date")
            or (commit_obj.get("author") or {}).get("date")
            or ""
        )
        html_url = str(data.get("html_url") or f"https://github.com/{repo}/commit/{sha}")
        tarball_url = f"{GITHUB_API_BASE}/repos/{repo}/tarball/{sha}"

        local_sha = local.get("commit") or ""
        update_available = bool(sha and sha != local_sha)
        changelog: list[dict[str, str]] = []
        commits_behind = 0

        if update_available and local_sha:
            try:
                cmp_resp = self.session.get(
                    f"{GITHUB_API_BASE}/repos/{repo}/compare/{local_sha}...{sha}",
                    timeout=self.timeout,
                )
                if cmp_resp.status_code == 200:
                    cmp_data = cmp_resp.json()
                    status_str = str(cmp_data.get("status") or "")
                    if status_str == "behind":
                        # Local branch is actually ahead of remote (dev machine)
                        update_available = False
                    else:
                        commits_behind = int(cmp_data.get("ahead_by") or 0)
                        for c in (cmp_data.get("commits") or [])[-15:]:
                            c_sha = str(c.get("sha") or "")
                            c_msg = str(((c.get("commit") or {}).get("message") or "")).splitlines()[0]
                            changelog.append({"sha": c_sha[:7], "message": c_msg})
                        changelog.reverse()
            except Exception:
                pass

        if update_available and not changelog and summary:
            changelog.append({"sha": sha[:7], "message": summary})

        local_ver = str(local.get("version") or local.get("tag") or __version__)
        pending_changes = (
            self._fetch_remote_changes_since(repo, sha, since_version=local_ver)
            if update_available
            else []
        )
        latest_changes = pending_changes[0] if pending_changes else None

        return {
            "update_available": update_available,
            "commits_behind": commits_behind,
            "changelog": changelog,
            "latest_changes": latest_changes,
            "pending_changes": pending_changes,
            "latest": {
                "display": f"{branch}@{sha[:7]}",
                "commit": sha,
                "commit_short": sha[:7],
                "tag": "",
                "title": summary,
                "notes": raw_msg,
                "published_at": committed_at,
                "html_url": html_url,
                "tarball_url": tarball_url,
            },
        }

    def _check_release(self, repo: str, local: dict[str, Any]) -> dict[str, Any]:
        resp = self.session.get(
            f"{GITHUB_API_BASE}/repos/{repo}/releases/latest",
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            self._raise_github_error(resp, f"{repo} (latest release)")
        data = resp.json()
        tag = str(data.get("tag_name") or "").strip()
        if not tag:
            raise RuntimeError("GitHub latest release did not contain a tag_name.")
        name = str(data.get("name") or tag).strip()
        body = str(data.get("body") or "").strip()
        published_at = str(data.get("published_at") or "")
        html_url = str(data.get("html_url") or f"https://github.com/{repo}/releases/tag/{tag}")
        tarball_url = str(data.get("tarball_url") or f"{GITHUB_API_BASE}/repos/{repo}/tarball/{tag}")

        local_ver = local.get("tag") or local.get("version") or __version__
        update_available = is_newer_version(tag, local_ver)
        changelog = [{"sha": tag, "message": line.lstrip("-* ").strip()} for line in body.splitlines() if line.strip()][:15]
        pending_changes = (
            self._fetch_remote_changes_since(repo, tag, since_version=str(local_ver))
            if update_available
            else []
        )
        if update_available and not pending_changes and changelog:
            pending_changes = [
                {
                    "version": tag,
                    "date": published_at[:10] if published_at else "",
                    "title": name,
                    "items": [c["message"] for c in changelog],
                }
            ]
        latest_changes = pending_changes[0] if pending_changes else None

        return {
            "update_available": update_available,
            "commits_behind": 1 if update_available else 0,
            "changelog": changelog,
            "latest_changes": latest_changes,
            "pending_changes": pending_changes,
            "latest": {
                "display": tag,
                "commit": "",
                "commit_short": "",
                "tag": tag,
                "title": name,
                "notes": body,
                "published_at": published_at,
                "html_url": html_url,
                "tarball_url": tarball_url,
            },
        }

    def install(
        self,
        updater_cfg: dict[str, Any],
        progress_cb: Any = None,
        run_pip: bool = True,
        run_smoke_check: bool = True,
    ) -> dict[str, Any]:
        """Download, validate, back up, and apply the latest GitHub update with automatic rollback."""

        def _emit(status: str, message: str) -> None:
            self.state["status"] = status
            self.state["message"] = message
            if progress_cb:
                try:
                    progress_cb(self.status_payload(updater_cfg))
                except Exception:
                    pass

        previous_version = str(self.get_local_version().get("version") or __version__)
        check_res = self.check(updater_cfg)
        if check_res.get("last_error"):
            raise RuntimeError(str(check_res["last_error"]))
        latest = check_res.get("latest")
        if not latest or not latest.get("tarball_url"):
            raise RuntimeError("No downloadable GitHub release or commit found.")

        tarball_url = str(latest["tarball_url"])
        staging_dir = self.data_dir / ".update_staging"
        backup_dir = self.data_dir / ".update_backup"

        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)
        tar_path = staging_dir / "update.tar.gz"
        extract_dir = staging_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)

        old_req_text = (
            (self.base_dir / "requirements.txt").read_text(encoding="utf-8", errors="ignore")
            if (self.base_dir / "requirements.txt").is_file()
            else ""
        )

        try:
            _emit("downloading", f"Downloading {latest['display']} from GitHub...")
            resp = self.session.get(tarball_url, stream=True, timeout=max(30, self.timeout))
            if resp.status_code != 200:
                self._raise_github_error(resp, check_res["repo"])
            with tar_path.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        fh.write(chunk)

            _emit("installing", "Verifying archive integrity...")
            src_root = _safe_extract_tarball(tar_path, extract_dir)
            for req_rel in ("main.py", "raspixture/server.py", "static/admin.html", "requirements.txt"):
                if not (src_root / req_rel).is_file():
                    raise RuntimeError(f"Downloaded archive is missing required file '{req_rel}'.")

            # Backup current code (preserving data/, .venv/, .git/)
            _emit("installing", "Backing up current version...")
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
            backup_dir.mkdir(parents=True, exist_ok=True)
            self._copy_managed_tree(self.base_dir, backup_dir)

            try:
                _emit("installing", f"Applying {latest['display']}...")
                self._apply_managed_tree(src_root, self.base_dir)

                new_req_text = (
                    (self.base_dir / "requirements.txt").read_text(encoding="utf-8", errors="ignore")
                    if (self.base_dir / "requirements.txt").is_file()
                    else ""
                )
                deps_updated = False
                if run_pip and new_req_text.strip() != old_req_text.strip():
                    _emit("installing", "Installing updated Python dependencies...")
                    pip_res = subprocess.run(
                        [sys.executable, "-m", "pip", "install", "-r", str(self.base_dir / "requirements.txt")],
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    if pip_res.returncode != 0:
                        raise RuntimeError(f"pip install failed: {(pip_res.stderr or pip_res.stdout).strip()[:300]}")
                    deps_updated = True

                if run_smoke_check:
                    _emit("installing", "Running post-update health check...")
                    smoke = subprocess.run(
                        [sys.executable, "-c", "import raspixture.server"],
                        cwd=str(self.base_dir),
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                    if smoke.returncode != 0:
                        raise RuntimeError(f"Post-update health check failed: {(smoke.stderr or smoke.stdout).strip()[:300]}")
            except Exception:
                logger.exception("Update failed during apply/verify — rolling back from backup")
                self._apply_managed_tree(backup_dir, self.base_dir)
                raise

            installed_version = latest.get("tag") or _read_package_version(self.base_dir) or __version__
            installed_meta = {
                "version": installed_version,
                "previous_version": previous_version,
                "tag": latest.get("tag") or "",
                "commit": latest.get("commit") or "",
                "branch": check_res.get("branch") or "main",
                "channel": check_res.get("channel") or "branch",
                "repo": check_res.get("repo") or "",
                "installed_at": datetime.now(timezone.utc).isoformat(),
            }
            tmp_ver = self.version_file.with_suffix(".tmp")
            tmp_ver.write_text(json.dumps(installed_meta, indent=2), encoding="utf-8")
            tmp_ver.replace(self.version_file)
            self.invalidate_local_cache()

            self.state.update(
                {
                    "status": "updated",
                    "update_available": False,
                    "commits_behind": 0,
                    "latest_changes": None,
                    "pending_changes": [],
                    "changelog": [],
                    "last_error": None,
                    "restart_required": True,
                    "message": f"Installed {latest['display']}",
                }
            )
            return {
                "ok": True,
                "installed": installed_meta,
                "deps_updated": deps_updated,
                "status": self.status_payload(updater_cfg),
            }
        except Exception as exc:
            self.state.update(
                {
                    "status": "error",
                    "last_error": str(exc),
                    "message": f"Update failed: {exc}",
                }
            )
            raise
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

    def _copy_managed_tree(self, src_root: Path, dst_root: Path) -> None:
        for rel_file in MANAGED_FILES:
            s = src_root / rel_file
            if s.is_file():
                shutil.copy2(s, dst_root / rel_file)
        for rel_dir in MANAGED_DIRS:
            s_dir = src_root / rel_dir
            if s_dir.is_dir():
                shutil.copytree(
                    s_dir,
                    dst_root / rel_dir,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
                    dirs_exist_ok=True,
                )

    def _apply_managed_tree(self, src_root: Path, dst_root: Path) -> None:
        # Preserve generated host-specific files (like deploy/launch_kiosk.sh)
        preserved_contents: dict[str, tuple[bytes, int]] = {}
        for rel in PRESERVED_RELATIVE_PATHS:
            p = dst_root / rel
            if p.is_file():
                preserved_contents[rel] = (p.read_bytes(), p.stat().st_mode)

        for rel_file in MANAGED_FILES:
            s = src_root / rel_file
            if s.is_file():
                shutil.copy2(s, dst_root / rel_file)

        for rel_dir in MANAGED_DIRS:
            s_dir = src_root / rel_dir
            d_dir = dst_root / rel_dir
            if not s_dir.is_dir():
                continue
            if d_dir.exists():
                shutil.rmtree(d_dir)
            shutil.copytree(
                s_dir,
                d_dir,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
            )

        for rel, (raw, mode) in preserved_contents.items():
            p = dst_root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            try:
                os.chmod(p, mode)
            except OSError:
                pass
