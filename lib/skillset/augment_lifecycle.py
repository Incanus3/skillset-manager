"""Check Auggie registrations and projections before renaming or removing a skillset."""

import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .augment import (
    DIRECTORY_FLAGS,
    expected_target,
    owned_names,
    scope_paths,
    validate_scope_containers,
)
from .errors import OperationalError
from .layout import lexists, real_kind
from .projection import canonical_target


@dataclass(frozen=True)
class GlobalRegistrationBlocker:
    path: Path
    enabled: bool
    incomplete_projection: bool = False


def _orphaned_projection_blocker(augment_fd, skills, target):
    try:
        skills_metadata = os.stat("skills", dir_fd=augment_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        return GlobalRegistrationBlocker(skills, False)
    if stat.S_ISLNK(skills_metadata.st_mode) or not stat.S_ISDIR(
        skills_metadata.st_mode
    ):
        return GlobalRegistrationBlocker(skills, False)
    try:
        skills_fd = os.open("skills", DIRECTORY_FLAGS, dir_fd=augment_fd)
    except OSError:
        return GlobalRegistrationBlocker(skills, False)
    try:
        try:
            names = owned_names(skills_fd, target)
        except OperationalError:
            return GlobalRegistrationBlocker(skills, False)
    finally:
        os.close(skills_fd)
    if not names:
        return None
    return GlobalRegistrationBlocker(
        skills / names[0], False, incomplete_projection=True
    )


def _inspected_link_target_at(directory_fd, name):
    try:
        accepted = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        return False
    if not stat.S_ISLNK(accepted.st_mode):
        return False
    try:
        target = os.readlink(name, dir_fd=directory_fd)
    except OSError:
        return False
    return target


def _lifecycle_container_blocker_path(root, scope):
    augment, skills, registrations = scope_paths(root, scope)
    if not lexists(augment) or not real_kind(augment, stat.S_ISDIR):
        return augment
    for directory in (skills, registrations):
        if lexists(directory) and not real_kind(directory, stat.S_ISDIR):
            return directory
    return augment


def global_registration_blocker(root, name):
    try:
        augment, skills, registrations = validate_scope_containers(root, "global")
    except OperationalError:
        return GlobalRegistrationBlocker(
            _lifecycle_container_blocker_path(root, "global"), False
        )
    target = expected_target(root, name)
    try:
        augment_fd = os.open(augment, DIRECTORY_FLAGS)
    except FileNotFoundError:
        return None
    except OSError:
        return GlobalRegistrationBlocker(augment, False)
    with ExitStack() as stack:
        stack.callback(os.close, augment_fd)
        return _inspect_global_registration(
            augment,
            augment_fd,
            skills,
            registrations,
            name,
            target,
            stack,
        )


def _inspect_global_registration(
    augment, augment_fd, skills, registrations, name, target, stack
):
    try:
        registrations_metadata = os.stat(
            ".skillsets", dir_fd=augment_fd, follow_symlinks=False
        )
    except FileNotFoundError:
        return _orphaned_projection_blocker(augment_fd, skills, target)
    except OSError:
        return GlobalRegistrationBlocker(augment, False)
    if not stat.S_ISDIR(registrations_metadata.st_mode):
        return GlobalRegistrationBlocker(registrations, False)
    try:
        registrations_fd = os.open(".skillsets", DIRECTORY_FLAGS, dir_fd=augment_fd)
    except FileNotFoundError:
        return _orphaned_projection_blocker(augment_fd, skills, target)
    except OSError:
        return GlobalRegistrationBlocker(augment, False)
    stack.callback(os.close, registrations_fd)
    registration = registrations / name
    inspected_target = _inspected_link_target_at(registrations_fd, name)
    if inspected_target is None:
        return _orphaned_projection_blocker(augment_fd, skills, target)
    if inspected_target is False:
        return GlobalRegistrationBlocker(registration, False)
    return GlobalRegistrationBlocker(
        registration, canonical_target(inspected_target, (target,))
    )
