"""Manage flattened skillset projections discovered by Claude Code."""

import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from errno import EINVAL
from functools import partial
from pathlib import Path

from .errors import ClaudeInterrupted, OperationalError
from .layout import (
    CONFIG_NAME,
    NAME_PATTERN,
    configured_skillsets_path,
    lexists,
    real_kind,
    validate_layout,
    validate_name,
    validate_set,
)
from .metadata import list_named_sets, list_project_sources, list_scoped_sets


DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
PROJECT_OWNERS = ".project"


@dataclass(frozen=True)
class GlobalRegistrationBlocker:
    path: Path
    enabled: bool


def managed_projection_target(root, name):
    return str((root / "skillsets" / name / "skills").absolute())


def projection_targets(root, name):
    """Return the managed target first, then the legacy configured target."""
    validate_name(name)
    managed = managed_projection_target(root, name)
    configured = configured_skillsets_path(root)
    if configured is None:
        return (managed,)
    return managed, str(configured / name / "skills")


def skill_targets(targets, name):
    return tuple(os.path.join(target, name) for target in targets)


def scope_paths(root, scope, *, worktree=None):
    claude = (
        root.parent if scope == "global" else (worktree or Path.cwd())
    )
    claude = claude / ".claude"
    return claude, claude / "skills", claude / ".skillsets"


def scope_option(scope):
    return "" if scope == "global" else f" --{scope}"


def validate_projection_root(source_path, scope, paths):
    projection_root, skills, registrations = paths
    try:
        resolved_source = source_path.resolve(strict=True)
        resolved_projection = projection_root.resolve(strict=False)
    except (OSError, RuntimeError) as error:
        raise OperationalError(
            f"could not resolve Claude Code {scope} projection containment: "
            f"{error}"
        ) from error
    if (
        resolved_source == resolved_projection
        or resolved_source in resolved_projection.parents
    ):
        raise OperationalError(
            f"Claude Code {scope} projection must not be rooted inside its "
            f"skill source: {projection_root} is inside {source_path}"
        )
    storage = resolved_source.parent.parent
    for path in (projection_root, skills, registrations):
        destination = resolved_projection / path.relative_to(projection_root)
        if destination == storage or storage in destination.parents:
            raise OperationalError(
                f"Claude Code {scope} projection must not write inside skillset storage: "
                f"{path} is inside {storage}"
            )


def canonical_target(target, expected):
    return os.path.isabs(target) and target.rstrip("/") in expected


def link_target_at(directory_fd, name):
    try:
        metadata = os.stat(
            name, dir_fd=directory_fd, follow_symlinks=False
        )
    except FileNotFoundError:
        return None
    except OSError as error:
        raise OperationalError(
            f"could not inspect Claude Code entry {name!r}: {error}"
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
            f"could not inspect Claude Code entry {name!r}: {error}"
        ) from error


def canonical_link_at(directory_fd, name, targets):
    target = link_target_at(directory_fd, name)
    return target is not None and canonical_target(target, targets)


def owned_link_at(directory_fd, name, registered_targets):
    if Path(name).name != name:
        return False
    return canonical_link_at(
        directory_fd, name, skill_targets(registered_targets, name)
    )


def _container_error(path):
    raise OperationalError(
        f"Claude Code container must be a real directory: {path}"
    )


def validate_scope_containers(paths):
    for directory in paths:
        try:
            mode = directory.lstat().st_mode
        except FileNotFoundError:
            if directory == paths[0]:
                break
            continue
        except OSError as error:
            raise OperationalError(
                f"could not inspect Claude Code container {directory}: {error}"
            ) from error
        if not stat.S_ISDIR(mode):
            _container_error(directory)


@contextmanager
def open_directory(path):
    try:
        descriptor = os.open(path, DIRECTORY_FLAGS)
    except OSError as error:
        raise OperationalError(
            f"could not open real directory {path}: {error}"
        ) from error
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _identity(metadata):
    return metadata.st_dev, metadata.st_ino


@dataclass(frozen=True)
class ScopeState:
    skills_path: Path
    registrations_path: Path
    skills_fd: int | None
    registrations_fd: int | None


def same_directory(first, second):
    try:
        first_metadata = os.stat(first, follow_symlinks=False)
        second_metadata = os.stat(second, follow_symlinks=False)
        return _identity(first_metadata) == _identity(second_metadata)
    except FileNotFoundError:
        try:
            return first.resolve(strict=False) == second.resolve(strict=False)
        except (OSError, RuntimeError) as error:
            raise OperationalError(
                f"could not compare Claude Code scope roots: {error}"
            ) from error
    except OSError as error:
        raise OperationalError(
            f"could not compare Claude Code scope roots: {error}"
        ) from error


