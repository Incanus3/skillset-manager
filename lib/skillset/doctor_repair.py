"""Plan and apply repairs to the managed skillset layout."""

import os
import stat
import sys

from .errors import OperationalError
from .layout import (
    MANUAL_MARKER,
    MANUAL_SENTINEL,
    NAME_PATTERN,
    USE_STAGING,
    configured_skillsets_directory,
    ensure_manual_sentinel,
    lexists,
    manual_sentinel_path,
    real_kind,
    skillset_mode,
    validate_manual_sentinel,
    validate_skillsets_directory,
    write_empty_lock,
)


def _replace_recovery_alias(root, name, target):
    destination = root / name
    temporary = root / f".{name.lstrip('.')}.skillset-recovery-link.staging"
    try:
        os.symlink(target, temporary)
        os.replace(temporary, destination)
    finally:
        if lexists(temporary):
            try:
                temporary.unlink()
            except OSError:
                pass


def apply_staged_use(root, record):
    """Apply a verified activation record while the caller holds the lock."""
    try:
        if record["new"]["lock"] == MANUAL_SENTINEL:
            validate_manual_sentinel(root)
        _replace_recovery_alias(root, "active", record["new"]["active"])
        _replace_recovery_alias(root, ".skill-lock.json", record["new"]["lock"])
        active = root / "active"
        lock = root / ".skill-lock.json"
        if not (
            active.is_symlink()
            and lock.is_symlink()
            and os.readlink(active) == record["new"]["active"]
            and os.readlink(lock) == record["new"]["lock"]
        ):
            raise OperationalError(
                "activation aliases did not reach their intended targets"
            )
        (root / USE_STAGING).unlink()
    except OperationalError:
        raise
    except Exception as error:
        raise OperationalError(
            f"could not complete interrupted activation; staging was retained at {root / USE_STAGING}: {error}"
        ) from error


def repairable_active_names(root):
    """Return valid configured skillsets that can be selected interactively."""
    try:
        skillsets = configured_skillsets_directory(root)
    except OperationalError:
        return []
    if skillsets is None:
        return []
    link = root / "skillsets"
    if lexists(link):
        try:
            validate_skillsets_directory(root)
        except OperationalError:
            return []
    try:
        entries = sorted(skillsets.iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    names = []
    for entry in entries:
        if not NAME_PATTERN.fullmatch(entry.name):
            continue
        try:
            skillset_mode(entry)
        except OperationalError:
            continue
        names.append(entry.name)
    return names


def select_active_repair(root):
    names = repairable_active_names(root)
    if not names:
        return None
    print("Select the active skillset to restore:", file=sys.stderr)
    for name in names:
        print(f"  {name}", file=sys.stderr)
    print("Active skillset (blank to cancel): ", end="", file=sys.stderr, flush=True)
    selected = sys.stdin.readline().strip()
    return selected if selected in names else None


def safe_repair_candidates(root, active_name=None):
    """Return missing entries that can be recreated without guessing metadata."""
    if not real_kind(root, stat.S_ISDIR):
        return []

    advisory_lock = root / ".skillset.lock"
    if lexists(advisory_lock) and not real_kind(advisory_lock, stat.S_ISREG):
        return []

    candidates = []
    if not lexists(advisory_lock):
        candidates.append((advisory_lock, None))

    skillsets_link = root / "skillsets"
    try:
        configured = configured_skillsets_directory(root)
    except OperationalError:
        return candidates
    if configured is not None and not lexists(skillsets_link):
        skillsets = configured
        candidates.append((skillsets_link, os.fspath(configured)))
    else:
        try:
            skillsets = validate_skillsets_directory(root)
        except OperationalError:
            return candidates
    try:
        entries = sorted(skillsets.iterdir(), key=lambda path: path.name)
    except OSError:
        return candidates
    candidates.extend(_active_repair_candidates(root, skillsets, active_name))
    candidates.extend(_missing_empty_set_lockfiles(entries))
    return candidates


def _active_repair_candidates(root, skillsets, active_name):
    active = root / "active"
    if active_name is None and active.is_symlink():
        try:
            target = os.readlink(active)
            prefix = "skillsets/"
            active_name = target[len(prefix) :] if target.startswith(prefix) else ""
            if target == prefix + active_name and NAME_PATTERN.fullmatch(active_name):
                skillset_mode(skillsets / active_name)
        except (OSError, OperationalError):
            active_name = None
    if active_name is None:
        return
    try:
        mode = skillset_mode(skillsets / active_name)
    except OperationalError:
        return
    yield from _missing_activation_entries(root, active, active_name, mode)


def _missing_activation_entries(root, active, active_name, mode):
    if not lexists(active):
        yield (active, f"skillsets/{active_name}")
    skills_alias = root / "skills"
    if not lexists(skills_alias):
        yield (skills_alias, "active/skills")
    lock_alias = root / ".skill-lock.json"
    lock_target = MANUAL_SENTINEL if mode == "manual" else "active/.skill-lock.json"
    if not lexists(lock_alias):
        yield (lock_alias, lock_target)
    if mode == "manual":
        sentinel = manual_sentinel_path(root)
        if not lexists(sentinel):
            yield (sentinel, None)


def _missing_empty_set_lockfiles(entries):
    for entry in entries:
        if not NAME_PATTERN.fullmatch(entry.name) or not real_kind(entry, stat.S_ISDIR):
            continue
        skills = entry / "skills"
        marker = entry / MANUAL_MARKER
        lockfile = entry / ".skill-lock.json"
        if not real_kind(skills, stat.S_ISDIR) or lexists(marker) or lexists(lockfile):
            continue
        try:
            if any(skills.iterdir()):
                continue
        except OSError:
            continue
        yield lockfile, None


def confirm_repairs(candidates):
    print("Create these safe replacement files?", file=sys.stderr)
    for candidate, _target in candidates:
        print(f"  {candidate}", file=sys.stderr)
    print("Proceed? [y/N] ", end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().lower() in {"y", "yes"}


def repair_candidates(root, active_name):
    repaired = []
    for candidate, target in safe_repair_candidates(root, active_name):
        if target is not None:
            try:
                os.symlink(target, candidate)
            except FileExistsError:
                continue
            except OSError as error:
                raise OperationalError(
                    f"could not create replacement alias {candidate}: {error}"
                ) from error
            repaired.append(candidate)
            continue
        if candidate == manual_sentinel_path(root):
            ensure_manual_sentinel(root)
            repaired.append(candidate)
            continue
        if candidate.name != ".skill-lock.json":
            continue
        try:
            write_empty_lock(candidate)
        except FileExistsError:
            continue
        except OSError as error:
            raise OperationalError(
                f"could not create replacement lockfile {candidate}: {error}"
            ) from error
        repaired.append(candidate)
    return repaired
