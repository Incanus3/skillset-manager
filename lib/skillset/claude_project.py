"""Plan and inspect clone-wide Claude Code projections across Git worktrees."""

import os
import stat
from contextlib import ExitStack
from functools import partial
from pathlib import Path

from . import claude
from .errors import OperationalError
from .layout import CONFIG_NAME, real_kind
from .projection import (
    canonical_target,
    entry_missing,
    managed_projection_target,
    projection_entry_names,
    skill_targets,
)


def _project_storage_targets(root, name):
    """Check available storage metadata without opening the configured source."""
    targets = claude.projection_targets(root, name)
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
        raise OperationalError(
            f"could not read configured skillsets link {managed}: {error}"
        ) from error
    configured = Path(targets[1]).parent.parent
    if link != str(configured):
        raise OperationalError(
            f"configured skillsets link {managed} disagrees with {root / CONFIG_NAME}"
        )
    return targets


def _project_removal_plan(root, name, paths, stack):
    owners, owners_fd = claude.open_project_owners(
        paths,
        stack,
        strict=True,
        ownership_name=name,
    )
    if owners_fd is None or entry_missing(owners_fd, name):
        return None
    state = claude.open_scope(paths, stack)
    try:
        targets = _project_storage_targets(root, name)
    except OperationalError:
        # A bad storage config matters only if a link needs legacy recognition.
        targets = (managed_projection_target(root, name),)
        if not claude.canonical_link_at(owners_fd, name, targets):
            raise
        if (
            state.registrations_fd is not None
            and not entry_missing(state.registrations_fd, name)
            and not claude.canonical_link_at(state.registrations_fd, name, targets)
        ):
            raise
        for skill in projection_entry_names(
            state.skills_fd, targets[0], harness="Claude Code"
        ):
            target = claude.link_target_at(state.skills_fd, skill)
            if (
                target is not None
                and os.path.isabs(target)
                and Path(target).parts[-3:] == (name, "skills", skill)
                and not canonical_target(target, skill_targets(targets, skill))
            ):
                raise
    claude.preflight_registration(owners_fd, owners / name, targets)
    registered = claude._removal_registration_present(state, name, targets)
    skills = claude.owned_names(state.skills_fd, targets)
    if not registered and skills:
        claude._missing_project_registration(state, name, targets)
    return partial(_apply_project_removal, root, name, paths, targets, tuple(skills))


def _apply_project_removal(root, name, paths, targets, skills):
    try:
        claude._disable(root, name, "project", paths, targets=targets, skills=skills)
    except OperationalError as error:
        return (str(error),)
    return ()


def _project_scope_available(root, worktree, *, removing=False):
    if not claude.same_directory(root.parent, worktree):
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
            paths = claude.scope_paths(root, "project", worktree=worktree)
            with ExitStack() as stack:
                plan = _project_removal_plan(root, name, paths, stack)
            if plan is not None:
                plans.append(plan)
    return plans


def _project_inventory(root, name, paths):
    with ExitStack() as stack:
        source_path, _source_fd, inventory = claude.open_source(root, name, stack)
        claude.validate_projection_root(source_path, "project", paths)
        return inventory