def same_scope_directory(global_paths, local_paths):
    validate_scope_containers(global_paths)
    validate_scope_containers(local_paths)
    return same_directory(global_paths[0], local_paths[0])


def create_scope_directory(path, create, recovery, created_directories):
    try:
        create()
    except FileExistsError:
        return
    except KeyboardInterrupt as interrupt:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            raise interrupt
        except OSError as error:
            raise ClaudeInterrupted(
                recovery(f"{path}: directory creation could not be verified: {error}")
            )
        created_directories.add(path)
        state = (
            "directory was created"
            if stat.S_ISDIR(metadata.st_mode)
            and not stat.S_ISLNK(metadata.st_mode)
            else "path changed during directory creation"
        )
        raise ClaudeInterrupted(recovery(f"{path}: {state}"))
    except Exception as error:
        if real_kind(path, stat.S_ISDIR):
            created_directories.add(path)
            return
        raise OperationalError(
            f"could not create Claude Code container {path}: {error}"
        ) from error
    created_directories.add(path)


def open_scope(paths, stack, *, create=None):
    """Open the scope directories, optionally creating missing containers."""
    validate_scope_containers(paths)
    claude, skills, registrations = paths
    if not lexists(claude):
        if create is None:
            return ScopeState(skills, registrations, None, None)
        create(claude, claude.mkdir)
    claude_fd = stack.enter_context(open_directory(claude))
    descriptors = []
    for path in (skills, registrations):
        name = path.name
        if create is not None:
            try:
                metadata = os.stat(name, dir_fd=claude_fd, follow_symlinks=False)
            except FileNotFoundError:
                create(path, lambda name=name: os.mkdir(name, dir_fd=claude_fd))
            except OSError as error:
                raise OperationalError(
                    f"could not inspect Claude Code container {path}: {error}"
                ) from error
            else:
                if not stat.S_ISDIR(metadata.st_mode):
                    _container_error(path)
        try:
            descriptor = os.open(name, DIRECTORY_FLAGS, dir_fd=claude_fd)
        except OSError as error:
            if create is not None or not isinstance(error, FileNotFoundError):
                raise OperationalError(
                    f"could not open Claude Code container {path}: {error}"
                ) from error
            descriptor = None
        if descriptor is not None:
            stack.callback(os.close, descriptor)
        descriptors.append(descriptor)
    return ScopeState(skills, registrations, *descriptors)


def open_project_owners(paths, stack, *, strict=False, ownership_name=None):
    """Find ownership markers, allowing unrelated worktree container shapes."""
    claude, _skills, registrations = paths
    directory = registrations / PROJECT_OWNERS
    for path in (claude, registrations, directory):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return directory, None
        except OSError as error:
            raise OperationalError(
                f"could not inspect Claude Code project ownership at {path}: {error}"
            ) from error
        if not stat.S_ISDIR(mode):
            if strict and path == directory:
                _container_error(path)
            if ownership_name is not None and stat.S_ISLNK(mode):
                # Detect displaced ownership before discarding clone state.
                # Opening or mutating the symlinked container remains unsafe.
                try:
                    (directory / ownership_name).lstat()
                except (FileNotFoundError, NotADirectoryError):
                    pass
                except OSError as error:
                    raise OperationalError(
                        f"could not inspect Claude Code project ownership at {directory}: {error}"
                    ) from error
                else:
                    _container_error(path)
            return directory, None
    return directory, stack.enter_context(open_directory(directory))


def source_inventory(source_fd, source_path):
    inventory = set()
    try:
        names = sorted(os.listdir(source_fd))
    except OSError as error:
        raise OperationalError(
            f"could not inspect Claude Code skill source {source_path}: {error}"
        ) from error
    for name in names:
        try:
            metadata = os.stat(
                name, dir_fd=source_fd, follow_symlinks=False
            )
        except OSError as error:
            raise OperationalError(
                f"could not inspect Claude Code skill source {source_path / name}: {error}"
            ) from error
        if stat.S_ISLNK(metadata.st_mode):
            raise OperationalError(
                f"Claude Code skill source must not be a symlink: {source_path / name}"
            )
        if stat.S_ISDIR(metadata.st_mode):
            inventory.add(name)
    return inventory


def open_source(root, name, stack):
    source_path = validate_set(root, name) / "skills"
    source_fd = stack.enter_context(open_directory(source_path))
    return source_path, source_fd, source_inventory(source_fd, source_path)


