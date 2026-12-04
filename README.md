# Named Agent Skillsets

`skillset` manages multiple named global agent skill collections under
`~/.agents/skillsets` and activates one collection through stable relative
symlinks. Collections can be upstream-managed or explicitly hand-managed. The
Linux-only CLI provides lifecycle, inspection, and diagnostic commands plus
managed delegation to the upstream `skills` CLI.

<p align="center">
  <img src="agents.png" alt="Pixel-art agent in front of blue terminal code" width="320">
</p>

## Requirements and PATH

The CLI requires Linux and Python 3 and uses only the Python standard library.
Add its directory to your shell startup file using the syntax for your shell, then start a new shell:

```sh
# Bash and Zsh
export PATH="$HOME/.agents/bin:$PATH"
```

```fish
# Fish
fish_add_path "$HOME/.agents/bin"
```

## Use an alternate home directory

`skillset` stores its managed data under `$HOME/.agents`. To operate on a
different home directory for a single command, override `HOME` for that command:

```sh
HOME=/path/to/alternate-home skillset list
```

This reads the managed layout from `/path/to/alternate-home/.agents`. The
alternate home directory must already exist. The override also applies to any
upstream `skills` command delegated through `skillset skills`.

## Store skillsets in another directory

By default, named collections live in the real `~/.agents/skillsets`
directory. To keep them in a repository or another durable location, create
that directory first and add a real `~/.agents/config.json`:

```json
{
  "version": 1,
  "skillsets_directory": "/home/alice/Repos/dotfiles/skills"
}
```

The path must be absolute and normalized, outside the managed `~/.agents` root,
and it must name an existing real directory rather than a symlink. The
configured directory contains the named set directories (`default/`, `work/`,
and so on), not one flat collection of skills. Configuration does not permit
symlinked sets, `skills/` directories, or individual skill directories.
Use a dedicated directory inside the Git repository, not the repository root;
otherwise repository metadata such as `.git` is treated as a named skillset and
makes the configured layout invalid.

On a fresh installation, write the config before initialization:

```sh
mkdir -p /home/alice/Repos/dotfiles/skills
skillset init default
```

Initialization creates the exact absolute
`~/.agents/skillsets -> /home/alice/Repos/dotfiles/skills` link and creates the
initial named set in the configured directory. Other valid named sets may
already be present, but the initial name must be unused. Runtime aliases and
locks remain under `~/.agents`.

Before migration, close any `skillset` or delegated upstream command that is
currently using the installation. Move the real `~/.agents/skillsets`
directory to the desired destination, write `config.json`, and replace the old
location with the exact absolute symlink to that destination. One `~/.agents`
installation should own a configured directory; sharing it between
installations is unsupported. Then run:

```sh
skillset doctor
skillset list
skillset current
```

An alternate `HOME` continues to select both its own `.agents/config.json` and
its own runtime state.

## Shell completions

Load completions for the current shell session:

```sh
# Bash
source <(skillset completions bash)

# Zsh
source <(skillset completions zsh)

# Fish
skillset completions fish | source
```

For persistent completion, redirect the generated script to a file in your shell's normal completion directory and
restart the shell. The destination depends on the shell and distribution. For Zsh, use an underscore-prefixed filename
such as `_skillset` in a directory on `fpath`; `compinit` will discover and autoload it.

Script generation does not require an initialized or healthy managed layout. Command and option completion is always
available after loading the script; existing skillset-name completion calls `skillset list` and therefore requires a
healthy managed layout at completion time. Arguments following `skillset skills` are left to the upstream CLI.

## Initialize the current installation

Choose a lowercase name for the current global collection:

```sh
skillset init default
```

This adopts existing real `~/.agents/skills` and
`~/.agents/.skill-lock.json` entries. Missing entries are created. Existing
symlinks or a partial managed layout are refused rather than guessed at.

## Create skillsets

Create an empty inactive set:

```sh
skillset create experiment
```

Create a hand-managed collection without upstream lock metadata:

```sh
skillset create --manual personal
```

Manual collections contain a real `skills/` directory and an empty
`.skillset-manual` marker, but never a local `.skill-lock.json`. Cloning a
collection preserves its mode. `--manual` and `--from` cannot be combined.

Or clone both the complete skills tree and lock metadata from another set:

```sh
skillset create experiment --from default
```

Create and activate an empty set in one command:

