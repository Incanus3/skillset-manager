"""Inspect and list Claude Code skillsets across scopes."""

from contextlib import ExitStack
from pathlib import Path

from . import claude, projection
from .errors import OperationalError
from .layout import validate_layout
from .metadata import list_named_sets, list_project_sources, list_scoped_sets


def synchronized_names(root, scope, *, project_names=()):
    paths = claude.scope_paths(root, scope)
    with ExitStack() as stack:
        scope_state = claude.open_scope(paths, stack)
        if scope_state.registrations_fd is None:
            return []
        owners_fd = None
        if project_names:
            _owners, owners_fd = claude.open_project_owners(paths, stack)
        names = []
        label = "global" if scope == "global" else "local"
        for name in projection.registration_names(
            scope_state, label, harness="Claude Code"
        ):
            targets = claude.projection_targets(root, name)
            if (
                name in project_names
                and owners_fd is not None
                and claude.canonical_link_at(owners_fd, name, targets)
            ):
                continue
            _verify_synchronized_registration(
                root, name, scope, label, scope_state, targets
            )
            names.append(name)
        return names


def _verify_synchronized_registration(root, name, scope, label, scope_state, targets):
    registration_path = scope_state.registrations_path / name
    if not claude.canonical_link_at(scope_state.registrations_fd, name, targets):
        raise OperationalError(
            f"noncanonical Claude Code registration in {label} scope: "
            f"{registration_path}; repair it manually or run "
            f"`skillset claude disable {name}{claude.scope_option(scope)}` "
            "after restoring the canonical link"
        )
    with ExitStack() as source_stack:
        try:
            _source_path, _source_fd, inventory = claude.open_source(
                root, name, source_stack
            )
        except OperationalError as error:
            raise OperationalError(
                f"invalid Claude Code registration in {label} scope: "
                f"{registration_path}: {error}; restore the source or "
                f"run `skillset claude disable {name}{claude.scope_option(scope)}`"
            ) from error
        problem = claude.verify_enabled(
            inventory, scope_state, registration_path, targets
        )
    if problem is not None:
        raise OperationalError(
            f"incomplete Claude Code projection in {label} scope for "
            f"{name!r}: {problem}; rerun "
            f"`skillset claude enable {name}{claude.scope_option(scope)}` "
            f"or `skillset claude disable {name}{claude.scope_option(scope)}`"
        )


def validate_names_against_other_scope(root, scope, names):
    if not names:
        return
    global_paths = claude.scope_paths(root, "global")
    local_paths = claude.scope_paths(root, "local")
    if claude.same_scope_directory(global_paths, local_paths):
        return
    other_paths = local_paths if scope == "global" else global_paths
    with ExitStack() as stack:
        other_state = claude.open_scope(other_paths, stack)
        projection.validate_scope_collisions(
            root,
            names,
            other_state,
            flags=claude.DIRECTORY_FLAGS,
            harness="Claude Code",
            targets_for=claude.projection_targets,
        )


def list_enabled(root, verbose, scope, *, advisory_lock_available=True):
    if scope == "project":
        from . import project

        inspection = project.inspect(
            root, Path.cwd(), full=True, harness=project.CLAUDE
        )
        if inspection.sources:
            list_project_sources(inspection.sources, verbose)
        return inspection.errors
    try:
        validate_layout(root)
        if scope == "all" and not advisory_lock_available:
            raise OperationalError(
                f"advisory lock is unavailable: {root / '.skillset.lock'}"
            )
    except OperationalError as error:
        if scope != "all":
            raise
        from . import project

        inspection = project.inspect(root, Path.cwd(), harness=project.CLAUDE)
        if inspection.sources:
            list_project_sources(inspection.sources, verbose, scoped=True)
        return (str(error), *inspection.errors)
    if scope == "all":
        return _list_combined_scopes(root, verbose)
    names = synchronized_names(root, scope)
    validate_names_against_other_scope(root, scope, names)
    return list_named_sets(
        root,
        names,
        verbose,
        mark_active=False,
    )


def _list_combined_scopes(root, verbose):
    from . import project

    cwd = Path.cwd()
    inspection = project.inspect(root, cwd, harness=project.CLAUDE)
    project_names = {source.name for source in inspection.sources}
    global_names = synchronized_names(root, "global")
    local_names = (
        []
        if claude.same_scope_directory(
            claude.scope_paths(root, "global"), claude.scope_paths(root, "local")
        )
        else synchronized_names(
            root,
            "local",
            project_names=project_names if cwd == inspection.current_root else (),
        )
    )
    claude._validate_project_against_global(
        root,
        inspection.current_root,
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