def _entry_missing(directory_fd, name):
    try:
        os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _recovery_message(root, name, scope, action, paths, detail):
    _claude, skills, registrations = paths
    source = root / "skillsets" / name / "skills"
    option = scope_option(scope)
    return (
        f"Claude Code {action} for {name!r} is incomplete ({detail}). "
        f"Registration: {registrations / name}; source: {source}; "
        f"projection: {skills}. Rerun `skillset claude {action} {name}{option}` "
        f"to recover"
    )


def create_link(directory_fd, name, targets, path, recovery):
    if canonical_link_at(directory_fd, name, targets):
        return
    if not _entry_missing(directory_fd, name):
        raise OperationalError(f"Claude Code entry already exists: {path}")
    try:
        os.symlink(targets[0], name, dir_fd=directory_fd)
    except KeyboardInterrupt:
        state = "link was created" if canonical_link_at(
            directory_fd, name, targets
        ) else "link was not created"
        raise ClaudeInterrupted(recovery(f"{path}: {state}"))
    except Exception as error:
        if canonical_link_at(directory_fd, name, targets):
            return
        raise OperationalError(
            f"could not create Claude Code link {path}: {error}"
        ) from error


def unlink_link(directory_fd, name, path, targets, recovery):
    if not canonical_link_at(directory_fd, name, targets):
        if _entry_missing(directory_fd, name):
            return
        raise OperationalError(
            f"refused to remove changed Claude Code entry: {path}"
        )
    try:
        os.unlink(name, dir_fd=directory_fd)
    except KeyboardInterrupt:
        state = "link was removed" if _entry_missing(
            directory_fd, name
        ) else "link remains"
        raise ClaudeInterrupted(recovery(f"{path}: {state}"))
    except Exception as error:
        if _entry_missing(directory_fd, name):
            return
        raise OperationalError(
            f"could not remove Claude Code link {path}: {error}"
        ) from error


def preflight_registration(directory_fd, path, targets):
    if directory_fd is not None and not _entry_missing(directory_fd, path.name):
        if not canonical_link_at(directory_fd, path.name, targets):
            raise OperationalError(
                f"Claude Code skillset registration already exists: {path}"
            )


def preflight_projection(
    source_inventory_value,
    skills_fd,
    skills_path,
    registrations_fd,
    registration_path,
    targets,
    *,
    replacements=None,
):
    preflight_registration(registrations_fd, registration_path, targets)
    if skills_fd is None:
        return
    for skill_name in source_inventory_value:
        projected_targets = skill_targets(targets, skill_name)
        if canonical_link_at(skills_fd, skill_name, projected_targets):
            continue
        if replacements and skill_name in replacements and owned_link_at(
            skills_fd, skill_name, replacements[skill_name]
        ):
            continue
        if not _entry_missing(skills_fd, skill_name):
            raise OperationalError(
                f"Claude Code skill entry already exists: {skills_path / skill_name}"
            )


def cross_scope_collision(
    source_inventory_value,
    targets,
    other_skills_fd,
    other_skills_path,
    *,
    scope_label="local",
):
    if other_skills_fd is None:
        return None
    for skill_name in source_inventory_value:
        projected_targets = skill_targets(targets, skill_name)
        if canonical_link_at(other_skills_fd, skill_name, projected_targets):
            continue
        if not _entry_missing(other_skills_fd, skill_name):
            return (
                f"Claude Code skill name {skill_name!r} conflicts across "
                f"global and {scope_label} scopes at "
                f"{other_skills_path / skill_name}"
            )
    return None


def projection_entry_names(skills_fd, target):
    if skills_fd is None:
        return []
    try:
        return os.listdir(skills_fd)
    except OSError as error:
        raise OperationalError(
            f"could not inspect Claude Code projection for {target}: {error}"
        ) from error


def owned_names(skills_fd, registered_targets):
    return sorted(
        name
        for name in projection_entry_names(skills_fd, registered_targets[0])
        if owned_link_at(skills_fd, name, registered_targets)
    )


def verify_enabled(inventory, scope_state, registration_path, targets):
    if scope_state.registrations_fd is None or not canonical_link_at(
        scope_state.registrations_fd, registration_path.name, targets
    ):
        return f"registration is missing or noncanonical: {registration_path}"
    if scope_state.skills_fd is None:
        return f"projection directory is missing: {scope_state.skills_path}"
    for skill_name in inventory:
        if not canonical_link_at(
            scope_state.skills_fd,
            skill_name,
            skill_targets(targets, skill_name),
        ):
            return (
                "projected skill is missing or colliding: "
                f"{scope_state.skills_path / skill_name}"
            )
    stale = set(owned_names(scope_state.skills_fd, targets)) - inventory
    if stale:
        return (
            "stale projected skill remains: "
            f"{scope_state.skills_path / sorted(stale)[0]}"
        )
    return None


