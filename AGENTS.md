# AGENTS guidance

## Git Workflow Handling

Unless told differently, please do the following by default:
- Don't use worktrees for new tasks - use only one checkout
- Create a PR for the user to review

## Implementation Guidelines

Ask for details if you encouter ambiguity from the task or when assessing the plan and implementation.
Always make minimal implementations, don't try to second guess anything to expand the scope of what's being asked of you.
Make the PRs digestable for humans.
Make each PR possible to deploy and verify.

## Pre-Push Checks

Check if we need / could use a changed .pre-commit-config.yaml that would cover any new or existing files better - make sure we don't install contradicting rules / tools.
Test if the changes work locally as much as possible. Note that the target is a x86_64 Linux machine, so your local tests might be limited depending on what machine we are on.
Provide a concise description