def _preflight_project_additions(
    root, worktree, names, *, adopt=None, source_errors=None
):
    _project_scope_available(root, worktree)
    paths = claude.scope_paths(root, "project", worktree=worktree)
    with ExitStack() as stack:
        state = claude.open_scope(paths, stack)
        global_state = claude.open_scope(claude.scope_paths(root, "global"), stack)
        owners, owners_fd = claude.open_project_owners(paths, stack, strict=True)
        inventories = {}
        collection_targets = {}
        selected = []
        for name in names:
            targets = claude.projection_targets(root, name)
            independent = (
                name != adopt
                and state.registrations_fd is not None
                and claude.canonical_link_at(state.registrations_fd, name, targets)
                and (owners_fd is None or entry_missing(owners_fd, name))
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
                claude.preflight_registration(owners_fd, owners / name, targets)
                selected.append(name)

        seen = _check_project_skill_collisions(
            inventories, collection_targets, global_state
        )

        replacements = _replaceable_project_links(
            state, selected, inventories, collection_targets, seen
        )

        for name in selected:
            claude.preflight_projection(
                inventories[name],
                state.skills_fd,
                state.skills_path,
                state.registrations_fd,
                state.registrations_path / name,
                collection_targets[name],
                replacements=replacements,
            )
        return tuple(selected), replacements


def _replaceable_project_links(state, selected, inventories, collection_targets, seen):
    # A registered collection can release a basename it no longer supplies.
    replacements = {}
    if state.skills_fd is not None and state.registrations_fd is not None:
        for name in selected:
            targets = collection_targets[name]
            if claude.canonical_link_at(state.registrations_fd, name, targets):
                for skill in claude.owned_names(state.skills_fd, targets):
                    if skill in seen and skill not in inventories[name]:
                        replacements[skill] = targets
    return replacements


def _check_project_skill_collisions(inventories, collection_targets, global_state):
    seen = {}
    for name, inventory in inventories.items():
        for skill in sorted(inventory):
            if skill in seen:
                raise OperationalError(
                    f"Claude Code skill name {skill!r} conflicts between project "
                    f"skillsets {seen[skill]!r} and {name!r}"
                )
            seen[skill] = name
        problem = claude.cross_scope_collision(
            inventory,
            collection_targets[name],
            global_state.skills_fd,
            global_state.skills_path,
            scope_label="project",
        )
        if problem is not None:
            raise OperationalError(problem)
    return seen


def plan_enable(root, requested, names, worktrees):
    plans = []
    for worktree in worktrees:
        selected, replacements = _preflight_project_additions(
            root, worktree, names, adopt=requested
        )
        plans.append(
            partial(_apply_project_additions, root, selected, worktree, replacements)
        )
    return plans


def _apply_project_additions(root, names, worktree, replacements):
    _project_scope_available(root, worktree)
    errors = []
    for name in names:
        try:
            claude._enable(
                root, name, "project", worktree=worktree, replacements=replacements
            )
        except OperationalError as error:
            errors.append(str(error))
    return tuple(errors)


def checkout_at(root, names, worktree):
    """Skip unavailable sets and check the flat projection before writing links."""
    errors = []
    try:
        project_names, replacements = _preflight_project_additions(
            root,
            worktree,
            names,
            source_errors=errors,
        )
    except OperationalError as error:
        errors.append(str(error))
    else:
        errors.extend(
            _apply_project_additions(root, project_names, worktree, replacements)
        )
    return tuple(errors)


def project_installed_at(root, name, worktree):
    if claude.same_directory(root.parent, worktree):
        return False
    paths = claude.scope_paths(root, "project", worktree=worktree)
    with ExitStack() as stack:
        _owners, owners_fd = claude.open_project_owners(paths, stack)
        targets = claude.projection_targets(root, name)
        if owners_fd is None or not claude.canonical_link_at(owners_fd, name, targets):
            return False
        state = claude.open_scope(paths, stack)
        return state.registrations_fd is not None and claude.canonical_link_at(
            state.registrations_fd, name, targets
        )


def project_errors_at(root, names, worktree):
    errors = []
    try:
        _preflight_project_additions(root, worktree, names)
    except OperationalError as error:
        errors.append(str(error))
    try:
        claude._validate_project_against_global(root, worktree, names)
    except OperationalError as error:
        if str(error) not in errors:
            errors.append(str(error))
    paths = claude.scope_paths(root, "project", worktree=worktree)
    with ExitStack() as stack:
        state = claude.open_scope(paths, stack)
        owners, owners_fd = claude.open_project_owners(paths, stack)
        for name in names:
            try:
                with ExitStack() as source_stack:
                    _source_path, _source_fd, inventory = claude.open_source(
                        root, name, source_stack
                    )
                    targets = claude.projection_targets(root, name)
                    problem = claude.verify_enabled(
                        inventory, state, state.registrations_path / name, targets
                    )
                    if problem is None and (
                        owners_fd is None
                        or not claude.canonical_link_at(owners_fd, name, targets)
                    ):
                        problem = f"project ownership is missing or noncanonical: {owners / name}"
            except OperationalError as error:
                problem = str(error)
            if problem is not None:
                errors.append(
                    f"incomplete Claude Code project projection for {name!r}: {problem}"
                )
    return tuple(errors)
