"""Filesystem operations shared by flattened skill projections."""

import os
import stat
from contextlib import ExitStack, contextmanager
from errno import EINVAL
from pathlib import Path

from .errors import OperationalError, ProjectionInterrupted
from .layout import NAME_PATTERN, real_kind, validate_set


def managed_projection_target(root, name):
    return str((root / "skillsets" / name / "skills").absolute())


def scope_directory(root, scope, worktree=None):
    return root.parent if scope == "global" else (worktree or Path.cwd())


def skill_targets(targets, name):
    return tuple(os.path.join(target, name) for target in targets)


def resolve_projection_root(source_path, projection_root, *, harness, scope):
    try:
        resolved_source = source_path.resolve(strict=True)
        resolved_projection = projection_root.resolve(strict=False)
    except (OSError, RuntimeError) as error:
        raise OperationalError(
            f"could not resolve {harness} {scope} projection containment: {error}"
        ) from error
    if (
        resolved_source == resolved_projection
        or resolved_source in resolved_projection.parents
    ):
        raise OperationalError(
            f"{harness} {scope} projection must not be rooted inside its "
            f"skill source: {projection_root} is inside {source_path}"
        )
    return resolved_source, resolved_projection


def canonical_target(target, expected):
    return os.path.isabs(target) and target.rstrip("/") in expected


def link_target_at(directory_fd, name, *, harness):
    try:
        metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise OperationalError(
            f"could not inspect {harness} entry {name!r}: {error}"
        ) from error
    if not stat.S_ISLNK(metadata.st_mode):
        return None
    try:
        return os.readlink(name, dir_fd=directory_fd)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == EINVAL:
            return None
        raise OperationalError(
            f"could not inspect {harness} entry {name!r}: {error}"
        ) from error


def canonical_link_at(directory_fd, name, targets, *, harness):
    target = link_target_at(directory_fd, name, harness=harness)
    return target is not None and canonical_target(target, targets)


def owned_link_at(directory_fd, name, registered_targets, *, harness):
    if Path(name).name != name:
        return False
    return canonical_link_at(
        directory_fd, name, skill_targets(registered_targets, name), harness=harness
    )


@contextmanager
def open_directory(path, *, flags):
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise OperationalError(
            f"could not open real directory {path}: {error}"
        ) from error
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def same_directory(first, second, *, harness):
    try:
        first_metadata = os.stat(first, follow_symlinks=False)
        second_metadata = os.stat(second, follow_symlinks=False)
        return os.path.samestat(first_metadata, second_metadata)
    except FileNotFoundError:
        try:
            return first.resolve(strict=False) == second.resolve(strict=False)
        except (OSError, RuntimeError) as error:
            raise OperationalError(
                f"could not compare {harness} scope roots: {error}"
            ) from error
    except OSError as error:
        raise OperationalError(
            f"could not compare {harness} scope roots: {error}"
        ) from error


def source_inventory(source_fd, source_path, *, harness):
    inventory = set()
    try:
        names = sorted(os.listdir(source_fd))
    except OSError as error:
        raise OperationalError(
            f"could not inspect {harness} skill source {source_path}: {error}"
        ) from error
    for name in names:
        try:
            metadata = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        except OSError as error:
            raise OperationalError(
                f"could not inspect {harness} skill source {source_path / name}: {error}"
            ) from error
        if stat.S_ISLNK(metadata.st_mode):
            raise OperationalError(
                f"{harness} skill source must not be a symlink: {source_path / name}"
            )
        if stat.S_ISDIR(metadata.st_mode):
            inventory.add(name)
    return inventory


def open_source(root, name, stack, *, flags, harness):
    source_path = validate_set(root, name) / "skills"
    source_fd = stack.enter_context(open_directory(source_path, flags=flags))
    return (
        source_path,
        source_fd,
        source_inventory(source_fd, source_path, harness=harness),
    )


def entry_missing(directory_fd, name):
    try:
        os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def create_scope_directory(path, create, recovery, created_directories, *, harness):
    try:
        create()
    except FileExistsError:
        return
    except KeyboardInterrupt as interrupt:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            raise interrupt from None
        except OSError as error:
            raise ProjectionInterrupted(
                recovery(f"{path}: directory creation could not be verified: {error}")
            ) from error
        created_directories.add(path)
        state = (
            "directory was created"
            if stat.S_ISDIR(metadata.st_mode) and not stat.S_ISLNK(metadata.st_mode)
            else "path changed during directory creation"
        )
        raise ProjectionInterrupted(recovery(f"{path}: {state}")) from interrupt
    except Exception as error:
        if real_kind(path, stat.S_ISDIR):
            created_directories.add(path)
            return
        raise OperationalError(
            f"could not create {harness} container {path}: {error}"
        ) from error
    created_directories.add(path)