def enable(root, name, scope):
    if scope == "project":
        from . import project

        return project.enable(root, name, Path.cwd(), harness=project.CLAUDE)
    return _enable(root, name, scope)


def _enable(root, name, scope, *, worktree=None, replacements=None):
    validate_name(name)
    if scope != "project":
        validate_layout(root)
    targets = projection_targets(root, name)
    global_paths = scope_paths(root, "global")
    local_paths = scope_paths(root, "local", worktree=worktree)
    paths = global_paths if scope == "global" else local_paths
    recovery = partial(_recovery_message, root, name, scope, "enable", paths)
    registration_written = False
    created_directories = set()
    with ExitStack() as stack:
        source_path, source_fd, inventory = open_source(root, name, stack)
        validate_projection_root(source_path, scope, paths)
        if not same_scope_directory(global_paths, local_paths):
            other_paths = local_paths if scope == "global" else global_paths
            other_state = open_scope(other_paths, stack)
            problem = cross_scope_collision(
                inventory,
                targets,
                other_state.skills_fd,
                other_state.skills_path,
                scope_label="project" if scope == "project" else "local",
            )
            if problem is not None:
                raise OperationalError(problem)
        initial_state = open_scope(paths, stack)
        registration_path = initial_state.registrations_path / name
        preflight_projection(
            inventory,
            initial_state.skills_fd,
            initial_state.skills_path,
            initial_state.registrations_fd,
            registration_path,
            targets,
            replacements=replacements,
        )
        was_registered = (
            initial_state.registrations_fd is not None
            and canonical_link_at(
                initial_state.registrations_fd, name, targets
            )
        )
        if scope == "local" and not was_registered:
            owners, owners_fd = open_project_owners(paths, stack, ownership_name=name)
        scope_state = initial_state
        create_directory = partial(
            create_scope_directory, recovery=recovery, created_directories=created_directories,
        )
        try:
            scope_state = open_scope(paths, stack, create=create_directory)
            if scope == "project":
                owners = scope_state.registrations_path / PROJECT_OWNERS
                if not lexists(owners):
                    create_directory(owners, owners.mkdir)
                owners_fd = stack.enter_context(open_directory(owners))
                create_link(owners_fd, name, targets, owners / name, recovery)
                registration_written = True
            elif scope == "local" and not was_registered:
                # An interrupted project operation can leave an owner without
                # a registration. Clear it before creating a local registration.
                if owners_fd is not None and canonical_link_at(owners_fd, name, targets):
                    unlink_link(owners_fd, name, owners / name, targets, recovery)
            create_link(
                scope_state.registrations_fd,
                name,
                targets,
                registration_path,
                recovery,
            )
            registration_written |= not was_registered
            for skill_name in inventory:
                skill_path = scope_state.skills_path / skill_name
                if replacements and skill_name in replacements:
                    old_targets = replacements[skill_name]
                    if owned_link_at(scope_state.skills_fd, skill_name, old_targets):
                        unlink_link(
                            scope_state.skills_fd,
                            skill_name,
                            skill_path,
                            skill_targets(old_targets, skill_name),
                            recovery,
                        )
                create_link(
                    scope_state.skills_fd,
                    skill_name,
                    skill_targets(targets, skill_name),
                    skill_path,
                    recovery,
                )
            for stale_name in (
                set(owned_names(scope_state.skills_fd, targets))
                - set(inventory)
            ):
                stale_path = scope_state.skills_path / stale_name
                unlink_link(
                    scope_state.skills_fd,
                    stale_name,
                    stale_path,
                    skill_targets(targets, stale_name),
                    recovery,
                )
            problem = verify_enabled(
                source_inventory(source_fd, source_path),
                scope_state,
                registration_path,
                targets,
            )
            if problem is not None:
                raise OperationalError(problem)
        except ClaudeInterrupted:
            raise
        except (KeyboardInterrupt, OperationalError) as error:
            if (
                was_registered
                or registration_written
                or created_directories
                or (
                    scope_state.registrations_fd is not None
                    and canonical_link_at(
                        scope_state.registrations_fd, name, targets
                    )
                )
            ):
                if isinstance(error, KeyboardInterrupt):
                    raise ClaudeInterrupted(recovery(
                        "scope or registration changed and projection may be incomplete"
                    ))
                raise OperationalError(recovery(error)) from error
            raise


