# Autopatch Fix Patterns

Common failure modes and how to fix them.

## Think about what the change is for

Do not treat a failure as "make the text match again". Every AlmaLinux change exists
for a reason, whether it is an action in `config.yaml` or a patch in `files/`. Before
you edit anything, work out:

1. **Why does this change exist?** Read its changelog line, its `replace` value, and the
   patch subject and body, then say its purpose in your own words.
2. **What did upstream change, and why?** Read the new spec, the new upstream patches
   and the import's changelog. A failing `find` or hunk is a symptom, so find the cause.
3. **What must the change be now to keep serving that purpose?** Sometimes it is the
   same edit in a new place. Sometimes it is nothing, because upstream now does it.
   Sometimes it is more than before, because upstream extended something the change
   mirrors and the change has to follow.
4. **Judge the result by the purpose, not by the checks.** A green `autopatch` or
   `rpmbuild -bp` only means the change applies. Ask what a user of the package would
   notice: a feature gone, a value back at the upstream default, a behaviour that
   silently changed.

If part of a change's purpose is lost, that is a regression. Doing something its
purpose does not cover is not your call either, e.g. new devices, features or options
nobody asked for: describe it and set `"success": false`. Between those two lies
judgement, and that judgement is your job. Explain your reasoning in `analysis`,
including what you were unsure about.

### Example: how this went wrong in qemu-kvm PR #5

`files/2001-Add-ppc64-support.patch` enables ppc64le, which RHEL does not ship. Part of
it defines `pseries-rhel*` machine types that mirror RHEL's versioned machine types on
x86_64, aarch64 and s390x. That part exists so guests on AlmaLinux ppc64le get the same
stable, migratable machine types that RHEL gives the other architectures.

A versioned machine type promises a fixed guest ABI. Only the newest one
(`DEFINE_*_MACHINE_AS_LATEST`) follows the QEMU defaults, and older ones pin them with
`hw_compat_rhel_*` arrays.

The QEMU 11.1 import added `-rhel10.4.0` types on the other architectures and pinned
their previous types with a new `hw_compat_rhel_10_3`. The first rebase of the patch
only made the hunks apply. It declined to touch the machine types, calling that "a new
feature, not a rebase". It looked at the text and not at the purpose.
`pseries-rhel10.0.0` stayed the floating latest and silently picked up the QEMU 11.1
defaults, from virtio-net offloads and migration settings to a default CPU moved from
power10 to power11. Its guest ABI changed and migration from older hosts broke, while
every check was green. The rebases to QEMU 10.0 and 10.1 had made the same mistake.

Three questions would have caught it:
- What does this part of the patch promise? Stable pseries types, matching RHEL's.
- What did the import change around it? New types, plus a new compat array for the old
  ones.
- Does the rebased patch still keep the promise? No: the old type now floats.

Following the purpose, the merged fix (`9b818a3`):
- added the pseries versions RHEL had added for the other architectures, and nothing
  else;
- made the newest one the latest;
- pinned the older types so they keep the ABI guests already run with.

Do not copy this fix as a recipe; other packages and other rebases need their own
answers. Copy the questions.

## ActionNotAppliedError in `replace`

The `find` string was not found in the spec file.

**Causes:**
- Upstream changed wording, added/removed whitespace, moved a block
- Upstream removed the line entirely

**Fix:**
1. Search the spec file for similar text using grep/diff
2. If the string changed slightly, update `find` to match the new version
3. If the string seems to have disappeared entirely, find out *why* before removing
   anything (see "Disappeared `find`: dropped vs. moved behind an indirection"). Remove
   an action only when the change it makes is genuinely no longer needed.
4. Preserve the *intent*, not just the text: the action exists to make some value reach
   the build (an env var, a macro, a file). After the fix that value must still reach the
   build at the authoritative point (see "Verify the effect survives").

## Disappeared `find`: dropped vs. moved behind an indirection

A missing `find` has two opposite causes. Removing the action is right for the first and
a silent regression for the second.

**(a) Genuinely dropped / absorbed upstream.** The behaviour the action added is now
unnecessary or already in the spec (e.g. the spec now ships the exact `%if %{race}`
wrappers the action used to insert). -> Remove the action; it is obsolete.

**(b) Re-expressed through an indirection.** The literal you matched was replaced by a
macro, variable, renamed key, or different literal, but the thing the action *controls*
is still there and still needs the AlmaLinux change. The failing `find` is only the
symptom. Example: `export GOAMD64=v3` became `export GOAMD64=%{goamd64}` -- the value now
comes from the `%global goamd64` macro. Deleting the action does NOT keep the old value;
the build silently reverts to upstream's default (x86_64_v2 support quietly lost, with no
error). -> Do NOT delete. Trace where the value is set now and re-target the action there.
For GOAMD64 the correct seam is the macro definition, not each `export`/`go.env` leaf:

    find: |
          %global goamd64 v3
          %global goppc64 power9
    replace: |
          %ifarch x86_64_v2
          %global goamd64 v2
          %else
          %global goamd64 v3
          %endif
          %global goppc64 power9

