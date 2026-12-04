import json
import os
import stat
import sys

from . import doctor_repair
from .errors import OperationalError
from .layout import (
    MANUAL_MARKER,
    MANUAL_SENTINEL,
    NAME_PATTERN,
    USE_STAGING,
    doctor_operation_lock,
    lexists,
    operation_lock,
    read_lockfile,
    real_kind,
    set_mode,
    validate_manual_sentinel,
    validate_skillsets_directory,
)
from .metadata import parse_frontmatter, printable_text, read_skill_text


def doctor_alias(path, target, errors):
    if not lexists(path):
        errors.append(f"managed alias is missing: {path}")
        return
    if not path.is_symlink():
        errors.append(f"managed alias must be a symlink: {path} -> {target}")
        return
    try:
        actual = os.readlink(path)
    except OSError as error:
        errors.append(f"could not read managed alias {path}: {error}")
        return
    if actual != target:
        errors.append(
            f"managed alias is noncanonical: {path} -> {actual}; expected {target}"
        )


def inspect_lockfile_entry(path, errors):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        errors.append(f"lockfile is missing: {path}")
        return False
    except OSError as error:
        errors.append(f"could not inspect lockfile {path}: {error}")
        return False
    if stat.S_ISLNK(mode):
        errors.append(f"lockfile symlink is not allowed: {path}")
        return False
    if not stat.S_ISREG(mode):
        errors.append(f"lockfile must be a real regular file: {path}")
        return False
    return True


def doctor_lockfile(path, errors):
    if not inspect_lockfile_entry(path, errors):
        return None
    try:
        return read_lockfile(path)
    except OperationalError as error:
        errors.append(str(error))
        return None
    except Exception as error:  # noqa: BLE001 - continue diagnosing after a reader failure.
        errors.append(f"could not read lockfile {path}: {error}")
        return None


def doctor_manual_marker(path, errors):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    except OSError as error:
        errors.append(f"could not inspect manual marker {path}: {error}")
        return False
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        errors.append(f"manual marker must be a real empty regular file: {path}")
        return False
    try:
        if path.stat().st_size != 0:
            errors.append(f"manual marker must be empty: {path}")
            return False
    except OSError as error:
        errors.append(f"could not inspect manual marker {path}: {error}")
        return False
    return True


def classify_skill_entry(candidate, set_name, errors):
    try:
        mode = candidate.lstat().st_mode
    except OSError as error:
        errors.append(f"could not inspect skill {candidate}: {error}")
        return None
    if stat.S_ISREG(mode):
        return None
    if stat.S_ISLNK(mode):
        errors.append(
            f"skill directory symlink is not allowed in {set_name!r}: {candidate}"
        )
        return None
    if not stat.S_ISDIR(mode):
        errors.append(f"unsupported skill entry type in {set_name!r}: {candidate}")
        return None
    return candidate


def inspect_skill_metadata(candidate, set_name, errors):
    try:
        text, reason = read_skill_text(candidate)
        if reason is None:
            _metadata, reason = parse_frontmatter(text)
    except Exception as error:  # noqa: BLE001 - continue inspecting the remaining skills.
        errors.append(f"could not inspect skill metadata {candidate}: {error}")
        return
    if reason is not None:
        errors.append(
            f"invalid skill metadata in {set_name!r}/{candidate.name}: {reason}"
        )


def doctor_skills(skills, set_name, errors):
    installed = set()
    try:
        candidates = sorted(skills.iterdir(), key=lambda path: path.name)
    except OSError as error:
        errors.append(f"could not inspect skills directory {skills}: {error}")
        return None
    for candidate in candidates:
        directory = classify_skill_entry(candidate, set_name, errors)
        if directory is None:
            continue
        installed.add(directory.name)
        inspect_skill_metadata(directory, set_name, errors)
    return installed


def doctor_skills_directory(path, name, errors):
    skills = path / "skills"
    try:
        skills_mode = skills.lstat().st_mode
    except FileNotFoundError:
        errors.append(f"skills directory is missing: {skills}")
    except OSError as error:
        errors.append(f"could not inspect skills directory {skills}: {error}")
    else:
        if stat.S_ISLNK(skills_mode):
            errors.append(f"skills directory symlink is not allowed: {skills}")
        elif not stat.S_ISDIR(skills_mode):
            errors.append(f"skills must be a real directory: {skills}")
        else:
            return doctor_skills(skills, name, errors)
    return None


def doctor_skill_inventory(name, installed, lock, warnings):
    locked = set(lock["skills"])
    for skill_name in sorted(installed - locked):
        warnings.append(
            f"installed skill directory {skill_name!r} in {name!r} is missing from the lockfile"
        )
    for skill_name in sorted(locked - installed):
        warnings.append(
            f"lockfile skill {skill_name!r} in {name!r} has no real direct skill directory"
        )