```sh
skillset create --use experiment
```

Clone and activate in one command:

```sh
skillset create --use --from default experiment
```

Options may appear before or after `NAME`. If creation succeeds but activation
fails before replacement, the new set remains and the previous set stays active;
inspect it and retry `skillset use NAME`.

Names use lowercase letters, digits, underscores, and hyphens, and must start
with a letter or digit.

## Activate a skillset

```sh
skillset use experiment
```

Activation retargets `~/.agents/active`. Managed collections keep the root lock
alias pointed at `active/.skill-lock.json`; a manual collection instead uses the
read-only shared empty-lock sentinel `~/.skillset-manual-empty-lock.json`.
Keeping this runtime-owned file outside the skillset repository prevents
version-control tools from trying to rewrite it during commits. `skillset use`
recreates it when needed; `skillset doctor --fix` can also restore a missing
sentinel after confirmation. An interrupted activation may leave a recovery
record for `skillset doctor --fix`.

## Install and maintain skills

After activating the intended set, run upstream commands through the wrapper:

```sh
skillset skills add SOURCE
skillset skills list
skillset skills remove SKILL
skillset skills update
```

While a manual collection is active, lock-aware upstream commands (`add`,
`list`, `remove`, and `update`, including their aliases) are refused before
`npx` starts. Maintain those skills by editing their files directly. Scope-free
upstream commands such as `find` and `use` remain available.

For `add`, `list`/`ls`, `remove`/`rm`, and `update`, the wrapper injects
`--global` unless exact `-g` or `--global` is already present before an option
terminator. It inserts the flag before `--`, or appends it when no terminator is
present. Exact `-p` and `--project` options are rejected for those commands
because managed skillsets contain global state; tokens after `--` remain
literals. Scope-free `find`, `use`, and upstream `init` commands, as well as an
invocation with no upstream arguments, pass through unchanged:

```sh
skillset skills find formatter
skillset skills use SKILL
```

Unknown upstream commands also pass through unchanged, but the wrapper warns
on stderr that global scope was not injected. It does not reinterpret other
upstream arguments or output. The delegated process inherits terminal streams,
signals, and exit status; only its copied environment has `XDG_STATE_HOME`
removed so lock metadata resolves through the active managed alias.

`skillset` uses advisory locks to reduce accidental overlap between its own
operations. This is best effort: do not run conflicting `skillset` or direct
upstream mutations at the same time. Managed inspection remains read-only, and
`skillset augment skills list` can inspect discovery roots without requiring a
managed layout. After initialization, prefer `skillset skills ...` for global
installation and maintenance.

## Inspect skillsets

List sets in sorted order. The active set is the only one prefixed with `* `:

```text
$ skillset list
* default
experiment
```

Hand-managed sets are annotated with `[m]` (yellow on a color-enabled TTY):

```text
$ skillset list
* default
personal [m]
```

Verbose output with either `-v` or `--verbose` uses an aligned inventory table.
Valid entries use declared skill names; malformed entries use their directory name
followed by `[invalid: REASON]`. A set with no inspectable entries shows `(no skills)`:

```text
$ skillset list --verbose
  SKILLSET   | SKILLS
  -----------|---------------------------------------------
* default    | alpha, broken [invalid: missing description]
  experiment | (no skills)
```

Print only the active name and its terminating newline for use in scripts:

```text
$ skillset current
default
```

Show the active set's direct skill directories, sorted by the displayed name:

```text
$ skillset show
SKILL            | DESCRIPTION
-----------------|-------------------------------
alpha            | First skill
broken-directory | [invalid: missing description]
```

`NAME` is optional for `skillset show [NAME]`: omitting it inspects the active
skillset, while an explicit name inspects that set whether it is active or
inactive. Non-empty sets use the headered, aligned `SKILL | DESCRIPTION` table
shown above. An empty set prints `No skills installed.` without table headers.
Manual sets first print `Manual skillset [m]: no upstream lock metadata.`.

When stdout is a TTY, `NO_COLOR` is absent, and `TERM` is not `dumb`, verbose
`list` and `show` make both header cells bold and valid skill names cyan. They
color `[invalid: missing description]` annotations yellow and every other invalid
annotation red, and dim every row's `|` delimiter and the complete separator.
Verbose `list` also makes the active marker and skillset name bold cyan and dims
`(no skills)`; `show` dims its empty-set message. All non-TTY output, including
pipes and redirects, is plain text; `NO_COLOR` and `TERM=dumb` also suppress ANSI
styling.