def disable(root, name, scope):
    if scope == "project":
        from . import project

        return project.disable(root, name, Path.cwd(), harness=project.CLAUDE)
    return _disable(root, name, scope, scope_paths(root, scope))


def _removal_registration_present(state, name, targets):
    descriptor = state.registrations_fd
    if descriptor is None or _entry_missing(descriptor, name):
        return False
    if not canonical_link_at(descriptor, name, targets):
        raise OperationalError(
            f"skillset is not Claude Code-enabled: {name!r}: "
            f"{state.registrations_path / name}"
        )
    return True


def _project_storage_targets(root, name):
    """Check available storage metadata without opening the configured source."""
    targets = projection_targets(root, name)
    managed = root / "skillsets"
    if len(targets) == 1:
        if not real_kind(managed, stat.S_ISDIR):
            raise OperationalError(
                f"cannot verify legacy Claude Code targets without storage config: {root / CONFIG_NAME}"
            )
        return targets
    try:
        link = os.readlink(managed)
    except FileNotFoundError:
        return targets
    except OSError as error:
        raise OperationalError(f"could not read configured skillsets link {managed}: {error}") from error
    configured = Path(targets[1]).parent.parent
    if link != str(configured):
        raise OperationalError(f"configured skillsets link {managed} disagrees with {root / CONFIG_NAME}")
    return targets


def _project_removal_plan(root, name, paths, stack):
    owners, owners_fd = open_project_owners(
        paths, stack, strict=True, ownership_name=name,
    )
    if owners_fd is None or _entry_missing(owners_fd, name):
        return None
    state = open_scope(paths, stack)
    try:
        targets = _project_storage_targets(root, name)
    except OperationalError:
        # A bad storage config matters only if a link needs legacy recognition.
        targets = (managed_projection_target(root, name),)
        if not canonical_link_at(owners_fd, name, targets):
            raise
        if (
            state.registrations_fd is not None
            and not _entry_missing(state.registrations_fd, name)
            and not canonical_link_at(state.registrations_fd, name, targets)
        ):
            raise
        for skill in projection_entry_names(state.skills_fd, targets[0]):
            target = link_target_at(state.skills_fd, skill)
            if (
                target is not None
                and os.path.isabs(target)
                and Path(target).parts[-3:] == (name, "skills", skill)
                and not canonical_target(target, skill_targets(targets, skill))
            ):
                raise
    preflight_registration(owners_fd, owners / name, targets)
    registered = _removal_registration_present(state, name, targets)
    skills = owned_names(state.skills_fd, targets)
    if not registered and skills:
        _missing_project_registration(state, name, targets)
    return partial(_apply_project_removal, root, name, paths, targets, tuple(skills))


def _missing_project_registration(state, name, targets):
    registration = state.registrations_path / name
    raise OperationalError(
        f"Claude Code project registration is missing at {registration} "
        f"while matching skill links remain. Restore the registration link to {targets[0]} "
        f"or remove those links, then retry `skillset claude disable {name} --project`."
    )


def _apply_project_removal(root, name, paths, targets, skills):
    try:
        _disable(root, name, "project", paths, targets=targets, skills=skills)
    except OperationalError as error:
        return (str(error),)
    return ()


def _disable(root, name, scope, paths, *, targets=None, skills=None):
    validate_name(name)
    recovery = partial(_recovery_message, root, name, scope, "disable", paths)
    with ExitStack() as stack:
        owns_project = False
        if scope != "project":
            validate_layout(root)
            targets = projection_targets(root, name)
        if scope != "global":
            owners, owners_fd = open_project_owners(
                paths, stack, strict=scope == "project", ownership_name=name,
            )
            if scope == "project":
                preflight_registration(owners_fd, owners / name, targets)
            owns_project = owners_fd is not None and canonical_link_at(owners_fd, name, targets)
            if scope == "project" and not owns_project:
                return

        scope_state = open_scope(paths, stack)
        registration_path = scope_state.registrations_path / name
        registered = _removal_registration_present(scope_state, name, targets)
        if scope == "project" and not registered and skills:
            _missing_project_registration(scope_state, name, targets)
        try:
            # Project ownership can remain after an interrupted registration removal.
            owns_links = registered or scope != "project"
            if skills is None:
                skills = owned_names(scope_state.skills_fd, targets)
            elif scope_state.skills_fd is None:
                skills = ()
            for skill_name in skills:
                skill_path = scope_state.skills_path / skill_name
                unlink_link(
                    scope_state.skills_fd,
                    skill_name,
                    skill_path,
                    skill_targets(targets, skill_name),
                    recovery,
                )
            registrations = [(scope_state.registrations_fd, registration_path)]
            if owns_project:
                registrations.append((owners_fd, owners / name))
            for descriptor, path in registrations:
                if descriptor is None:
                    continue
                unlink_link(descriptor, name, path, targets, recovery)
                if not _entry_missing(descriptor, name):
                    raise OperationalError(f"managed entry remains: {path}")
            remaining = owned_names(scope_state.skills_fd, targets) if owns_links else ()
            if remaining:
                raise OperationalError(
                    f"managed entry remains: {scope_state.skills_path / remaining[0]}"
                )
        except ClaudeInterrupted:
            raise
        except KeyboardInterrupt:
            raise ClaudeInterrupted(recovery("registration and projection may be incomplete"))
        except OperationalError as error:
            raise OperationalError(recovery(error)) from error


