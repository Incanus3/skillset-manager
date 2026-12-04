"""Manage flattened skillset projections discovered by Claude Code."""

import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from . import projection
from .errors import OperationalError, ProjectionInterrupted
from .layout import (
    configured_skillsets_path,
    lexists,
    validate_layout,
    validate_name,
)
from .projection import canonical_target, managed_projection_target, skill_targets
from .projection import entry_missing as _entry_missing

DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
PROJECT_OWNERS = ".project"


canonical_link_at = partial(projection.canonical_link_at, harness="Claude Code")
link_target_at = partial(projection.link_target_at, harness="Claude Code")
owned_link_at = partial(projection.owned_link_at, harness="Claude Code")
same_directory = partial(projection.same_directory, harness="Claude Code")
source_inventory = partial(projection.source_inventory, harness="Claude Code")
create_scope_directory = partial(
    projection.create_scope_directory, harness="Claude Code"
)
create_link = partial(projection.create_link, harness="Claude Code")
preflight_registration = partial(
    projection.preflight_registration, harness="Claude Code"
)
preflight_projection = partial(projection.preflight_projection, harness="Claude Code")
cross_scope_collision = partial(projection.cross_scope_collision, harness="Claude Code")
owned_names = partial(projection.owned_names, harness="Claude Code")
verify_enabled = partial(projection.verify_enabled, harness="Claude Code")
open_directory = partial(projection.open_directory, flags=DIRECTORY_FLAGS)
open_source = partial(
    projection.open_source, flags=DIRECTORY_FLAGS, harness="Claude Code"
)


@dataclass(frozen=True)
class GlobalRegistrationBlocker:
    path: Path
    enabled: bool


def projection_targets(root, name):
    """Return the managed target first, then the legacy configured target."""
    validate_name(name)
    managed = managed_projection_target(root, name)
    configured = configured_skillsets_path(root)
    if configured is None:
        return (managed,)
    return managed, str(configured / name / "skills")


def scope_paths(root, scope, *, worktree=None):
    claude = projection.scope_directory(root, scope, worktree) / ".claude"
    return claude, claude / "skills", claude / ".skillsets"


def scope_option(scope):
    return "" if scope == "global" else f" --{scope}"


def validate_projection_root(source_path, scope, paths):
    projection_root, skills, registrations = paths
    resolved_source, resolved_projection = projection.resolve_projection_root(
        source_path,
        projection_root,
        harness="Claude Code",
        scope=scope,
    )
    storage = resolved_source.parent.parent
    for path in (projection_root, skills, registrations):
        destination = resolved_projection / path.relative_to(projection_root)
        if destination == storage or storage in destination.parents:
            raise OperationalError(
                f"Claude Code {scope} projection must not write inside skillset storage: "
                f"{path} is inside {storage}"
            )


def _container_error(path):
    raise OperationalError(f"Claude Code container must be a real directory: {path}")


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


@dataclass(frozen=True)
class ScopeState:
    skills_path: Path
    registrations_path: Path
    skills_fd: int | None
    registrations_fd: int | None


def same_scope_directory(global_paths, local_paths):
    validate_scope_containers(global_paths)
    validate_scope_containers(local_paths)
    return same_directory(global_paths[0], local_paths[0])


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
        if create is not None:
            _ensure_scope_child(path, claude_fd, create)
        try:
            descriptor = os.open(path.name, DIRECTORY_FLAGS, dir_fd=claude_fd)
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


def _ensure_scope_child(path, parent_fd, create):
    name = path.name
    try:
        metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        create(path, lambda: os.mkdir(name, dir_fd=parent_fd))
        return
    except OSError as error:
        raise OperationalError(
            f"could not inspect Claude Code container {path}: {error}"
        ) from error
    if not stat.S_ISDIR(metadata.st_mode):
        _container_error(path)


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