`show` reads UTF-8 `SKILL.md` files whose first line is exactly `---` and that
have a later exact `---` closing line. Before that close, top-level `name` and
`description` must each appear exactly once and be nonempty. The focused,
dependency-free reader supports plain scalars, YAML-style single quotes with
doubled apostrophes, JSON-compatible double-quoted escapes, and `|` or `>`
block markers with optional `+` or `-` chomping indicators (such as `>-`),
followed by indented block content. Plain and quoted values may
continue on indented physical lines, and trailing comments are ignored outside
quotes. It ignores extra keys and the body, and collapses whitespace in both
displayed values.

Malformed, non-UTF-8, or invalid decoded-Unicode candidates remain visible in
the `show` table as `<directory> | [invalid: <reason>]` and in verbose `list` as
`<directory> [invalid: <reason>]` inventory entries. Verbose `list` uses
`(no skills)` only when inspection finds no valid or invalid skill-directory
entries; ignored direct regular files do not prevent this state. Direct
skill-directory symlinks and `SKILL.md` symlinks are never followed. Declared
names and descriptions preserve ordinary printable Unicode, while terminal
controls, invisible format controls, and line/paragraph separators are rendered
as deterministic `\xNN`, `\uNNNN`, or `\UNNNNNNNN` escapes. Wrapper-created
table delimiters and line endings remain unchanged.

## Rename skillsets

Rename an inactive set without changing the active aliases:

```sh
skillset rename experiment trial
```

The active set can be renamed with the same command:

```sh
skillset rename default baseline
```

An active rename moves the complete set first and then atomically retargets
`~/.agents/active`; the stable root aliases remain unchanged. Rename refuses
any existing destination, including files and symlinks, without overwriting it.
If active retargeting fails before it commits, the directory rename is rolled
back. If rollback cannot restore a valid layout, the error names the old, new,
and active paths and identifies the remaining data location. Preserve that copy
and inspect the reported state before either moving the set back or retargeting
`active`; then run `skillset doctor`.

## Remove skillsets

Remove an inactive set with an interactive confirmation:

```text
$ skillset remove trial
Remove skillset 'trial'? [y/N] yes
```

Only `y` or `yes`, ignoring case and surrounding whitespace, confirms removal.
Use `--yes` for noninteractive operation:

```sh
skillset remove trial --yes
```

The active set is always refused, even with `--yes`. Activate another set with
`skillset use` before removing it.

## Use skillsets in Codex

Codex recursively discovers skills below `~/.codex/skills` and a project's
`.codex/skills` directory. Each enabled entry is an absolute link to a managed
skillset's `skills/` directory. The commands below never replace unrelated
Codex entries.

### Enable

Enable a skillset globally:

```sh
skillset codex enable personal
```

This creates `~/.codex/skills/personal` pointing to
`~/.agents/skillsets/personal/skills`. `enable` is idempotent for that exact
link and refuses to replace any other entry. It creates only missing real
`.codex` and `skills` directories.

Use `-l` or `--local` to manage a `.codex/skills` directory beneath the current
working directory instead, including outside Git or in a worktree subdirectory.
This scope uses the exact current directory; it does not find a repository root.
The target remains an absolute path derived from the current user's home directory:

```sh
skillset codex enable personal --local
```

`-g`/`--global` explicitly selects `~/.codex` and is the default for `enable`
and `disable`. Codex `enable`, `disable`, and `list` also support `--project`
(no short alias). The scope flags are mutually exclusive.

### Enable across a Git clone

Register a collection for every existing worktree of the enclosing clone,
including when invoked from a subdirectory:

```sh
skillset codex enable obra --project
skillset codex list
skillset codex list --project --verbose
skillset codex disable obra --project
```

Project enable creates ordinary `.codex/skills/obra` links at worktree roots
and installs a named Git `post-checkout` hook for future checkouts. Ordinary
`git worktree add` runs the hook before returning; ordinary Orca creation with
setup skipped uses that Git trigger too. A worktree created with `--no-checkout`
has no link until a later checkout or repeated project enable. Independent
clones remain independent, and submodules have their own registration. Locked
and detached worktrees are included; a linked worktree of a bare repository
is supported, while invocation in the bare directory itself is refused.