def _project_scope_available(root, worktree, *, removing=False):
    if not same_directory(root.parent, worktree):
        return True
    if removing:
        # A previously registered clone can be cleaned up while preserving
        # entries in the shared directory, where project ownership is unknown.
        return False
    raise OperationalError(
        f"Claude Code project scope overlaps global scope at {worktree / '.claude'}"
    )


def plan_disable(root, name, worktrees):
    plans = []
    for worktree in worktrees:
        if _project_scope_available(root, worktree, removing=True):
            paths = scope_paths(root, "project", worktree=worktree)
            with ExitStack() as stack:
                plan = _project_removal_plan(root, name, paths, stack)
            if plan is not None:
                plans.append(plan)
    return plans


def _project_inventory(root, name, paths):
    with ExitStack() as stack:
        source_path, _source_fd, inventory = open_source(root, name, stack)
        validate_projection_root(source_path, "project", paths)
        return inventory


def _preflight_project_additions(root, worktree, names, *, adopt=None, source_errors=None):
    _project_scope_available(root, worktree)
    paths = scope_paths(root, "project", worktree=worktree)
    with ExitStack() as stack:
        state = open_scope(paths, stack)
        global_state = open_scope(scope_paths(root, "global"), stack)
        owners, owners_fd = open_project_owners(paths, stack, strict=True)
        inventories = {}
        collection_targets = {}
        selected = []
        seen = {}
        for name in names:
            targets = projection_targets(root, name)
            independent = (
                name != adopt
                and state.registrations_fd is not None
                and canonical_link_at(state.registrations_fd, name, targets)
                and (owners_fd is None or _entry_missing(owners_fd, name))
            )
            # Explicit enable must leave a selection that can also project in a
            # future worktree. Checkout only checks what this worktree will install.
            if independent and adopt is None:
                continue
            try:
                inventory = _project_inventory(root, name, paths)
            except OperationalError as error:
                if source_errors is None:
                    raise
                source_errors.append(str(error))
                continue
            inventories[name] = inventory
            collection_targets[name] = targets
            if not independent:
                preflight_registration(owners_fd, owners / name, targets)
                selected.append(name)

        for name, inventory in inventories.items():
            for skill in sorted(inventory):
                if skill in seen:
                    raise OperationalError(
                        f"Claude Code skill name {skill!r} conflicts between project "
                        f"skillsets {seen[skill]!r} and {name!r}"
                    )
                seen[skill] = name
            problem = cross_scope_collision(
                inventory,
                collection_targets[name],
                global_state.skills_fd,
                global_state.skills_path,
                scope_label="project",
            )
            if problem is not None:
                raise OperationalError(problem)

        # A registered collection can release a basename it no longer supplies.
        replacements = {}
        if state.skills_fd is not None and state.registrations_fd is not None:
            for name in selected:
                targets = collection_targets[name]
                if canonical_link_at(state.registrations_fd, name, targets):
                    for skill in owned_names(state.skills_fd, targets):
                        if skill in seen and skill not in inventories[name]:
                            replacements[skill] = targets

        for name in selected:
            preflight_projection(
                inventories[name], state.skills_fd, state.skills_path, state.registrations_fd,
                state.registrations_path / name, collection_targets[name],
                replacements=replacements,
            )
        return tuple(selected), replacements


def plan_enable(root, requested, names, worktrees):
    plans = []
    for worktree in worktrees:
        selected, replacements = _preflight_project_additions(root, worktree, names, adopt=requested)
        plans.append(partial(_apply_project_additions, root, selected, worktree, replacements))
    return plans