def doctor_set(path, name, errors, warnings):
    try:
        mode = path.lstat().st_mode
    except OSError as error:
        errors.append(f"could not inspect skillset {name!r} at {path}: {error}")
        return None
    if stat.S_ISLNK(mode):
        errors.append(f"skillset directory symlink is not allowed: {path}")
        return None
    if not stat.S_ISDIR(mode):
        errors.append(f"skillset must be a real directory: {path}")
        return None

    installed = doctor_skills_directory(path, name, errors)
    marker = path / MANUAL_MARKER
    lockfile = path / ".skill-lock.json"
    marker_exists = lexists(marker)
    if marker_exists:
        marker_valid = doctor_manual_marker(marker, errors)
        if lexists(lockfile):
            errors.append(f"manual skillset must not contain a lockfile: {lockfile}")
        if installed is None or not marker_valid or lexists(lockfile):
            return None
        return "manual"
    lock = doctor_lockfile(lockfile, errors)
    if installed is None or lock is None:
        return None
    doctor_skill_inventory(name, installed, lock, warnings)
    return "managed"


def doctor_skillsets_directory(root, errors):
    try:
        return validate_skillsets_directory(root)
    except OperationalError as error:
        errors.append(str(error))
        return None


def doctor_active_alias(active, skillsets, skillsets_valid, errors):
    if not lexists(active):
        errors.append(f"managed active alias is missing: {active}")
        return None
    elif not active.is_symlink():
        errors.append(f"managed active alias must be a symlink: {active}")
        return None
    else:
        try:
            target = os.readlink(active)
        except OSError as error:
            errors.append(f"could not read managed active alias {active}: {error}")
            return None
        else:
            prefix = "skillsets/"
            candidate = target[len(prefix) :] if target.startswith(prefix) else ""
            if not NAME_PATTERN.fullmatch(candidate) or target != prefix + candidate:
                errors.append(
                    f"active alias has a noncanonical target; expected skillsets/NAME: {target}"
                )
                return None
            elif skillsets_valid and not lexists(skillsets / candidate):
                errors.append(f"active target is missing: {active} -> {target}")
                return None
            elif not skillsets_valid:
                return None
            else:
                return candidate
    return None


def doctor_skillset_entries(skillsets, errors, warnings):
    try:
        entries = sorted(skillsets.iterdir(), key=lambda path: path.name)
    except OSError as error:
        errors.append(f"could not inspect skillsets directory {skillsets}: {error}")
        return
    for entry in entries:
        if entry.name.startswith(".skillset-create-") and entry.name.endswith(
            ".staging"
        ):
            errors.append(f"stale create staging path must be recovered: {entry}")
            continue
        if entry.name.startswith("."):
            continue
        if not NAME_PATTERN.fullmatch(entry.name):
            errors.append(
                f"invalid skillset name {entry.name!r} at {entry}; "
                "use lowercase letters, digits, '_' or '-'"
            )
        doctor_set(entry, entry.name, errors, warnings)


def canonical_use_record(record):
    return json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n"


def valid_active_target(target):
    prefix = "skillsets/"
    name = (
        target[len(prefix) :]
        if isinstance(target, str) and target.startswith(prefix)
        else ""
    )
    return target == prefix + name and bool(NAME_PATTERN.fullmatch(name))


def read_use_staging(root, errors=None):
    path = root / USE_STAGING
    try:
        record = _read_use_record(path)
        _check_staged_use_targets(root, path, record)
        _check_staged_use_aliases(root, record)
    except OperationalError as error:
        if errors is not None:
            errors.append(str(error))
        return None
    return record


def _read_use_record(path):
    if not real_kind(path, stat.S_ISREG):
        raise OperationalError(
            f"stale activation staging record must be a real regular file: {path}"
        )
    try:
        contents = path.read_text(encoding="utf-8")
        record = json.loads(contents)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise OperationalError(
            f"stale activation staging record is invalid {path}: {error}"
        ) from error
    if (
        not isinstance(record, dict)
        or record.get("version") != 1
        or set(record) != {"version", "old", "new"}
        or not all(
            isinstance(record.get(key), dict) and set(record[key]) == {"active", "lock"}
            for key in ("old", "new")
        )
        or any(
            not isinstance(record[key][field], str)
            for key in ("old", "new")
            for field in ("active", "lock")
        )
        or contents != canonical_use_record(record)
    ):
        raise OperationalError(
            f"stale activation staging record is malformed or noncanonical: {path}"
        )
    return record


def _check_staged_use_targets(root, path, record):
    for side in ("old", "new"):
        active = record[side]["active"]
        lock = record[side]["lock"]
        if not valid_active_target(active) or lock not in {
            "active/.skill-lock.json",
            MANUAL_SENTINEL,
        }:
            raise OperationalError(
                f"stale activation staging record is malformed or noncanonical: {path}"
            )
        name = active[len("skillsets/") :]
        try:
            mode = set_mode(root, name)
        except OperationalError as error:
            raise OperationalError(
                f"stale activation staging target is invalid for {name!r}: {error}"
            ) from error
        expected_lock = (
            MANUAL_SENTINEL if mode == "manual" else "active/.skill-lock.json"
        )
        if lock != expected_lock:
            raise OperationalError(
                f"stale activation staging record has a mode-mismatched lock target: {path}"
            )