Project scope requires Git 2.54 or newer for native config-based hooks. The hook
environment must supply Git, Python 3 and `skillset` through `PATH`; standard
PATH precedence selects the installation. The invoking environment's `HOME`
determines collection targets. Registration binds neither an executable nor a
home directory; changing homes or sharing one clone between users is outside
the intended workflow. Explicit global/local scope retains its existing
dependencies. Claude Code has its own project scope described below.

The clone's shared Git directory contains `project-skillsets.json` (version 1
and a sorted names list) and local config keys `hook.skillset-project.command`
and `hook.skillset-project.event`. They are machine-local clone metadata,
not committed project configuration. Traditional hook files, other named hooks
and `core.hooksPath` remain under their existing owners. No persistent launcher,
global project index, watcher or Orca setup script is installed.

Generated absolute links are uncommitted runtime state. Skillset does not edit
ignore files. To hide only this generated entry, find the clone-local exclude
file and add an operator-owned rule such as `/.codex/skills/obra`:

```sh
git rev-parse --git-path info/exclude
```

Keep exclusions narrow so hand-authored skills remain visible. Enable accepts
pre-existing canonical links without recording their origin; project disable
removes every matching root link, including one enabled locally beforehand and
even a tracked canonical link. Do not commit these generated links. Unrelated
files, directories and different-target links are preserved during disable;
enable refuses collisions. Containers remain real directories and are retained.

Local disable removes the physical link without unregistering the collection;
a later branch checkout or repeated project enable recreates it. To keep a
local link after project disable, enable it locally again afterward.

### Project inspection and recovery

`skillset codex list --project --verbose` is read-only: it lists registered
names and checks sources, effective hook configuration and all worktree links.
Missing or invalid sources remain visible, with diagnostics on stderr and
exit 1. It does not repair links or registration. An unscoped list shows an
overview without checking every worktree or hook; use the project filter for
full health inspection.

Known errors such as collisions or missing worktrees are refused before
mutation. Ordinary later failures retain registration and completed changes;
repeat the command after fixing the reported cause. Repeat enable repairs
missing links and missing owned hook keys. Repeat disable finishes cleanup
and removes the name from registration last; when the last name is removed,
the registration file and owned hook keys are removed. Failed last-name disable
can leave registration with its hook absent; repeat disable to finish or enable
to restore it. With other names still registered, a checkout can recreate the
name until its failed disable is retried successfully. No rollback journal or
link-origin ledger is maintained.

Ordinary hook failures warn on stderr and return success to Git, so creation
can finish without skills. Another hook's failure still determines Git's
result. Repair missing executables, Python/Git dependencies or PATH/HOME,
then checkout again or repeat project enable. Restore or deliberately remove
conflicting reserved hook settings before retrying; externally changed commands
and inherited/worktree settings that disable the hook are diagnosed and never
overwritten. Malformed registration is refused unchanged; restore a valid
names-only file before retrying. Disable can clean canonical dangling links
even after their source is gone, without initializing a missing managed runtime.

Before renaming or removing a registered collection, disable it in every known
clone. Project registrations and local links are not globally indexed or added
to collection lifecycle blockers. An externally removed/renamed source remains
registered and is diagnosed; hooks skip that invalid source while reconciling
other valid names. Registration is never silently renamed or repaired.

`git worktree move` and clone relocation use current Git discovery and need no
skillset path update. `git worktree remove` removes links with its checkout;
Git may require cleaning untracked links first. A manually moved, missing or
inaccessible registered worktree refuses explicit reconciliation. Restore it or
use Git's `worktree repair`, `unlock`, `remove` or `prune` as appropriate before
retrying. Skillset never implicitly prunes or unlocks worktrees.

### Disable

Disable a canonical global link:

```sh
skillset codex disable personal
```

Use `--local` to disable the corresponding link in the exact current directory.
`disable` removes only the expected absolute target; it refuses a missing or
unrelated entry.

### List

List global links, enclosing clone registrations and exact-directory local links:

```text
$ skillset codex list
[g] always-on
[g] personal [m]
[p] obra
[p-] optional
[l] experiment
```