def _apply_project_additions(root, names, worktree, replacements):
    _project_scope_available(root, worktree)
    errors = []
    for name in names:
        try:
            _enable(root, name, "project", worktree=worktree, replacements=replacements)
        except OperationalError as error:
            errors.append(str(error))
    return tuple(errors)


def checkout_at(root, names, worktree):
    """Skip unavailable sets and check the flat projection before writing links."""
    errors = []
    try:
        project_names, replacements = _preflight_project_additions(
            root, worktree, names, source_errors=errors,
        )
    except OperationalError as error:
        errors.append(str(error))
    else:
        errors.extend(_apply_project_additions(root, project_names, worktree, replacements))
    return tuple(errors)


def project_installed_at(root, name, worktree):
    if same_directory(root.parent, worktree):
        return False
    paths = scope_paths(root, "project", worktree=worktree)
    with ExitStack() as stack:
        _owners, owners_fd = open_project_owners(paths, stack)
        targets = projection_targets(root, name)
        if owners_fd is None or not canonical_link_at(owners_fd, name, targets):
            return False
        state = open_scope(paths, stack)
        return state.registrations_fd is not None and canonical_link_at(
            state.registrations_fd, name, targets
        )


def project_errors_at(root, names, worktree):
    errors = []
    try:
        _preflight_project_additions(root, worktree, names)
    except OperationalError as error:
        errors.append(str(error))
    try:
        _validate_project_against_global(root, worktree, names)
    except OperationalError as error:
        if str(error) not in errors:
            errors.append(str(error))
    paths = scope_paths(root, "project", worktree=worktree)
    with ExitStack() as stack:
        state = open_scope(paths, stack)
        owners, owners_fd = open_project_owners(paths, stack)
        for name in names:
            try:
                with ExitStack() as source_stack:
                    _source_path, _source_fd, inventory = open_source(root, name, source_stack)
                    targets = projection_targets(root, name)
                    problem = verify_enabled(inventory, state, state.registrations_path / name, targets)
                    if problem is None and (
                        owners_fd is None or not canonical_link_at(owners_fd, name, targets)
                    ):
                        problem = f"project ownership is missing or noncanonical: {owners / name}"
            except OperationalError as error:
                problem = str(error)
            if problem is not None:
                errors.append(f"incomplete Claude Code project projection for {name!r}: {problem}")
    return tuple(errors)


def synchronized_names(root, scope, *, project_names=()):
    paths = scope_paths(root, scope)
    with ExitStack() as stack:
        scope_state = open_scope(paths, stack)
        if scope_state.registrations_fd is None:
            return []
        owners_fd = None
        if project_names:
            _owners, owners_fd = open_project_owners(paths, stack)
        names = []
        label = "global" if scope == "global" else "local"
        try:
            registration_names = sorted(
                os.listdir(scope_state.registrations_fd)
            )
        except OSError as error:
            raise OperationalError(
                f"could not inspect Claude Code registrations in {label} "
                f"scope at {scope_state.registrations_path}: {error}"
            ) from error
        for name in registration_names:
            if not NAME_PATTERN.fullmatch(name):
                continue
            targets = projection_targets(root, name)
            if name in project_names and owners_fd is not None and canonical_link_at(
                owners_fd, name, targets
            ):
                continue
            registration_path = scope_state.registrations_path / name
            if not canonical_link_at(
                scope_state.registrations_fd, name, targets
            ):
                raise OperationalError(
                    f"noncanonical Claude Code registration in {label} scope: "
                    f"{registration_path}; repair it manually or run "
                    f"`skillset claude disable {name}{scope_option(scope)}` "
                    "after restoring the canonical link"
                )
            with ExitStack() as source_stack:
                try:
                    _source_path, _source_fd, inventory = open_source(
                        root, name, source_stack
                    )
                except OperationalError as error:
                    raise OperationalError(
                        f"invalid Claude Code registration in {label} scope: "
                        f"{registration_path}: {error}; restore the source or "
                        f"run `skillset claude disable {name}{scope_option(scope)}`"
                    ) from error
                problem = verify_enabled(inventory, scope_state, registration_path, targets)
            if problem is not None:
                raise OperationalError(
                    f"incomplete Claude Code projection in {label} scope for "
                    f"{name!r}: {problem}; rerun "
                    f"`skillset claude enable {name}{scope_option(scope)}` "
                    f"or `skillset claude disable {name}{scope_option(scope)}`"
                )
            names.append(name)
        return names


