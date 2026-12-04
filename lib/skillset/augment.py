"""Manage flattened skillset projections discovered by Auggie."""

import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from . import projection
from .errors import OperationalError, ProjectionInterrupted
from .layout import (
    lexists,
    real_kind,
    set_path,
    validate_layout,
    validate_name,
)
from .projection import entry_missing as _entry_missing

DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY


same_directory = partial(projection.same_directory, harness="Auggie")
source_inventory = partial(projection.source_inventory, harness="Auggie")
open_directory = partial(projection.open_directory, flags=DIRECTORY_FLAGS)
open_source = partial(projection.open_source, flags=DIRECTORY_FLAGS, harness="Auggie")


def expected_target(root, name):
    try:
        return os.fspath((set_path(root, name) / "skills").resolve(strict=False))
    except (OSError, RuntimeError) as error:
        raise OperationalError(
            f"could not resolve Auggie skillset target for {name!r}: {error}"
        ) from error


def scope_paths(root, scope):
    augment = projection.scope_directory(root, scope) / ".augment"
    return augment, augment / "skills", augment / ".skillsets"


def scope_option(scope):
    return "" if scope == "global" else " --local"


def opposite_scope(scope):
    return "local" if scope == "global" else "global"


def validate_projection_root(source_path, scope):
    if scope == "local":
        projection.resolve_projection_root(
            source_path,
            Path.cwd() / ".augment",
            harness="Auggie",
            scope=scope,
        )


def canonical_link_at(directory_fd, name, target):
    return projection.canonical_link_at(directory_fd, name, (target,), harness="Auggie")


def owned_link_at(directory_fd, name, target):
    return projection.owned_link_at(directory_fd, name, (target,), harness="Auggie")


def _container_error(path):
    raise OperationalError(f"Auggie container must be a real directory: {path}")


def validate_scope_containers(root, scope):
    augment, skills, registrations = scope_paths(root, scope)
    if not lexists(augment):
        return augment, skills, registrations
    if not real_kind(augment, stat.S_ISDIR):
        _container_error(augment)
    for directory in (skills, registrations):
        if lexists(directory) and not real_kind(directory, stat.S_ISDIR):
            _container_error(directory)
    return augment, skills, registrations


@dataclass(frozen=True)
class ScopeState:
    augment_path: Path
    skills_path: Path
    registrations_path: Path
    augment_fd: int | None
    skills_fd: int | None
    registrations_fd: int | None


def same_scope_directory(root):
    global_root, _global_skills, _global_registrations = validate_scope_containers(
        root, "global"
    )
    local_root, _local_skills, _local_registrations = validate_scope_containers(
        root, "local"
    )
    return same_directory(global_root, local_root)


def create_scope_directory(path, create, root, set_name, scope, created_directories):
    recovery = partial(_recovery_message, root, set_name, scope, "enable")
    projection.create_scope_directory(
        path, create, recovery, created_directories, harness="Auggie"
    )


def ensure_scope_directories(
    root,
    scope,
    stack,
    set_name,
    created_directories,
):
    augment, skills, registrations = validate_scope_containers(root, scope)
    if not lexists(augment):
        create_scope_directory(
            augment,
            augment.mkdir,
            root,
            set_name,
            scope,
            created_directories,
        )
    augment_fd = stack.enter_context(open_directory(augment))
    for name, path in (("skills", skills), (".skillsets", registrations)):
        descriptor = _ensure_scope_child(
            augment_fd, name, path, root, set_name, scope, created_directories
        )
        stack.callback(os.close, descriptor)
        if name == "skills":
            skills_fd = descriptor
        else:
            registrations_fd = descriptor
    return ScopeState(
        augment,
        skills,
        registrations,
        augment_fd,
        skills_fd,
        registrations_fd,
    )


def _ensure_scope_child(
    augment_fd, name, path, root, set_name, scope, created_directories
):
    try:
        metadata = os.stat(name, dir_fd=augment_fd, follow_symlinks=False)
    except FileNotFoundError:
        create_scope_directory(
            path,
            lambda name=name: os.mkdir(name, dir_fd=augment_fd),
            root,
            set_name,
            scope,
            created_directories,
        )
    except OSError as error:
        raise OperationalError(
            f"could not inspect Auggie container {path}: {error}"
        ) from error
    else:
        if not stat.S_ISDIR(metadata.st_mode):
            _container_error(path)
    try:
        descriptor = os.open(name, DIRECTORY_FLAGS, dir_fd=augment_fd)
    except OSError as error:
        raise OperationalError(
            f"could not open Auggie container {path}: {error}"
        ) from error
    return descriptor


