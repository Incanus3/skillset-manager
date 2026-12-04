"""Inspect and list Auggie skillsets across scopes."""

import stat
from contextlib import ExitStack

from . import augment, projection
from .errors import OperationalError
from .layout import NAME_PATTERN, lexists, real_kind, validate_layout
from .metadata import list_named_sets, list_scoped_sets


def same_list_scope_directory(root):
    global_root, _global_skills, _global_registrations = augment.scope_paths(
        root, "global"
    )
    local_root, _local_skills, _local_registrations = augment.scope_paths(root, "local")
    return augment.same_directory(global_root, local_root)


def registered_names(root, scope):
    augment_path, _skills, registrations = augment.scope_paths(root, scope)
    if not lexists(augment_path):
        return []
    if not real_kind(augment_path, stat.S_ISDIR):
        augment._container_error(augment_path)
    if not lexists(registrations):
        return []
    if not real_kind(registrations, stat.S_ISDIR):
        augment._container_error(registrations)
    label = "global" if scope == "global" else "local"
    try:
        entries = sorted(registrations.iterdir(), key=lambda path: path.name)
    except OSError as error:
        raise OperationalError(
            f"could not inspect Auggie registrations in {label} "
            f"scope at {registrations}: {error}"
        ) from error
    return [entry.name for entry in entries if NAME_PATTERN.fullmatch(entry.name)]


def synchronized_names(root, scope):
    if not registered_names(root, scope):
        return []
    with ExitStack() as stack:
        scope_state = augment.open_existing_scope(root, scope, stack)
        if scope_state.registrations_fd is None:
            return []
        names = []
        label = "global" if scope == "global" else "local"
        for name in projection.registration_names(scope_state, label, harness="Auggie"):
            target = augment.expected_target(root, name)
            _verify_synchronized_registration(
                root, name, scope, label, scope_state, target
            )
            names.append(name)
        return names


def _verify_synchronized_registration(root, name, scope, label, scope_state, target):
    registration_path = scope_state.registrations_path / name
    if not augment.canonical_link_at(scope_state.registrations_fd, name, target):
        raise OperationalError(
            f"noncanonical Auggie registration in {label} scope: "
            f"{registration_path}; repair it manually or run "
            f"`skillset augment disable {name}{augment.scope_option(scope)}` "
            "after restoring the canonical link"
        )
    with ExitStack() as source_stack:
        try:
            source_path, source_fd, _inventory = augment.open_source(
                root, name, source_stack
            )
        except OperationalError as error:
            raise OperationalError(
                f"invalid Auggie registration in {label} scope: "
                f"{registration_path}: {error}; restore the source or "
                f"run `skillset augment disable {name}{augment.scope_option(scope)}`"
            ) from error
        problem = augment.verify_enabled(
            source_fd,
            source_path,
            scope_state,
            registration_path,
            target,
        )
    if problem is not None:
        raise OperationalError(
            f"incomplete Auggie projection in {label} scope for "
            f"{name!r}: {problem}; rerun "
            f"`skillset augment enable {name}{augment.scope_option(scope)}` "
            f"or `skillset augment disable {name}{augment.scope_option(scope)}`"
        )


def validate_names_against_other_scope(root, scope, names):
    if not names:
        return
    if augment.same_scope_directory(root):
        return
    other_scope_name = augment.opposite_scope(scope)
    with ExitStack() as stack:
        other_state = augment.open_existing_scope(root, other_scope_name, stack)
        projection.validate_scope_collisions(
            root,
            names,
            other_state,
            flags=augment.DIRECTORY_FLAGS,
            harness="Auggie",
            targets_for=lambda root, name: (augment.expected_target(root, name),),
        )


def list_enabled(root, verbose, scope):
    validate_layout(root)
    if scope == "all":
        global_names = synchronized_names(root, "global")
        local_names = (
            [] if same_list_scope_directory(root) else synchronized_names(root, "local")
        )
        validate_names_against_other_scope(root, "global", global_names)
        validate_names_against_other_scope(root, "local", local_names)
        return list_scoped_sets(
            root,
            (
                ("g", global_names),
                ("l", local_names),
            ),
            verbose,
        )
    names = synchronized_names(root, scope)
    validate_names_against_other_scope(root, scope, names)
    return list_named_sets(
        root,
        names,
        verbose,
        mark_active=False,
    )