The groups appear in global, project, local order, with names sorted within each.
`[p]` means registered for the clone and installed at this worktree's root;
`[p-]` means registered but without a canonical link there. Project markers use
the worktree root even when listing from a subdirectory. `[l]` means a canonical
link in the exact current directory whose name is not project-registered.
Project rows suppress redundant local rows in the combined listing; explicit
`--local` still lists all canonical links in the current directory.
Global, project and local markers are cyan, orange and green on a color-enabled
terminal. There is no `*` marker. Invalid registered sources carry an invalid
annotation.

Local disable changes `[p]` to `[p-]` without changing registration. The link
stays absent until a branch checkout or repeated project enable recreates it.
An absent link alone does not make this overview fail; `--project` retains its
full health checks and reports missing links.

Use `-g`/`--global`, `-l`/`--local` or `--project` to inspect one scope; its
scope marker is omitted:

```sh
skillset codex list --global
skillset codex list --local
```

Add `-v` or `--verbose` to either the combined or filtered listing to show the
same skill inventory table used by `skillset list`:

```sh
skillset codex list --verbose
skillset codex list --local --verbose
```

Rename and removal refuse a globally Codex-enabled skillset; disable it first
so the link cannot become stale. Local links are intentionally not tracked
outside their project directory, so disable them before renaming or removing
their referenced skillset.

## Use skillsets in Claude Code

Claude Code discovers direct skill directories rather than collection
directories. `skillset claude` therefore creates one flat link per direct
skill and records the owning collection separately:

```text
~/.claude/
├── .skillsets/
│   └── personal -> ~/.agents/skillsets/personal/skills
└── skills/
    ├── feature-status -> ~/.agents/skillsets/personal/skills/feature-status
    └── handoff -> ~/.agents/skillsets/personal/skills/handoff
```

The targets are absolute paths through `~/.agents/skillsets` in every scope,
including when it points to configured external storage. Existing links with
exact targets under the configured directory remain recognized. Existing
unrelated entries beneath `.claude` are preserved. Enable refuses to place
projection entries inside skillset storage.

Enable a collection globally, beneath the exact current working directory, or
across a Git clone's worktrees.

```sh
skillset claude enable personal
skillset claude enable personal --local
skillset claude enable personal --project
```

Global scope is the default for `enable` and `disable`; an unscoped `list`
combines global, project, and exact-current-directory registrations.
`-g`/`--global`, `-l`/`--local`, and `--project` are mutually exclusive and work
with all three commands. Multiple collections can share a scope when their
direct skill-directory names are distinct. Global and local enable also
check each other's effective scope in the current directory. Enable refuses
a basename collision before changing registrations or links. Both scopes can
link to the same canonical target.

Rerun `enable` after adding or removing direct source skills. It adds missing
links, removes only stale links owned by that registration, and leaves
unrelated files, directories, and links intact. A partial operation retains
its registration as recovery intent: rerun the same `enable` to complete the
current projection, or run `disable` to remove its owned links.

Disable a registration at the scope where it was enabled.

```sh
skillset claude disable personal
skillset claude disable personal --local
skillset claude disable personal --project
```

The registration is removed last. The `.claude`, `.claude/skills`, and
`.claude/.skillsets` containers remain even when empty.

Use `list` to see enabled skillsets by scope.

```text
$ skillset claude list
[g] always-on
[g] personal [m]
[p] engineering
[l] obra
```

Use `--global`, `--local`, or `--project` to omit the scope label, and
`--verbose` to include the normal skill inventory. The listing covers
registrations managed by `skillset`. Claude Code gives a personal skill
precedence over a project skill with the same name. The global and local
filters report different-target collisions across their effective scopes. The
combined list checks global skills against the current worktree's project
projection, including when run from a subdirectory.

Global enable checks the exact current directory for scope collisions. If a
global skill is later enabled from elsewhere, use `claude list --local` in
the affected directory or `claude list --project` inside the affected clone
to find the collision. Disable one of the conflicting registrations to resolve
it.

Local registrations and links contain machine-specific home paths. Keep this
generated state out of version control without ignoring any hand-authored
`.claude/skills` content that the project intentionally commits. The command
does not edit `.gitignore`.

Claude Code may need a session restart when a top-level skills directory is
created after the session starts. Changes inside an already watched skill
directory are normally visible through the live link.

### Enable Claude Code skills across a Git clone

Project scope requires Git 2.54 or newer. Run the commands from any directory
inside a checkout.

```sh
skillset claude enable engineering --project
skillset claude list --project --verbose
skillset claude disable engineering --project
```