def validate_names_against_other_scope(root, scope, names):
    if not names:
        return
    global_paths = scope_paths(root, "global")
    local_paths = scope_paths(root, "local")
    if same_scope_directory(global_paths, local_paths):
        return
    other_paths = local_paths if scope == "global" else global_paths
    with ExitStack() as stack:
        other_state = open_scope(other_paths, stack)
        if other_state.skills_fd is None:
            return
        for name in names:
            with ExitStack() as source_stack:
                _source_path, _source_fd, inventory = open_source(
                    root, name, source_stack
                )
                problem = cross_scope_collision(
                    inventory,
                    projection_targets(root, name),
                    other_state.skills_fd,
                    other_state.skills_path,
                )
                if problem is not None:
                    raise OperationalError(problem)


def _validate_project_against_global(root, worktree, names):
    if not names or same_directory(root.parent, worktree):
        return
    paths = scope_paths(root, "project", worktree=worktree)
    with ExitStack() as stack:
        global_state = open_scope(scope_paths(root, "global"), stack)
        if global_state.skills_fd is None:
            return
        project_state = open_scope(paths, stack)
        _owners, owners_fd = open_project_owners(paths, stack)
        for name in sorted(names):
            targets = projection_targets(root, name)
            registered = (
                project_state.registrations_fd is not None
                and canonical_link_at(project_state.registrations_fd, name, targets)
            )
            owned = owners_fd is not None and canonical_link_at(owners_fd, name, targets)
            if not (registered or owned):
                continue
            problem = cross_scope_collision(
                owned_names(project_state.skills_fd, targets),
                targets,
                global_state.skills_fd,
                global_state.skills_path,
                scope_label="project",
            )
            if problem is not None:
                raise OperationalError(problem)


def list_enabled(root, verbose, scope, *, advisory_lock_available=True):
    if scope == "project":
        from . import project

        inspection = project.inspect(root, Path.cwd(), full=True, harness=project.CLAUDE)
        if inspection.sources:
            list_project_sources(inspection.sources, verbose)
        return inspection.errors
    try:
        validate_layout(root)
        if scope == "all" and not advisory_lock_available:
            raise OperationalError(f"advisory lock is unavailable: {root / '.skillset.lock'}")
    except OperationalError as error:
        if scope != "all":
            raise
        from . import project

        inspection = project.inspect(root, Path.cwd(), harness=project.CLAUDE)
        if inspection.sources:
            list_project_sources(inspection.sources, verbose, scoped=True)
        return (str(error), *inspection.errors)
    if scope == "all":
        from . import project

        cwd = Path.cwd()
        inspection = project.inspect(root, cwd, harness=project.CLAUDE)
        project_names = {source.name for source in inspection.sources}
        global_names = synchronized_names(root, "global")
        local_names = (
            []
            if same_scope_directory(scope_paths(root, "global"), scope_paths(root, "local"))
            else synchronized_names(
                root, "local",
                project_names=project_names if cwd == inspection.current_root else (),
            )
        )
        _validate_project_against_global(
            root, inspection.current_root,
            project_names,
        )
        validate_names_against_other_scope(root, "global", global_names)
        validate_names_against_other_scope(root, "local", local_names)
        list_scoped_sets(
            root,
            (
                ("g", global_names),
                ("p", project_names),
                ("l", local_names),
            ),
            verbose,
            sources=inspection.sources,
        )
        return inspection.errors
    names = synchronized_names(root, scope)
    validate_names_against_other_scope(root, scope, names)
    return list_named_sets(
        root,
        names,
        verbose,
        mark_active=False,
    )


def global_registration_blocker(root, name):
    claude, _skills, registrations = scope_paths(root, "global")
    try:
        claude_metadata = claude.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return GlobalRegistrationBlocker(claude, False)
    if stat.S_ISLNK(claude_metadata.st_mode) or not stat.S_ISDIR(
        claude_metadata.st_mode
    ):
        return GlobalRegistrationBlocker(claude, False)
    try:
        registrations_metadata = registrations.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return GlobalRegistrationBlocker(claude, False)
    if stat.S_ISLNK(registrations_metadata.st_mode) or not stat.S_ISDIR(
        registrations_metadata.st_mode
    ):
        return GlobalRegistrationBlocker(registrations, False)
    registration = registrations / name
    try:
        registration_metadata = registration.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return GlobalRegistrationBlocker(registrations, False)
    if not stat.S_ISLNK(registration_metadata.st_mode):
        return GlobalRegistrationBlocker(registration, False)
    try:
        target = os.readlink(registration)
    except FileNotFoundError:
        return None
    except OSError:
        return GlobalRegistrationBlocker(registration, False)
    return GlobalRegistrationBlocker(
        registration,
        canonical_target(target, projection_targets(root, name)),
    )