def open_existing_scope(root, scope, stack):
    augment, skills, registrations = validate_scope_containers(root, scope)
    if not lexists(augment):
        return ScopeState(augment, skills, registrations, None, None, None)
    augment_fd = stack.enter_context(open_directory(augment))
    descriptors = []
    for name, path in (("skills", skills), (".skillsets", registrations)):
        try:
            descriptor = os.open(name, DIRECTORY_FLAGS, dir_fd=augment_fd)
        except FileNotFoundError:
            descriptor = None
        except OSError as error:
            raise OperationalError(
                f"could not open Auggie container {path}: {error}"
            ) from error
        if descriptor is not None:
            stack.callback(os.close, descriptor)
        descriptors.append(descriptor)
    return ScopeState(augment, skills, registrations, augment_fd, *descriptors)


def _recovery_message(root, name, scope, action, detail):
    _augment, skills, registrations = scope_paths(root, scope)
    source = set_path(root, name) / "skills"
    option = scope_option(scope)
    return (
        f"Auggie {action} for {name!r} is incomplete ({detail}). "
        f"Registration: {registrations / name}; source: {source}; "
        f"projection: {skills}. Rerun `skillset augment {action} {name}{option}` "
        f"to recover"
    )


def _interrupted(root, name, scope, action, detail):
    raise ProjectionInterrupted(_recovery_message(root, name, scope, action, detail))


def create_link(directory_fd, name, target, path, root, set_name, scope, action):
    recovery = partial(_recovery_message, root, set_name, scope, action)
    projection.create_link(
        directory_fd, name, (target,), path, recovery, harness="Auggie"
    )


def unlink_link(
    directory_fd,
    name,
    path,
    target,
    root,
    set_name,
    scope,
    action,
):
    if not canonical_link_at(directory_fd, name, target):
        if _entry_missing(directory_fd, name):
            return
        raise OperationalError(f"refused to remove changed Auggie entry: {path}")
    try:
        os.unlink(name, dir_fd=directory_fd)
    except KeyboardInterrupt:
        state = (
            "link was removed"
            if _entry_missing(directory_fd, name)
            else "link was not removed"
        )
        _interrupted(root, set_name, scope, action, f"{path}: {state}")
    except OSError as error:
        if _entry_missing(directory_fd, name):
            return
        raise OperationalError(
            f"could not remove Auggie link {path}: {error}"
        ) from error


def preflight_projection(
    inventory, skills_fd, skills_path, registrations_fd, registration_path, target
):
    projection.preflight_projection(
        inventory,
        skills_fd,
        skills_path,
        registrations_fd,
        registration_path,
        (target,),
        harness="Auggie",
    )


def cross_scope_collision(inventory, target, other_skills_fd, other_skills_path):
    return projection.cross_scope_collision(
        inventory,
        (target,),
        other_skills_fd,
        other_skills_path,
        harness="Auggie",
    )


def owned_names(skills_fd, target):
    return projection.owned_names(skills_fd, (target,), harness="Auggie")


def verify_enabled(source_fd, source_path, scope_state, registration_path, target):
    current = source_inventory(source_fd, source_path)
    return projection.verify_enabled(
        current, scope_state, registration_path, (target,), harness="Auggie"
    )


def enable(root, name, scope):
    validate_name(name)
    validate_layout(root)
    target = expected_target(root, name)
    registration_created = False
    created_directories = set()
    with ExitStack() as stack:
        source_path, source_fd, inventory = open_source(root, name, stack)
        validate_projection_root(source_path, scope)
        initial_state, was_registered = _preflight_enable(
            root, name, scope, target, inventory, stack
        )
        scope_state = initial_state
        try:
            scope_state = ensure_scope_directories(
                root,
                scope,
                stack,
                name,
                created_directories,
            )
            registration_path = _write_registration(
                root, name, scope, target, scope_state
            )
            registration_created = not was_registered
            _update_projection_links(root, name, scope, target, inventory, scope_state)
            problem = verify_enabled(
                source_fd,
                source_path,
                scope_state,
                registration_path,
                target,
            )
            if problem is not None:
                raise OperationalError(problem)
        except ProjectionInterrupted:
            raise
        except (KeyboardInterrupt, OperationalError) as error:
            if (
                was_registered
                or registration_created
                or created_directories
                or (
                    scope_state.registrations_fd is not None
                    and canonical_link_at(scope_state.registrations_fd, name, target)
                )
            ):
                _raise_enable_recovery(root, name, scope, error)
            raise