def _check_staged_use_aliases(root, record):
    for alias, field in (
        (root / "active", "active"),
        (root / ".skill-lock.json", "lock"),
    ):
        if not alias.is_symlink():
            raise OperationalError(
                f"stale activation staging cannot recover non-symlink alias: {alias}"
            )
        try:
            actual = os.readlink(alias)
        except OSError as error:
            raise OperationalError(
                f"could not read stale activation alias {alias}: {error}"
            ) from error
        if actual not in {record["old"][field], record["new"][field]}:
            raise OperationalError(
                f"stale activation staging has an unknown alias target: {alias} -> {actual}"
            )


def recover_staged_use(root):
    errors = []
    record = read_use_staging(root, errors)
    if record is None:
        raise OperationalError("; ".join(errors))
    doctor_repair.apply_staged_use(root, record)


def doctor_inspection(root, errors, warnings):
    skillsets = doctor_skillsets_directory(root, errors)
    skillsets_valid = skillsets is not None
    if skillsets is None:
        skillsets = root / "skillsets"

    doctor_alias(root / "skills", "active/skills", errors)
    active_name = doctor_active_alias(
        root / "active", skillsets, skillsets_valid, errors
    )
    if active_name is None:
        doctor_alias(root / ".skill-lock.json", "active/.skill-lock.json", errors)
    else:
        active_path = skillsets / active_name
        manual = lexists(active_path / MANUAL_MARKER)
        lock_target = MANUAL_SENTINEL if manual else "active/.skill-lock.json"
        doctor_alias(root / ".skill-lock.json", lock_target, errors)
        if manual:
            try:
                validate_manual_sentinel(root)
            except OperationalError as error:
                errors.append(str(error))

    use_staging = root / USE_STAGING
    if lexists(use_staging):
        staging_errors = []
        if read_use_staging(root, staging_errors) is None:
            errors.extend(staging_errors)
        else:
            errors.append(f"interrupted activation must be completed: {use_staging}")

    if skillsets_valid:
        doctor_skillset_entries(skillsets, errors, warnings)


def doctor_findings(root):
    errors = []
    warnings = []
    try:
        root_mode = root.lstat().st_mode
    except FileNotFoundError:
        root_mode = None
    except OSError as error:
        errors.append(f"could not inspect managed root {root}: {error}")
        root_mode = False
    if root_mode is not None and (
        root_mode is False or stat.S_ISLNK(root_mode) or not stat.S_ISDIR(root_mode)
    ):
        if root_mode is not False:
            errors.append(f"managed root must be a real directory: {root}")
    else:
        with doctor_operation_lock(root, errors):
            doctor_inspection(root, errors, warnings)
    return errors, warnings


def emit_findings(errors, warnings):
    for message in sorted(errors):
        print(f"skillset: error: {printable_text(message)}", file=sys.stderr)
    for message in sorted(warnings):
        print(f"skillset: warning: {printable_text(message)}", file=sys.stderr)


def doctor(root, fix=False):
    errors, warnings = doctor_findings(root)
    if not fix:
        emit_findings(errors, warnings)
        return 1 if errors else 0

    staged_errors = []
    staged = (
        read_use_staging(root, staged_errors) if lexists(root / USE_STAGING) else None
    )
    if staged is not None:
        print(
            "Complete the verified interrupted activation? [y/N] ",
            end="",
            file=sys.stderr,
            flush=True,
        )
        if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
            emit_findings(errors, warnings)
            return 1
        with operation_lock(root, create=False):
            recover_staged_use(root)
        errors, warnings = doctor_findings(root)

    active_name = None
    if not lexists(root / "active"):
        active_name = doctor_repair.select_active_repair(root)
        if active_name is None:
            emit_findings(errors, warnings)
            return 1 if errors else 0

    candidates = doctor_repair.safe_repair_candidates(root, active_name)
    if not candidates or not doctor_repair.confirm_repairs(candidates):
        emit_findings(errors, warnings)
        return 1 if errors else 0

    errors, warnings = _repair_and_inspect(root, active_name, candidates)
    emit_findings(errors, warnings)
    return 1 if errors else 0


def _repair_and_inspect(root, active_name, candidates):
    advisory_lock = root / ".skillset.lock"
    advisory_was_missing = any(
        candidate == advisory_lock for candidate, _ in candidates
    )
    with operation_lock(root, create=True):
        repaired = doctor_repair.repair_candidates(root, active_name)
        errors = []
        warnings = []
        doctor_inspection(root, errors, warnings)
    if advisory_was_missing and real_kind(advisory_lock, stat.S_ISREG):
        repaired.insert(0, advisory_lock)
    for candidate in repaired:
        print(f"skillset: repaired: created {candidate}", file=sys.stderr)
    return errors, warnings