The clone records its selection in `claude-project-skillsets.json` in the
shared Git directory and installs the repository-local `skillset-claude-project`
named post-checkout hook. Enable reconciles flat `.claude/skills` links and
their `.claude/.skillsets` registrations at every existing worktree root. Git
runs the hook on branch checkouts and when adding a worktree with checkout.
The hook uses the `skillset` executable on `PATH` and reports projection
failures without failing the checkout. It skips unavailable or malformed
collections and checks the remaining collections together for collisions
before projecting them. Claude and Codex project selections are independent
of each other and of the active skillset.

Enable checks for conflicting skill basenames among the clone's selected
collections, in every worktree's existing projection, and in the global
Claude skills directory before it records the selection or changes any links.
Project enable can adopt a canonical local registration for the collection
named in the command. Other independently enabled collections keep their installed
links. Changes to their sources take effect when you enable them locally again.
When a skill moves between enabled collections, project reconciliation
retargets its owned link to the new collection.
Project enable records ownership when it creates or adopts a worktree
registration. Project disable removes those registrations and their links.
It preserves independently enabled local registrations and skips worktrees
where project enable could not create a projection. Checkout also leaves
independently enabled local registrations and their links intact. Use
`--project` to change the clone's selection. Disabling locally in a worktree
clears its projection until the next checkout or project enable.

A clone with `$HOME` as a worktree root shares `$HOME/.claude` with global
scope. Project enable refuses this overlap. If the clone was already
registered, project disable preserves the entries in `$HOME/.claude` and
cleans up the other worktrees.

`skillset claude list --project` is read-only. It shows registered collections
and reports problems with the sources, hook, or any worktree projection. The
combined list uses `[p]` for a project-owned canonical registration in the
current worktree and `[p-]` when that registration is missing, unowned,
noncanonical, or overlaps global scope. The collision check also covers
existing links from canonical registrations without an ownership marker.
Rerun project enable for that collection to adopt a registration created by
an earlier version without project ownership records.
After a partial operation, repeat the same project enable or disable to finish
reconciling the recorded selection. If project disable reports malformed
worktree ownership metadata or a missing registration with remaining links, repair
the metadata or remove the remaining links, then retry. Project disable can clean up
dangling managed links while skillset storage is unavailable. If the storage
config is missing, malformed, or disagrees with the managed storage symlink,
disable can still remove stable targets. Repair the config if disable reports
that it cannot identify a possible legacy target. Project metadata and
generated links are machine-local.

Rename and removal operations refuse globally registered Claude Code
skillsets, including malformed registration state that cannot safely be
classified. Disable every known local or project registration before renaming
or removing its source set.

## Use skillsets in Auggie

Auggie, like Claude Code, discovers direct skill directories. `skillset
augment` therefore projects a managed collection as flat, absolute links and
keeps its registration outside the public skills directory:

```text
~/.augment/
├── .skillsets/
│   └── personal -> ~/.agents/skillsets/personal/skills
└── skills/
    ├── feature-status -> ~/.agents/skillsets/personal/skills/feature-status
    └── handoff -> ~/.agents/skillsets/personal/skills/handoff
```

Enable or disable a managed collection globally, or in the exact current
directory with `--local`:

```sh
skillset augment enable personal
skillset augment enable personal --local
skillset augment disable personal
skillset augment disable personal --local
```

Global scope is the default for `enable` and `disable`; an unscoped
`skillset augment list` combines global and exact-current-directory managed
registrations. `-g`/`--global` and `-l`/`--local` are mutually exclusive for
all three commands. `--verbose` adds the usual managed-skill inventory.

`enable` never replaces unrelated entries. It rejects different-target direct
skill-name collisions between the effective global and local `.augment`
projections, while allowing the identical canonical target in both scopes.
Rerun `enable` after changing direct source skills to reconcile missing and
stale links; `disable` removes owned projected links before its registration.
If a normal operation is interrupted, rerun `enable` to reconcile the projection
or use `disable` to remove its owned links. Empty containers remain in place.

Global Auggie registrations, including malformed registration state, block
rename and removal of their source skillset. Local registrations are not
globally indexed, so disable every known local registration before renaming or
removing its source set. Local `.augment` links and registrations contain
machine-specific absolute paths: do **not** commit this generated state. The
command does not edit `.gitignore` or unrelated entries.