**Telling (a) from (b):** recover the action's intent from its `replace` value + changelog
line ("force GOAMD64=v2 on x86_64_v2"), then grep the spec for the value it controls
(`GOAMD64`, the package name, the path). Still set somewhere via a macro/variable/new
literal -> case (b), re-target. Genuinely gone and no longer wanted -> case (a), remove.

**Patch the source, not the leaves.** When a value is defined once (`%global`/`%define`)
and consumed in many places (`export`, `go.env`, sub-builds), change it at the single
definition. Env exports override config files (`export GOAMD64=...` beats `go.env`), so
patching only `go.env` while the export keeps the macro default is a no-op.

## Verify the effect survives (not just that the action applied)

`autopatch_validate_config` and a clean `autopatch ... apply` only prove the actions ran
without `ActionNotAppliedError`. They do NOT prove the build outcome is correct: a
half-applied change applies cleanly and still breaks the package silently.

Before writing `success: true`, for every action you removed or changed:
1. State its intent in one line (from its `replace` value + changelog line).
2. Confirm that intent is still realized in the resulting spec -- by a remaining action or
   because upstream now does it. Grep for the controlled value at the point the build
   actually reads it (env export / macro), not just any occurrence.
3. If the changelog still promises an effect your config no longer produces (e.g. "Add
   x86_64_v2 support"), that is a regression -- fix the config, not the changelog.

## Nothing left to patch: propose deprecating the config

Sometimes every action that changes the package turns out to be obsolete, because
upstream now ships all of it. What is left is only AlmaLinux bookkeeping: the
`modify_release` suffix (`.alma.1`) and a `changelog_entry` with nothing real to say
("Rebuild for AlmaLinux"). A config like that does nothing useful. It only renames an
unmodified upstream build. AlmaLinux retires such a config by renaming its branch
(`a9` -> `a9-deprecated`). After that, autopatch-tool stops reading it, and the package
is built from the upstream import as is.

A PR cannot rename a branch, so do not deliver a stripped-down config. Propose the
deprecation instead: write `"success": false, "deprecate": true` with a `confidence`
(see the `autopatch-fixer` result format). The orchestrator then opens no PR. With a
`confidence` at or above its threshold (0.9 by default) it renames the branch itself,
and no human reviews the decision first; below it, it posts the rename proposal to
Slack and a maintainer decides. Anything you changed in `config.yaml` is not committed.

Rate `confidence` honestly, because a high value retires the config without review:
- **0.9-1.0**: for every action, you found in the new upstream spec the exact line or
  construct that now does its job, and you checked the conditions below one by one.
- **0.6-0.9**: the evidence is strong, but for at least one action you inferred rather
  than saw that upstream covers it (for example, the effect depends on a macro you could
  not evaluate, or upstream does the same thing in a different way).
- **below 0.6**: do not propose deprecation. Fix the config, or report a failure.

Propose it only when all of the following hold:
- you have shown, for **every** action other than `modify_release` and
  `changelog_entry`, that its purpose is now realized by upstream (see "Verify the effect
  survives"). A failing `find` alone proves nothing;
- no `add_files`, `delete_files`, `run_script` or patch in `files/` is left that still
  changes the build;
- the config is not also needed for a branch it is shared with (e.g. a `config-*.yaml`
  with its own `custom_target_branch` in the same repo).

If even one action still serves its purpose, fix the config as usual and set
`"success": true`.

Example, firefox `a9` (PR #1): the c9 import was rebased to 153.5.0 ESR. The wasi-sdk
workaround the `replace` action tuned is gone upstream, and upstream added the
`gcc-toolset-%{gts_version}-gcc-c++` BuildRequires itself. The agent removed both
actions and opened a PR that left only `.alma.1` and "Rebuild for AlmaLinux".
A maintainer closed the PR and renamed `a9` to `a9-deprecated` by hand. The right
result was a deprecation proposal.

## ActionNotAppliedError in `delete_line`

The target line is no longer present in the spec.

**Fix:**
1. Check if the line was moved to a different location
2. If the line no longer exists, remove the action (goal already achieved)
3. If the line was reformatted, update the `lines` value to match

## RPMSpecFileParsingError

The spec file structure changed in an incompatible way.

**Subtypes:**
- **Section not found** -- a spec section was renamed or removed. Check `%prep`, `%build`, `%install`, `%files` sections.
- **Patch/Source number duplication** -- another patch/source already uses the same number. Change `number` to the next available, or use `"Latest"`.
- **Macro syntax error** -- malformed RPM macros in the spec. This usually requires manual intervention.

**Fix:**
1. Read the spec file to understand its current structure
2. Adjust config.yaml targets/sections to match the new structure
3. For number conflicts, use `"Latest"` or pick the next unused number

## FileNotFoundError

A file referenced by `add_files` or `run_script` does not exist.

**Fix:**
1. Check if the file was renamed in `files/` or `scripts/`
2. If the file is truly missing, it may need to be regenerated (flag for manual review)
3. Update the `name` field in config.yaml if the file was renamed

## Patch does not apply (context mismatch)

The patch file itself has context lines that no longer match the source.

**IMPORTANT:** Do NOT attempt to fix .patch file contents. Mark in the report as "requires manual patch regeneration" and set `success: false` in agent_result.json.

In the report, explain what the regenerated patch must achieve to keep serving its
purpose under the new upstream, not only which hunks fail (see "Think about what the
change is for").
