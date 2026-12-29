# Merging the approved set

Only when explicitly asked to drive the merge after
[dependabot-triage](SKILL.md) has approved the PRs.

Approval is the default verdict — a maintainer merges. If you *are* asked to
merge, know that this repo's setup makes it a **serial grind**, not a batch:

- **All root-`uv` PRs conflict on `uv.lock`.** Merge one and the rest instantly
  go stale; Dependabot must rebase each before it can merge. So: merge one → wait
  for the next to rebase + go green → merge it → repeat, one at a time. Poll
  `gh pr view <n> --json mergeStateStatus` for `CLEAN`. The echo-agent lock (own
  file) and the gh-actions group (YAML) are independent — they don't collide with
  the root set. Nudge a lagging rebase with a `@dependabot rebase` comment.
- **`main`'s ruleset dismisses stale approvals and requires branches up to date
  (strict).** Every Dependabot rebase/force-push wipes the approval, so
  **re-approve as the last step immediately before merging**, not before CI —
  otherwise the PR sits `BLOCKED` on "review required" despite green checks.
  Auto-merge is disabled repo-wide; do **not** `--admin`-bypass required checks.
- **The `uv lock --check` specifier-drift trap.** CI's lint job runs
  `uv lock --check`. Dependabot's version-only lock bump does *not* reconcile
  specifier metadata that has drifted on `main` (e.g. an `openai>=1.0.0 → >=2.0.0`
  floor raised across extras), so the PR's lint fails and **`@dependabot rebase`
  and `recreate` never fix it** (it loops). Fix it yourself: rebuild the lock on
  current `main` and force-push it to the Dependabot branch (needs push
  permission), then re-approve + merge:

  ```bash
  git fetch origin main
  git checkout -B lockfix origin/main
  uv lock -P <pkg>==<target>     # rebuilds the whole lock on current main
  uv lock --check                 # must pass now
  git commit -am "chore(deps): rebuild uv.lock for <pkg> on current main"
  git push --force origin "HEAD:$(gh pr view <n> --json headRefName -q .headRefName)"
  ```

- **Never merge a stale-based lock PR.** Its `uv.lock` predates the other merges
  and a squash-merge would silently *revert* them (a PR based on pre-openai-merge
  `main` drops openai back down). Always rebase/rebuild onto current `main` first.
- Merge each with `gh pr merge <n> --squash --delete-branch`.