def unlink_link(directory_fd, name, path, targets, recovery):
    if not canonical_link_at(directory_fd, name, targets):
        if _entry_missing(directory_fd, name):
            return
        raise OperationalError(f"refused to remove changed Claude Code entry: {path}")
    try:
        os.unlink(name, dir_fd=directory_fd)
    except KeyboardInterrupt as interrupt:
        state = (
            "link was removed" if _entry_missing(directory_fd, name) else "link remains"
        )
        raise ProjectionInterrupted(recovery(f"{path}: {state}")) from interrupt
    except Exception as error:
        if _entry_missing(directory_fd, name):
            return
        raise OperationalError(
            f"could not remove Claude Code link {path}: {error}"
        ) from error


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
    with ExitStack() as stack:
        source_path, source_fd, inventory = open_source(root, name, stack)
        validate_projection_root(source_path, scope, paths)
        _check_other_scope_collision(
            global_paths, local_paths, scope, inventory, targets, stack
        )
        scope_state, was_registered = _preflight_enable(
            paths, name, inventory, targets, stack, replacements
        )
        project_owners = None
        if scope == "local" and not was_registered:
            project_owners = open_project_owners(paths, stack, ownership_name=name)
        recovery = partial(_recovery_message, root, name, scope, "enable", paths)
        _apply_enable(
            paths,
            name,
            scope,
            targets,
            stack,
            source=(source_path, source_fd, inventory),
            registration=(scope_state, was_registered),
            project_owners=project_owners,
            replacements=replacements,
            recovery=recovery,
        )


def _apply_enable(
    paths,
    name,
    scope,
    targets,
    stack,
    *,
    source,
    registration,
    project_owners,
    replacements,
    recovery,
):
    source_path, source_fd, inventory = source
    scope_state, was_registered = registration
    registration_written = False
    created_directories = set()
    registration_path = scope_state.registrations_path / name
    create_directory = partial(
        create_scope_directory,
        recovery=recovery,
        created_directories=created_directories,
    )
    try:
        scope_state = open_scope(paths, stack, create=create_directory)
        if scope == "project":
            _write_project_owner(
                scope_state, stack, name, targets, create_directory, recovery
            )
            registration_written = True
        elif project_owners is not None:
            owners, owners_fd = project_owners
            _clear_orphaned_project_owner(owners, owners_fd, name, targets, recovery)
        create_link(
            scope_state.registrations_fd, name, targets, registration_path, recovery
        )
        registration_written |= not was_registered
        _update_projection_links(
            scope_state, inventory, targets, replacements, recovery
        )
        _verify_written_projection(
            source_fd, source_path, scope_state, registration_path, targets
        )
    except ProjectionInterrupted:
        raise
    except (KeyboardInterrupt, OperationalError) as error:
        if (
            was_registered
            or registration_written
            or created_directories
            or (
                scope_state.registrations_fd is not None
                and canonical_link_at(scope_state.registrations_fd, name, targets)
            )
        ):
            _raise_enable_recovery(recovery, error)
        raise


def _clear_orphaned_project_owner(owners, owners_fd, name, targets, recovery):
    # An interrupted project operation can leave an owner without a registration.
    if owners_fd is not None and canonical_link_at(owners_fd, name, targets):
        unlink_link(owners_fd, name, owners / name, targets, recovery)


def _verify_written_projection(
    source_fd, source_path, scope_state, registration_path, targets
):
    problem = verify_enabled(
        source_inventory(source_fd, source_path),
        scope_state,
        registration_path,
        targets,
    )
    if problem is not None:
        raise OperationalError(problem)


def _raise_enable_recovery(recovery, error):
    if isinstance(error, KeyboardInterrupt):
        raise ProjectionInterrupted(
            recovery("scope or registration changed and projection may be incomplete")
        )
    raise OperationalError(recovery(error)) from error


def _check_other_scope_collision(
    global_paths, local_paths, scope, inventory, targets, stack
):
    if same_scope_directory(global_paths, local_paths):
        return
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


def _preflight_enable(paths, name, inventory, targets, stack, replacements):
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
    was_registered = initial_state.registrations_fd is not None and canonical_link_at(
        initial_state.registrations_fd, name, targets
    )
    return initial_state, was_registered


