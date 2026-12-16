"""A project: its main checkout, its `.orchestration/config.json`, and where its run state lives.

The configuration is always read from the main checkout, never from a WP worktree, so a tooling
or policy change applies to every lane at once and no worktree carries a stale copy.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

CONFIG_RELATIVE_PATH = Path(".orchestration") / "config.json"
# Lead-authored task specs inside a worktree; projects gitignore it with `.orchestration/runs/`.
TASKS_RELATIVE_PATH = Path(".orchestration") / "tasks"
TRACKERS = ("wp-files", "github")
DELIVERY_MODES = ("auto", "local-ff", "pr", "pr-draft", "pr-automerge")
MERGE_METHODS = ("squash", "merge", "rebase")
AUTO_MERGE_FALLBACKS = ("wait", "direct-merge")
DEFAULT_DATA_DIR = Path("~/.local/share/wp-orchestration")

GITHUB_DEFAULTS: dict = {
    "repo": None,
    "remote": "origin",
    "project_number": None,
    "project_owner": None,
    "status_field": "Status",
    "status_map": {
        "todo": "Todo",
        "in_progress": "In Progress",
        "review": "In Review",
        "changes_requested": "In Progress",
        "blocked": "Blocked",
        "done": "Done",
    },
    "lane_field": "Lane",
    "lane_label_prefix": "lane:",
    "blocked_label": "blocked",
    "issue_labels": [],
    "cache_ttl_seconds": 60,
    "poll_seconds": 60,
    "merge_method": "squash",
    "delete_branch_on_merge": True,
    "auto_merge_fallback": "wait",
    "privacy_check": True,
    "sync_board_status": True,
    "transcript_retention_days": None,
}

DEFAULTS: dict = {
    # Task tracker: "wp-files" (committed WP-*.md files) or "github" (GitHub Issues + Projects v2 + private local ledger).
    "tracker": "wp-files",
    # How finished tasks land: "auto" ("local-ff" for wp-files, "pr-automerge" for github),
    # "local-ff", "pr", "pr-draft", or "pr-automerge".
    "delivery": "auto",
    # Whether tasks without explicit owns globs fail verification. Null defaults to true for wp-files, false for github.
    "require_owns": None,
    # Default builder/reviewer tiers and lane when a GitHub issue does not name them locally.
    "default_builder": "code",
    "default_reviewer": "code-hard",
    "default_lane": "",
    "github": GITHUB_DEFAULTS,
    "wp_dir": "docs/plan/wp",
    "worktrees_root": None,  # default: ../<main checkout name>-worktrees
    # Run state and private transcripts: null auto-selects "external" for GitHub and ".orchestration/runs" for wp-files;
    # or set an explicit repo-relative path, absolute/`~` path, or "external" (under machine data_dir).
    "runs_dir": None,
    "main_branch": "main",
    "branch_prefix": "wp/",
    # The project's agent instructions, relative to the tree. Claude-CLI sessions get it in their
    # brief (their CLAUDE.md discovery is off); OpenCode reads AGENTS.md itself. Null for none.
    "instructions_file": "AGENTS.md",
    # Documents every builder reads before changing anything (the WP file is always added). The
    # instructions file is already in every session's context; do not list it.
    "builder_reading": [],
    # Documents every reviewer reads besides the WP file and the review brief.
    "reviewer_reading": [],
    # Skills loaded into every session that writes a WP's code (builders, workers, staged
    # executors and assemblers); a WP adds its own with `skills: [...]`. Reviewers load the
    # skills their agent definition declares; other roles load none.
    "builder_skills": [],
    # Skills review sessions load; null takes the ones the user's reviewer agent declares.
    "reviewer_skills": None,
    # Builders fill a WP's '## Try it' section (how the user sees it working in main) before review;
    # the runner checks it is there before verifying. `wpo whats-new` prints it with the evidence
    # files these globs find ("{wp}" is the id, "{wp_lower}" the id in lower case).
    "require_try_it": True,
    "try_it_evidence": [],
    # Mechanical fixes run on a WP's changed, owned files before every verification (autofix.py).
    # Named entries, merged per name: a project overrides one, adds its own, or sets one to null.
    # Default order: format, then lint, then hygiene. Projects can disable individual entries.
    "autofix": {
        "ruff-format": {"globs": ["*.py", "*.pyi"], "command": ["uvx", "ruff", "format", "--force-exclude"]},
        "ruff-check": {"globs": ["*.py", "*.pyi"], "command": ["uvx", "ruff", "check", "--force-exclude", "--fix"]},
        "trailing-whitespace": {"globs": ["*"], "exclude": ["*.md", "*.txt"], "builtin": "trailing-whitespace"},
        "end-of-file": {"globs": ["*"], "builtin": "end-of-file"},
    },
    # A Verify failure whose failing commands all start with one of these is mechanical (lint, format,
    # style): a fresh session on `repair_spec` fixes it from the diagnostics, without exploring, and
    # the builder gets the round only if that does not pass. Test and build failures never qualify.
    "mechanical_checks": ["cargo fmt", "cargo clippy", "rustfmt", "ruff", "black", "isort", "prettier", "eslint", "biome"],
    # Output markers of a compile or type error, which lint commands also report: not mechanical.
    "mechanical_rejects": ["error[E", "error TS"],
    "repair_spec": "code-simple",
    # Each failing command's output in a repair prompt is cut to this many characters (head and tail).
    "repair_output_chars": 16000,
    # The next builder round continues the previous builder session (`--resume`) instead of starting
    # over, when the round failed on verification, review or stopping short, or a re-evaluation
    # decided 'continue'; the tree's HEAD and the builder tier are unchanged; the route is still
    # available; and the session's context is below its harness's handoff point. Otherwise, when the
    # previous session ran on a Claude-CLI harness, it is resumed once to write a handoff, and the
    # next round starts fresh from that handoff. A session that ended more than `cold_after_minutes`
    # ago (past the prompt cache's lifetime) with at least `cold_context_tokens` of context also
    # hands off: continuing it would re-read that whole context uncached.
    "resume": {"harnesses": ["claude", "gpt", "xai", "local"], "cold_after_minutes": 60, "cold_context_tokens": 100000},
    # A builder session on a Claude-CLI harness is asked to write a handoff and end ('RESULT:
    # handoff') when its context reaches `context_tokens` (per harness, "default" for the others;
    # below each harness's compaction point, so the harness never compacts first), or when its
    # route's subscription is about to run out: a window forecast to reach its cap within the
    # routing policy's `burn_forecast.lead_minutes` at the recent burn rate, or at `quota_percent`
    # whatever the rate (so the summary is written while the route still answers). A fresh session
    # continues from the handoff without counting a round.
    "handoff": {"context_tokens": {"default": 180000, "gpt": 140000}, "quota_percent": 97},
    # Claude-CLI sessions compact at this many tokens when their route's window is larger, per
    # harness ("default" for the others). GPT turns are dearer in quota than Claude's cached reads,
    # so GPT sessions compact earlier.
    "autocompact_tokens": {"default": 275000, "gpt": 160000},
    # Changed paths (globs) whose diff the review brief leaves out, listing only their line counts.
    "review_diff_exclude": [],
    # Definition patterns per file extension for the review brief's symbol index, merged over the
    # built-in ones (review_brief.py); each needs a named group 'name'.
    "review_symbol_patterns": {},
    # Untracked files larger than this are listed by size, not shown (generated data, captures).
    "review_untracked_max_bytes": 1000000,
    # A symbol with more textual references than this is listed with counts per file only.
    "review_reference_limit": 40,
    # The review brief goes into the prompt up to this many characters; beyond it the prompt
    # carries the symbol index and the reviewer reads the diff from the brief file.
    "review_inline_chars": 120000,
    # Extra lines for review prompts (project rules a reviewer must enforce).
    "review_rules": [],
    # Extra lines appended to every builder, worker and dispatch prompt (hard project rules).
    "prompt_rules": [],
    # Checks every round runs after the WP's own Verify commands (wpo verify, the runner): cheap,
    # workspace-wide checks such as format and lint. WP files list only their own, scoped checks.
    "verify_round": [],
    # The full checks (the whole test suite) run only when a WP merges into main, on the merge.
    # They must leave every file as it was: a check that writes into the tree fails the merge.
    "verify_workspace": [],
    # Paths no build or test reads (plans, orchestration state). A branch whose verified tree only
    # gained main's changes to these paths is merged without verifying again.
    "verify_neutral_paths": [],
    # Runs workspace-wide checks only for the packages a change reaches (`scope.py`): {"kind":
    # "cargo"} replaces `--workspace` in verify_round and verify_workspace commands with one `-p`
    # per changed package and its dependents. Null checks the whole workspace every time.
    # "mentioned_paths" (globs) are files outside every package that only a package naming them in
    # its sources reads (`include_str!("../docs/x.ron")`): such a file reaches those packages, or none.
    # "changed_only" (regexes): a flagged command matching one selects only the changed packages,
    # not their dependents (slow suites such as install tests; the merge gate runs them all).
    "check_scope": None,
    # Commands started detached in a new worktree so its first build is warm by the time the builder
    # tests (it reads code first). `{packages}` becomes one `-p` per cargo package the WP owns,
    # `{reach}` the same plus every package depending on them (what scoped checks will build); a
    # command whose placeholder selects nothing is skipped. Not a check: failures are ignored.
    "worktree_prewarm": [],
    # Command prefixes a builder (and a delegated worker) may run; reviewers get reviewer_commands.
    "builder_commands": ["git status", "git diff"],
    "reviewer_commands": ["git status", "git diff"],
    # Files any WP may change besides its owns, with the rule a reviewer checks.
    "shared_files": [],
    # Environment for every session, verification and integration of a WP; "{wp}" is the WP id.
    "env": {},
    # Directories removed once a WP merges (per-WP build output); "{wp}" is the WP id.
    "remove_after_merge": [],
    # Free GiB required on a WP checkout's volume before its runner starts; null disables.
    "minimum_build_free_gib": None,
    # Commands run in a new worktree before its first session (generated build inputs).
    "worktree_setup": [],
    # Lock files that conflict on every parallel dependency change, and how to regenerate them.
    "lockfile_reconcilers": [],
    # Commands run in the main checkout after a merge that changed matching paths.
    "post_merge_hooks": [],
    # Per-lane settings: builder_override, families, mode ("staged"), staged {...}, pool (a pool lane,
    # SKILL.md), builds_in_pool (the lane's supervisor never builds: pool lanes build its WPs, and it
    # starts only to review them, so no second session reaches a pool's model).
    "lanes": {},
    "delegate_default": "code-simple",
    # A lead builder on a Claude-CLI hosted route (claude, gpt) may start in-session `worker`
    # subagents on this model and effort for small mechanical tasks; their reading and tool output
    # stay out of the lead's context. Null disables them.
    "session_workers": {"model": "haiku", "effort": "low"},
    # Workers never spend subscription quota.
    "worker_families": ["free", "agy", "xai", "local"],
    # Directories agy sessions may read besides the tree and the skill directories (its sandbox
    # denies every other read; Claude-CLI sessions read anywhere).
    "agy_read_dirs": [],
    # Directories outside the repository that builder and worker sessions on Claude-CLI harnesses
    # may read and write (`--add-dir`): tool checkouts and their builds, never installs.
    "session_dirs": [],
    # Facts about this machine every builder gets in its prompt (toolchains and where they are,
    # what is absent, data locations), so no session spends turns re-discovering them.
    "environment": [],
    "idle_minutes": 30,
    # A hosted subscription session that has produced no first model turn after this long is
    # stalled (a silent cap, a stuck proxy) and is stopped as hung, which cools its whole family
    # down. Local and free routes are exempt: a local model's prefill of a large prompt is slow.
    "first_output_minutes": 6,
    # A verify, setup or hook command running longer than this is killed and fails.
    "command_timeout_minutes": 120,
    # Machine-wide slots for verification runs (`wpo verify` in a session and the runner's checks):
    # one more waits until a slot frees, so parallel lanes do not run more full builds than the
    # disks and memory carry. Integration takes none (one runs at a time anyway). 0: no limit.
    "build_slots": 0,
    # Continuous operation is opt-in via `wpo continuous start`; all values are local policy.
    "continuous": {"interval_seconds": 30, "checkpoint_seconds": 3600, "no_progress_seconds": 1800, "failed_rounds": 3},
    # Lanes `wpo lanes resume` keeps live at once, pool lanes not counted; lanes nearest to merging
    # (WPs in review or changes requested) start first. 0: no limit.
    "max_active_lanes": 0,
    # Output that marks a failed check as the machine's fault, not the code's (a killed command, a
    # full disk, a DLL that could not start under memory pressure, a full page file): when every
    # failure carries one, the verification is retried after `infrastructure_retry_minutes`
    # without counting a failed round.
    "infrastructure_failure_markers": ["(killed after", "STATUS_DLL_INIT_FAILED", "0xc0000142", "os error 1455", "paging file is too small",
                                       "There is not enough space on the disk", "os error 112", "No space left on device", "LNK1102", "LNK1201"],
    "infrastructure_retry_minutes": 20,
    # A builder session that ends short of review (no passing wpo verify) and not blocked is
    # continued at once without counting a failed round, up to this many times in a row; then the
    # round counts as stopped short.
    "interrupted_session_resumes": 3,
    "worker_idle_minutes": 20,
    # Free routes stall server-side far more often than paid ones (a reply that never comes), so
    # their sessions are given up on sooner. Tool-process CPU still counts as activity.
    "free_idle_minutes": 10,
    # A WP is re-evaluated (why is it not converging, what changes) once this many rounds failed
    # since the last re-evaluation; a builder that reports itself blocked is re-evaluated at once.
    "evaluate_after_failures": 2,
    "evaluation_spec": "code-hard",
    # Re-evaluations that did not make a WP converge before the orchestrator takes it over.
    "orchestrator_after_evaluations": 3,
    "integration_mutex": None,  # default: derived from the main checkout path
    "commit_footer": "",
    # Optional generated board, relative to the main checkout (keep it gitignored).
    "status_board": None,
    # The orchestrator's 5h usage must be under this before a supervisor reports "finished"; null disables.
    "orchestrator_room_percent": 70,
    # The model family the orchestrator runs on, whose room that is. Null: under T3, the family of the
    # provider its coordinator was attached from (`wpo t3 attach`), else claude.
    "orchestrator_family": None,
    # Overrides merged over the skill's routing policy (models/tiers.json).
    "routing": {},
    # Staged mode for small-context models (SKILL.md, "Staged mode").
    "staged": {"planner": "code-hard", "executor": "code-simple", "assembler": None, "context_tokens": 50000, "max_replans": 2},
    "gate": {"clean": None, "extra": []},
    # `wpo lint` (lint.py). `forbidden_verify`: Verify commands the project forbids, each
    # {"pattern": <regex searched in each command>, "message": <why, and what to run instead>,
    # "severity": "error" (default) or "warning"}. `similarity_warn`: a WP whose TF-IDF cosine with
    # another WP (title, Goal, Deliverables, Acceptance criteria; done WPs included) reaches this is
    # warned that its work may be done or planned there, naming the `similarity_top` most similar;
    # null disables it. Tune the example threshold against the project's WP corpus (similarity.py).
    "lint": {"forbidden_verify": [], "similarity_warn": 0.30, "similarity_top": 3},
    # `wpo audit` (audit.py): lint over every open WP into `<runs>/audits/<date>.md`, then a read-only
    # review session on `spec` (never a free or local route) for the judgment parts, which reads
    # `context_files` (the decisions log, the instructions file; paths in the main checkout) first.
    # `schedule`: explicit standalone OS scheduling (Windows task/Linux user timer; day MON..SUN,
    # local time HH:MM).
    "audit": {"spec": "code-hard", "context_files": [], "schedule": {"day": "MON", "time": "09:00"}},
    # How verify and hook commands are run.
    "shell": ["pwsh", "-NoProfile", "-Command"] if sys.platform == "win32" else ["bash", "-lc"],
}


class ProjectError(Exception):
    """A project that cannot be located or whose configuration is invalid."""


def _merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        merged[key] = _merge(base[key], value) if isinstance(value, dict) and isinstance(base.get(key), dict) else value
    return merged


def git(root: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess:
    completed = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and completed.returncode != 0:
        raise ProjectError(f"git {' '.join(arguments)} in {root} failed: {(completed.stderr or completed.stdout).strip()}")
    return completed


def main_checkout_of(path: Path) -> Path:
    """The main working tree of the repository containing `path`: the first `git worktree list` entry."""
    listing = git(path, "worktree", "list", "--porcelain").stdout
    first = listing.splitlines()[0] if listing else ""
    if not first.startswith("worktree "):
        raise ProjectError(f"git worktree list named no main worktree for {path}")
    return Path(first.removeprefix("worktree ").strip()).resolve()


@dataclass(frozen=True)
class Project:
    """A configured repository; `root` is its main checkout."""

    root: Path
    config: dict
    execution_mode: str = "standalone"
    data_dir: Path = DEFAULT_DATA_DIR
    machine_defaults: dict = field(default_factory=dict)

    @classmethod
    def locate(cls, start: Path | None = None, machine_defaults: dict | None = None, execution_mode: str = "standalone",
               data_dir: Path | None = None) -> Project:
        root = main_checkout_of((start or Path.cwd()).resolve())
        config_path = root / CONFIG_RELATIVE_PATH
        if not config_path.exists():
            raise ProjectError(f"{config_path} does not exist; copy templates/config.example.json from the skill and adapt it")
        # Every key overrides its default on its own (objects merge per key), so `{}` is all defaults.
        override = json.loads(config_path.read_text(encoding="utf-8"))
        defaults_copy = dict(machine_defaults or {})
        # `_merge` shares untouched nested values with its inputs; copy so this project's config never aliases them.
        config = copy.deepcopy(_merge(_merge({**DEFAULTS, "name": root.name}, defaults_copy), override))
        unknown = (set(override) | set(defaults_copy)) - set(DEFAULTS) - {"name", "$comment"}
        if unknown:
            raise ProjectError(f"{config_path}: unknown keys {sorted(unknown)}")
        cls._validate_tracker_config(config_path, config)
        resolved_data = (data_dir or DEFAULT_DATA_DIR).expanduser()
        return cls(root, config, execution_mode, resolved_data, defaults_copy)

    @staticmethod
    def _validate_tracker_config(config_path: Path, config: dict) -> None:
        if config["tracker"] not in TRACKERS:
            raise ProjectError(f"{config_path}: tracker must be one of {', '.join(TRACKERS)}")
        if config["delivery"] not in DELIVERY_MODES:
            raise ProjectError(f"{config_path}: delivery must be one of {', '.join(DELIVERY_MODES)}")
        github = config.get("github")
        if not isinstance(github, dict):
            raise ProjectError(f"{config_path}: github must be an object")
        unknown_gh = set(github) - set(GITHUB_DEFAULTS)
        if unknown_gh:
            raise ProjectError(f"{config_path}: unknown github keys {sorted(unknown_gh)}")
        if github["merge_method"] not in MERGE_METHODS:
            raise ProjectError(f"{config_path}: github.merge_method must be one of {', '.join(MERGE_METHODS)}")
        if github["auto_merge_fallback"] not in AUTO_MERGE_FALLBACKS:
            raise ProjectError(f"{config_path}: github.auto_merge_fallback must be one of {', '.join(AUTO_MERGE_FALLBACKS)}")

    @property
    def name(self) -> str:
        return self.config["name"]

    @property
    def tracker(self) -> str:
        return self.config["tracker"]

    @property
    def is_github(self) -> bool:
        return self.tracker == "github"

    @property
    def delivery_mode(self) -> str:
        configured = self.config["delivery"]
        if configured == "auto":
            return "pr-automerge" if self.is_github else "local-ff"
        return configured

    @property
    def require_owns(self) -> bool:
        configured = self.config["require_owns"]
        return (not self.is_github) if configured is None else bool(configured)

    @property
    def github_config(self) -> dict:
        return self.config["github"]

    def _external_runs_for_key(self, key: str) -> Path:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", self.name).strip("-") or "project"
        digest = hashlib.sha1(key.encode()).hexdigest()[:12]
        return self.data_dir.expanduser() / "projects" / f"{slug}-{digest}" / "runs"

    def external_runs_dir(self) -> Path:
        canonical_root = os.path.normcase(str(self.root.resolve()))
        canonical = self._external_runs_for_key(canonical_root)
        # If `canonical` already exists and is explicitly claimed by a different case-distinct POSIX
        # checkout (e.g. an upgraded pre-A34 directory), isolate this checkout under a distinct key.
        if canonical.is_dir():
            owner_file = canonical / "project-root.txt"
            owner_text = owner_file.read_text(encoding="utf-8").strip() if owner_file.is_file() else None
            if owner_text is not None and owner_text != canonical_root:
                return self._external_runs_for_key(f"root:{canonical_root}")
            return canonical
        # A44: Preserve pre-upgrade POSIX external ledgers created with lowercased path hashing
        # when no canonical ledger exists yet and the legacy directory is not claimed by another checkout.
        if os.name != "nt":
            for legacy_key in (str(self.root).lower(), str(self.root.resolve()).lower()):
                legacy = self._external_runs_for_key(legacy_key)
                if legacy != canonical and legacy.is_dir():
                    owner_file = legacy / "project-root.txt"
                    owner_text = owner_file.read_text(encoding="utf-8").strip() if owner_file.is_file() else None
                    if owner_text is None or owner_text == canonical_root:
                        return legacy
        return canonical

    def _resolve_runs_dir(self) -> Path:
        configured = self.config["runs_dir"]
        if configured is None:
            return self.external_runs_dir() if self.is_github else self.root / ".orchestration/runs"
        configured_text = str(configured)
        if configured_text == "external":
            return self.external_runs_dir()
        expanded = Path(configured_text).expanduser()
        return expanded if expanded.is_absolute() else self.root / expanded

    @property
    def is_external_ledger(self) -> bool:
        return not self._resolve_runs_dir().resolve().is_relative_to(self.root.resolve())

    @property
    def runs_dir(self) -> Path:
        directory = self._resolve_runs_dir()
        directory.mkdir(parents=True, exist_ok=True)
        if self.is_external_ledger:
            owner_file = directory / "project-root.txt"
            if not owner_file.exists():
                try:
                    owner_file.write_text(os.path.normcase(str(self.root.resolve())) + "\n", encoding="utf-8")
                except OSError:
                    pass
        return directory

    def wp_run_dir(self, wp_id: str) -> Path:
        directory = self.runs_dir / wp_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    @property
    def wp_dir_relative(self) -> str:
        return self.config["wp_dir"].replace("\\", "/").rstrip("/")

    def wp_dir(self, tree: Path | None = None) -> Path:
        return (tree or self.root) / self.wp_dir_relative

    @cached_property
    def worktrees_root(self) -> Path:
        """Resolved once per Project: every effective-WP listing asks for each WP's worktree."""
        configured = self.config["worktrees_root"]
        if configured:
            return (self.root / configured).resolve()
        return self.root.parent / f"{self.root.name}-worktrees"

    def _state_record(self, wp_id: str) -> dict:
        path = self._resolve_runs_dir() / wp_id / "state.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def worktree(self, wp_id: str) -> Path:
        if self.execution_mode == "t3":
            record = self._resolve_runs_dir() / wp_id / "t3-workspace.json"
            if record.is_file():
                return Path(json.loads(record.read_text(encoding="utf-8"))["path"])
        if bound := self._state_record(wp_id).get("worktree"):
            return Path(bound)
        return self.worktrees_root / wp_id

    def branch(self, wp_id: str) -> str:
        if self.execution_mode == "t3":
            record = self._resolve_runs_dir() / wp_id / "t3-workspace.json"
            if record.is_file():
                return json.loads(record.read_text(encoding="utf-8"))["branch"]
        if bound := self._state_record(wp_id).get("branch"):
            return str(bound)
        return f"{self.config['branch_prefix']}{wp_id}"

    def resolve_legacy_wp_id(self, wp_id: str) -> str:
        """Maps a legacy `WP-XXXX` id to its migrated `GH-N` id when running under the GitHub tracker,
        enforcing the same repository-bound, unambiguous mapping rules as migration."""
        if not self.is_github or not wp_id.startswith("WP-"):
            return wp_id
        runs = self._resolve_runs_dir()
        repo = str(self.github_config.get("repo") or "").strip().lower()
        if not repo:
            remote = str(self.github_config.get("remote") or "origin")
            url_res = git(self.root, "remote", "get-url", remote, check=False)
            if url_res.returncode == 0 and url_res.stdout.strip():
                from .github import parse_github_repo
                parsed_repo = parse_github_repo(url_res.stdout)
                if parsed_repo:
                    repo = parsed_repo.strip().lower()
        candidates = [runs / "migration-state.json"]
        repo_runs = self.root / ".orchestration" / "runs" / "migration-state.json"
        if repo_runs.resolve() != candidates[0].resolve():
            candidates.append(repo_runs)
        for state_path in candidates:
            if not state_path.is_file():
                continue
            try:
                data = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            state_repo = str(data.get("repo") or "").strip().lower()
            # Reject unbound checkpoints with no repository identity or mismatched repository.
            if not state_repo or (repo and state_repo != repo):
                continue
            id_map = data.get("map")
            if isinstance(id_map, dict) and wp_id in id_map:
                try:
                    return f"GH-{int(id_map[wp_id])}"
                except (TypeError, ValueError):
                    pass
        if runs.is_dir():
            # Verify ledger-level repository binding (ledger-meta.json or github-cache.json) before
            # falling back to scanning per-issue state files.
            ledger_repo: str | None = None
            for meta_name in ("ledger-meta.json", "github-cache.json"):
                meta_file = runs / meta_name
                if not meta_file.is_file():
                    continue
                try:
                    meta_val = str(json.loads(meta_file.read_text(encoding="utf-8")).get("repo") or "").strip().lower()
                except (OSError, ValueError, AttributeError):
                    meta_val = ""
                if meta_val:
                    if repo and meta_val != repo:
                        return wp_id
                    ledger_repo = meta_val
                    break
            matches: list[str] = []
            for state_file in sorted(runs.glob("GH-*/state.json")):
                try:
                    data = json.loads(state_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict) or data.get("legacy_wp_id") != wp_id:
                    continue
                item_repo = str(
                    data.get("repo")
                    or (data.get("pr_delivery") or {}).get("repo")
                    or ledger_repo
                    or ""
                ).strip().lower()
                # Require positive repository identity matching `repo` (same rule as checkpoints).
                if not item_repo or (repo and item_repo != repo):
                    continue
                matches.append(state_file.parent.name)
            if len(matches) == 1:
                return matches[0]
        return wp_id

    @property
    def main_branch(self) -> str:
        return self.config["main_branch"]

    def mutex_name(self, kind: str, key: str = "") -> str:
        """A machine-wide mutex name unique to this project (its main checkout path)."""
        digest = hashlib.sha1(os.path.normcase(str(self.root.resolve())).encode()).hexdigest()[:12]
        return f"Global\\wpo-{kind}-{digest}" + (f"-{key}" if key else "")

    @property
    def integration_mutex(self) -> str:
        return self.config["integration_mutex"] or self.mutex_name("integrate")

    def env_for(self, wp_id: str | None) -> dict[str, str]:
        """The project environment for one WP's sessions and commands, "{wp}" substituted."""
        return {key: str(value).replace("{wp}", wp_id or "none") for key, value in self.config["env"].items()}

    def paths_removed_after_merge(self, wp_id: str) -> list[Path]:
        """The WP's configured build output, including its actual retained native checkout."""
        from .artifacts import cleanup_paths
        return cleanup_paths(self, wp_id)

    def lane(self, name: str) -> dict:
        return self.config["lanes"].get(name, {})

    @property
    def commit_footer(self) -> str:
        return self.config["commit_footer"]
