# AGENTS guidance

## Branching, PR, and Trails Handling

Unless told differently, please do the following by default:
- Don't use worktrees for new tasks - use only one checkout
- Use Entire Trails for planning, discussion, and review in this repository. Keep GitHub as the Git host and GitHub Actions as the CI provider.
- Provide the Intent in Entire for the change, including why we do the change / what problem do we solve, what changes, how it was tested and how the user can verify/validate the change
- Keep the Entire Intent updated with every change.
- Check for existing work with `entire trail list --project gh/nesono --repo gh/nesono/infrastructure` and check related GitHub issues. Reuse an existing Trail when applicable. Otherwise create a Trail for the task and link its branch.
- Use `entire trail ci-pr` on the linked branch to create or reuse the GitHub PR for CI and squash merging. Verify the checks and share the Entire change link for review.
- Address feedback in Entire. When the user requests a merge, verify the Entire review and merge gates, confirm GitHub Actions passed on the reviewed commit, then run `gh pr merge <number> --squash --match-head-commit <reviewed-sha>`. This preserves linear history on `main`. Do not use `entire trail merge`.

## Implementation Guidelines

### General Guidelines

Ask for details if you encouter ambiguity from the task or when assessing the plan and implementation.
Always make minimal implementations, don't try to second guess anything to expand the scope of what's being asked of you.
Keep each change small enough to review, deploy, and verify independently.
Add tests where feasible and run them in GitHub Actions. Ask if in doubt.

Keep Trails and related GitHub issues up to date. Close each when its acceptance criteria are met, including any required deployment or evaluation.

### Verification instructions for the user

When handing over a Trail or implementation, always include concise, copyable steps to try it in the final reply. Say where to run each command, which branch and prerequisites to use, what success looks like, and what you verified yourself. Include applicable Ansible tags or manual steps. Start with a dry run when available. Clearly separate production changes, explain when to stop, and include recovery steps for changes to persistent state. Link the relevant README section for details.

### Ansible Structure

Follow the existing Ansible structure and add new targets where appropriate with an aligned tag. If you're in doubt about what tag to add, ask.

## Pre-Push Checks

Check if we need / could use a changed .pre-commit-config.yaml that would cover any new or existing files better - make sure we don't install contradicting rules / tools.
Test if the changes work locally as much as possible. Note that the target is a x86_64 Linux machine, so your local tests might be limited depending on what machine we are on.
Provide a concise description

<!-- entire-agent:begin -->
Read .entire/agent-guide.md for this repository's workflow, source inspection, and verification guidance.
@.entire/agent-guide.md
<!-- entire-agent:end -->