def create_link(directory_fd, name, targets, path, recovery, *, harness):
    if canonical_link_at(directory_fd, name, targets, harness=harness):
        return
    if not entry_missing(directory_fd, name):
        raise OperationalError(f"{harness} entry already exists: {path}")
    try:
        os.symlink(targets[0], name, dir_fd=directory_fd)
    except KeyboardInterrupt as interrupt:
        state = (
            "link was created"
            if canonical_link_at(directory_fd, name, targets, harness=harness)
            else "link was not created"
        )
        raise ProjectionInterrupted(recovery(f"{path}: {state}")) from interrupt
    except Exception as error:
        if canonical_link_at(directory_fd, name, targets, harness=harness):
            return
        raise OperationalError(
            f"could not create {harness} link {path}: {error}"
        ) from error


def preflight_registration(directory_fd, path, targets, *, harness):
    if (
        directory_fd is not None
        and not entry_missing(directory_fd, path.name)
        and not canonical_link_at(directory_fd, path.name, targets, harness=harness)
    ):
        raise OperationalError(
            f"{harness} skillset registration already exists: {path}"
        )


def preflight_projection(
    source_inventory_value,
    skills_fd,
    skills_path,
    registrations_fd,
    registration_path,
    targets,
    *,
    harness,
    replacements=None,
):
    preflight_registration(
        registrations_fd, registration_path, targets, harness=harness
    )
    if skills_fd is None:
        return
    for skill_name in source_inventory_value:
        projected_targets = skill_targets(targets, skill_name)
        if canonical_link_at(skills_fd, skill_name, projected_targets, harness=harness):
            continue
        if (
            replacements
            and skill_name in replacements
            and owned_link_at(
                skills_fd, skill_name, replacements[skill_name], harness=harness
            )
        ):
            continue
        if not entry_missing(skills_fd, skill_name):
            raise OperationalError(
                f"{harness} skill entry already exists: {skills_path / skill_name}"
            )


def cross_scope_collision(
    source_inventory_value,
    targets,
    other_skills_fd,
    other_skills_path,
    *,
    harness,
    scope_label="local",
):
    if other_skills_fd is None:
        return None
    for skill_name in source_inventory_value:
        projected_targets = skill_targets(targets, skill_name)
        if canonical_link_at(
            other_skills_fd, skill_name, projected_targets, harness=harness
        ):
            continue
        if not entry_missing(other_skills_fd, skill_name):
            return (
                f"{harness} skill name {skill_name!r} conflicts across "
                f"global and {scope_label} scopes at "
                f"{other_skills_path / skill_name}"
            )
    return None


def validate_scope_collisions(root, names, scope_state, *, flags, harness, targets_for):
    if scope_state.skills_fd is None:
        return
    for name in names:
        with ExitStack() as stack:
            _source_path, _source_fd, inventory = open_source(
                root,
                name,
                stack,
                flags=flags,
                harness=harness,
            )
            problem = cross_scope_collision(
                inventory,
                targets_for(root, name),
                scope_state.skills_fd,
                scope_state.skills_path,
                harness=harness,
            )
            if problem is not None:
                raise OperationalError(problem)


def projection_entry_names(skills_fd, target, *, harness):
    if skills_fd is None:
        return []
    try:
        return os.listdir(skills_fd)
    except OSError as error:
        raise OperationalError(
            f"could not inspect {harness} projection for {target}: {error}"
        ) from error


def owned_names(skills_fd, registered_targets, *, harness):
    return sorted(
        name
        for name in projection_entry_names(
            skills_fd, registered_targets[0], harness=harness
        )
        if owned_link_at(skills_fd, name, registered_targets, harness=harness)
    )


def verify_enabled(inventory, scope_state, registration_path, targets, *, harness):
    if scope_state.registrations_fd is None or not canonical_link_at(
        scope_state.registrations_fd, registration_path.name, targets, harness=harness
    ):
        return f"registration is missing or noncanonical: {registration_path}"
    if scope_state.skills_fd is None:
        return f"projection directory is missing: {scope_state.skills_path}"
    for skill_name in inventory:
        if not canonical_link_at(
            scope_state.skills_fd,
            skill_name,
            skill_targets(targets, skill_name),
            harness=harness,
        ):
            return (
                "projected skill is missing or colliding: "
                f"{scope_state.skills_path / skill_name}"
            )
    stale = (
        set(owned_names(scope_state.skills_fd, targets, harness=harness)) - inventory
    )
    if stale:
        return f"stale projected skill remains: {scope_state.skills_path / min(stale)}"
    return None


def registration_names(scope_state, label, *, harness):
    try:
        names = sorted(os.listdir(scope_state.registrations_fd))
    except OSError as error:
        raise OperationalError(
            f"could not inspect {harness} registrations in {label} "
            f"scope at {scope_state.registrations_path}: {error}"
        ) from error
    return [name for name in names if NAME_PATTERN.fullmatch(name)]