def _write_registration(root, name, scope, target, scope_state):
    registration_path = scope_state.registrations_path / name
    create_link(
        scope_state.registrations_fd,
        name,
        target,
        registration_path,
        root,
        name,
        scope,
        "enable",
    )
    return registration_path


def _raise_enable_recovery(root, name, scope, error):
    if isinstance(error, KeyboardInterrupt):
        _interrupted(
            root,
            name,
            scope,
            "enable",
            "scope or registration changed and projection may be incomplete",
        )
    raise OperationalError(
        _recovery_message(root, name, scope, "enable", error)
    ) from error


def _preflight_enable(root, name, scope, target, inventory, stack):
    if not same_scope_directory(root):
        other_state = open_existing_scope(root, opposite_scope(scope), stack)
        problem = cross_scope_collision(
            inventory,
            target,
            other_state.skills_fd,
            other_state.skills_path,
        )
        if problem is not None:
            raise OperationalError(problem)
    initial_state = open_existing_scope(root, scope, stack)
    registration_path = initial_state.registrations_path / name
    preflight_projection(
        inventory,
        initial_state.skills_fd,
        initial_state.skills_path,
        initial_state.registrations_fd,
        registration_path,
        target,
    )
    was_registered = initial_state.registrations_fd is not None and canonical_link_at(
        initial_state.registrations_fd, name, target
    )
    return initial_state, was_registered


def _update_projection_links(root, name, scope, target, inventory, scope_state):
    for skill_name in inventory:
        create_link(
            scope_state.skills_fd,
            skill_name,
            os.path.join(target, skill_name),
            scope_state.skills_path / skill_name,
            root,
            name,
            scope,
            "enable",
        )
    for stale_name in set(owned_names(scope_state.skills_fd, target)) - set(inventory):
        stale_path = scope_state.skills_path / stale_name
        unlink_link(
            scope_state.skills_fd,
            stale_name,
            stale_path,
            os.path.join(target, stale_name),
            root,
            name,
            scope,
            "enable",
        )


def disable(root, name, scope):
    validate_name(name)
    validate_layout(root)
    target = expected_target(root, name)
    with ExitStack() as stack:
        scope_state = open_existing_scope(root, scope, stack)
        registration_missing = scope_state.registrations_fd is None or _entry_missing(
            scope_state.registrations_fd, name
        )
        if not registration_missing and not canonical_link_at(
            scope_state.registrations_fd, name, target
        ):
            raise OperationalError(f"skillset is not Auggie-enabled: {name!r}")
        try:
            _remove_projection(root, name, scope, target, scope_state)
        except ProjectionInterrupted:
            raise
        except KeyboardInterrupt:
            _interrupted(
                root,
                name,
                scope,
                "disable",
                "registration and projection may be incomplete",
            )
        except OperationalError as error:
            raise OperationalError(
                _recovery_message(root, name, scope, "disable", error)
            ) from error


def _remove_projection(root, name, scope, target, scope_state):
    registration_path = scope_state.registrations_path / name
    for skill_name in owned_names(scope_state.skills_fd, target):
        skill_path = scope_state.skills_path / skill_name
        unlink_link(
            scope_state.skills_fd,
            skill_name,
            skill_path,
            os.path.join(target, skill_name),
            root,
            name,
            scope,
            "disable",
        )
    if scope_state.registrations_fd is not None:
        unlink_link(
            scope_state.registrations_fd,
            name,
            registration_path,
            target,
            root,
            name,
            scope,
            "disable",
        )
    remaining = owned_names(scope_state.skills_fd, target)
    registration_remains = (
        scope_state.registrations_fd is not None
        and not _entry_missing(scope_state.registrations_fd, name)
    )
    if remaining or registration_remains:
        path = (
            scope_state.skills_path / remaining[0] if remaining else registration_path
        )
        raise OperationalError(f"managed entry remains: {path}")