### Inspect effective Auggie discovery

`skillset augment skills list` is separate from `skillset augment list`: it is
a read-only view of effective individual skills, not the managed registration
ledger. It scans all six documented discovery roots in this precedence order and prints each
winning skill in a `SKILL | SOURCE | DIRECTORY` table. `SOURCE` uses concise,
unbracketed labels: user roots are `~/.augment`, `~/.claude`, or `~/.agents`;
workspace roots are `./.augment`, `./.claude`, or `./.agents`. `DIRECTORY` is
the resolved skill-directory path. Paths under the configured home directory
use `~`; paths outside it remain absolute:

| Order | Precedence root | Skill root |
| --- | --- | --- |
| 1 | `User/.augment` | `~/.augment/skills` |
| 2 | `Workspace/.augment` | `$PWD/.augment/skills` |
| 3 | `User/.claude` | `~/.claude/skills` |
| 4 | `Workspace/.claude` | `$PWD/.claude/skills` |
| 5 | `User/.agents` | `~/.agents/skills` |
| 6 | `Workspace/.agents` | `$PWD/.agents/skills` |

Only direct child directories containing `SKILL.md` are healthy candidates.
Dangling direct child symlinks remain visible as `[broken: missing target]`
rows rather than aborting discovery. The first candidate for a skill-directory
name wins; lower-precedence duplicates are omitted. Effective winners print
first in lexicographic concise source-label order, then in canonical resolved
skill-directory order. On eligible TTY output, headers are bold, dividers are
dim, healthy skill names and `~/...` sources are cyan, `./...` sources are
green, and broken rows are red. Captured output and TTY output with `NO_COLOR`
set or `TERM=dumb` remain plain.
`--verbose` instead retains its non-tabular diagnostic blocks: its first line
uses bracketed concise source labels, followed by unchanged resolved-directory
and `SKILL.md` detail lines. The command resolves all six roots before
`--global` or `--local` filters the winners, so a lower-precedence local skill
shadowed by a global one is not reported as effective.

The `.claude/skills` and `.agents/skills` roots are compatible, read-only
external inputs to this view. Auggie management never creates, validates,
modifies, registers, or removes entries there; a same-name compatible skill
does not block a managed `.augment` projection because documented precedence
selects the effective skill.

## Diagnose the managed layout

Run the read-only diagnostic command after initialization, when another command
reports an invalid layout, or before attempting manual recovery:

```sh
skillset doctor
```

`doctor` inspects the managed layout without creating it and reports all
discovered layout problems. A missing `.agents` root or managed lock is reported
alongside missing aliases, `active`, and `skillsets`. It checks all three
canonical aliases, the active target grammar and existence, direct skillset
directory names and shapes, stale use/create staging markers, readable
version-3 lockfiles, and each direct skill directory's `SKILL.md` metadata.

Every finding is written to stderr on one line. Structural, alias, lockfile,
metadata, symlink, and staging problems are `skillset: error:` findings. A lock
entry without a corresponding real direct skill directory, or an installed
directory absent from the lockfile, is a `skillset: warning:` finding. Direct
regular files under `skills` are not installed skill directories and are
otherwise ignored. Finding text uses the same visible escaping for controls and
line separators, so each finding remains one physical line. Errors are printed
before warnings. Any error produces exit status 1; warnings alone and a healthy
layout produce status 0. A healthy run may print nothing.

## Recovery

Operations refuse invalid layouts and stale staging paths without deleting
them. When an error names recovery paths:

1. Preserve the only remaining copy of every skill directory and lockfile.
2. Run `skillset doctor` and review every error and warning before changing
   anything.
3. Inspect the concrete original, staged, old, new, and active paths named by
   the failed operation.
4. Restore a missing original only from its staged counterpart, or move a set
   back/retarget `active` only after confirming which path contains the data.
5. Run `skillset doctor` again after manual recovery.

`doctor --fix` can repair a deliberately small set of lossless omissions after
an interactive confirmation. It may create a missing advisory lock and a
missing version-3 empty lockfile only when that skillset's `skills` directory is
empty. For a configured external directory with missing runtime aliases, it can
restore the configured `skillsets` link and asks which valid named skillset to
make active before recreating the canonical aliases. It does not overwrite
existing files. Each created entry is reported as `skillset: repaired:`. Resolve
every other finding manually after preserving the data it identifies.