def _write_project_owner(scope_state, stack, name, targets, create_directory, recovery):
    owners = scope_state.registrations_path / PROJECT_OWNERS
    if not lexists(owners):
        create_directory(owners, owners.mkdir)
    owners_fd = stack.enter_context(open_directory(owners))
    create_link(owners_fd, name, targets, owners / name, recovery)


def _update_projection_links(scope_state, inventory, targets, replacements, recovery):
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
    for stale_name in set(owned_names(scope_state.skills_fd, targets)) - set(inventory):
        stale_path = scope_state.skills_path / stale_name
        unlink_link(
            scope_state.skills_fd,
            stale_name,
            stale_path,
            skill_targets(targets, stale_name),
            recovery,
        )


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


def _missing_project_registration(state, name, targets):
    registration = state.registrations_path / name
    raise OperationalError(
        f"Claude Code project registration is missing at {registration} "
        f"while matching skill links remain. Restore the registration link to {targets[0]} "
        f"or remove those links, then retry `skillset claude disable {name} --project`."
    )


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
                paths,
                stack,
                strict=scope == "project",
                ownership_name=name,
            )
            if scope == "project":
                preflight_registration(owners_fd, owners / name, targets)
            owns_project = owners_fd is not None and canonical_link_at(
                owners_fd, name, targets
            )
            if scope == "project" and not owns_project:
                return

        scope_state = open_scope(paths, stack)
        registered = _removal_registration_present(scope_state, name, targets)
        if scope == "project" and not registered and skills:
            _missing_project_registration(scope_state, name, targets)
        try:
            # Project ownership can remain after an interrupted registration removal.
            _apply_disable(
                scope_state,
                name,
                targets,
                skills,
                recovery,
                owns_links=registered or scope != "project",
                project_owners=(owners, owners_fd) if owns_project else None,
            )
        except ProjectionInterrupted:
            raise
        except KeyboardInterrupt as interrupt:
            raise ProjectionInterrupted(
                recovery("registration and projection may be incomplete")
            ) from interrupt
        except OperationalError as error:
            raise OperationalError(recovery(error)) from error


def _apply_disable(
    scope_state, name, targets, skills, recovery, *, owns_links, project_owners
):
    if skills is None:
        skills = owned_names(scope_state.skills_fd, targets)
    elif scope_state.skills_fd is None:
        skills = ()
    _remove_skill_links(scope_state, skills, targets, recovery)
    registration_path = scope_state.registrations_path / name
    registrations = [(scope_state.registrations_fd, registration_path)]
    if project_owners is not None:
        owners, owners_fd = project_owners
        registrations.append((owners_fd, owners / name))
    _remove_registrations(registrations, name, targets, recovery)
    remaining = owned_names(scope_state.skills_fd, targets) if owns_links else ()
    if remaining:
        raise OperationalError(
            f"managed entry remains: {scope_state.skills_path / remaining[0]}"
        )


def _remove_registrations(registrations, name, targets, recovery):
    for descriptor, path in registrations:
        if descriptor is None:
            continue
        unlink_link(descriptor, name, path, targets, recovery)
        if not _entry_missing(descriptor, name):
            raise OperationalError(f"managed entry remains: {path}")


def _remove_skill_links(scope_state, skills, targets, recovery):
    for skill_name in skills:
        skill_path = scope_state.skills_path / skill_name
        unlink_link(
            scope_state.skills_fd,
            skill_name,
            skill_path,
            skill_targets(targets, skill_name),
            recovery,
        )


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
            owned = owners_fd is not None and canonical_link_at(
                owners_fd, name, targets
            )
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


def global_registration_blocker(root, name):
    claude, _skills, registrations = scope_paths(root, "global")
    for directory in (claude, registrations):
        try:
            mode = directory.lstat().st_mode
        except FileNotFoundError:
            return None
        except OSError:
            return GlobalRegistrationBlocker(directory, False)
        if not stat.S_ISDIR(mode):
            return GlobalRegistrationBlocker(directory, False)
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
