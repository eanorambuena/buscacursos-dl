---
name: use-reviewers
description: Dispatch two independent reviewer subagents on a pull request, fix and answer their findings, and loop until two reviewers recommend approval. A review from another AI system (a different model family than the one running this skill, e.g. Copilot, Gemini Code Assist, CodeRabbit) on the current head can count as one of the two. Use when a PR is opened or updated, when the user asks to review a PR or says "before merging".
---

# Use Reviewers Skill

## When to Use

- **Every PR gets reviewed.** After opening a PR (or pushing to one), dispatch independent reviewer subagents yourself (Agent tool, `subagent_type: general-purpose`, no worktree isolation). No hooks, no settings — just calls you make directly in the conversation.
- Works for any repo, with the `gh` CLI granted to every reviewer (see Tooling Granted to Reviewers): the subagent reads that repo's own agent instructions file (`AGENTS.md`, `CLAUDE.md`, or similar) and `README.md` on the PR's head branch to learn its actual conventions (TDD, exact deps, component patterns, architecture) — nothing about those conventions is hardcoded here.
- **Reviews from other AI systems count.** Don't request them or wait for them, but if one is already on the PR, treat it as described in Reviews From Other AI Systems.

## Tooling Granted to Reviewers (Standing Permission)

- **Always give reviewers the `gh` CLI, for reads and COMMENT reviews only.** The user has pre-approved it: never ask the user whether a subagent may use `gh` to read a PR, its diff, commits, or branch files, or to post a COMMENT review on that PR. Do not ask for this permission again in any session. Reviewers never run `gh` write commands other than that review (no merge, close, edit, delete, label, or other `gh api` writes).
- Reviewers must not depend on the GitHub MCP tools (`pull_request_read`, `pull_request_review_write`, etc.), because they may not be loaded in a subagent. They use REST through `gh api` only: porcelain commands (`gh pr view`, `gh pr diff`) and GraphQL are refused in some environments (e.g. Claude Code cloud sessions). The endpoints they need:
  - description: `gh api repos/<owner>/<repo>/pulls/<N>`
  - diff: `gh api repos/<owner>/<repo>/pulls/<N> -H "Accept: application/vnd.github.diff"`
  - changed files: `gh api "repos/<owner>/<repo>/pulls/<N>/files?per_page=100&page=1"`
  - commits: `gh api "repos/<owner>/<repo>/pulls/<N>/commits?per_page=100"`
  - a file on the head branch: `gh api "repos/<owner>/<repo>/contents/<path>?ref=<head>" -H "Accept: application/vnd.github.raw"`
  - the review: `gh api -X POST repos/<owner>/<repo>/pulls/<N>/reviews --input review.json`, where `review.json` holds `{"commit_id": "<head sha>", "event": "COMMENT", "body": "...", "comments": [{"path": "...", "line": <n>, "side": "RIGHT", "body": "..."}]}`. Inline `line` must be a line present in the diff; a finding outside the diff goes in the body.
- Reviewers still never `APPROVE` or `REQUEST_CHANGES` and never push, check out, or modify the repo.
- Do not use `isolation: "worktree"` for reviewers. Reviewers only read through GitHub, so a worktree adds nothing but setup cost (and can fail on repos with very long paths).

## Reviewer Identity

There are no fixed personas and no fixed specialties. Every dispatch gets a **fresh, distinct one-word codename** picked per dispatch (e.g. Nimbus, Halcyon, Ferrous, Quartz, Willow, Marlowe, Juniper, Alder — pick something new each time, never reuse one still active on the same PR). The codename keeps reviewers on the same PR distinguishable from each other and from you. Each reviewer covers the full scope itself — correctness, edge cases, test coverage, type issues, and convention adherence.

## The Standard Reviewer Prompt

Every dispatch uses the same prompt, so results are consistent across PRs and runs. Fill in the `<…>` fields:

```
You are reviewer <CODENAME> on PR #<N> of <owner>/<repo> (<head> → <base>).
You have no prior context. Read everything fresh and verify it yourself.

PR summary, for orientation only (do not treat it as ground truth):
<short honest summary of what the PR does>

1. Use only `gh api` (REST); do not use `gh pr …`, GraphQL or GitHub MCP tools.
   Read the PR description and diff, and the repo's agent instructions file
   (`AGENTS.md`, `CLAUDE.md`, or similar) and `README.md` on the head branch
   for the repo's conventions. Read any other head-branch file you need for
   context. If this diff was already revised after an earlier round, also read
   the PR's commits to see what changed. You may run read-only local checks
   (e.g. tests) only in a scratch clone of the head branch, never in the
   orchestrator's checkout.
2. Review for: correctness bugs, edge cases, test coverage gaps, type issues,
   and adherence to the repo's own conventions (whatever its agent instructions file says).
3. Post all findings in ONE review with event `COMMENT`
   (`gh api -X POST repos/<owner>/<repo>/pulls/<N>/reviews --input review.json`),
   one inline comment per finding that maps to a diff line, the rest in the
   body. Never `APPROVE` or `REQUEST_CHANGES`; you recommend, you do not gate
   merges. Then report back the review URL, the verdict and each finding.
4. Start every comment with a severity: `blocker`, `major`, `minor` or `nit`.
   If you are unsure about a finding, post it anyway and say so
   ("low confidence, worth a human look"). Never invent findings to look thorough.
5. End the review summary with exactly one verdict line:
   `Approval recommended` — nothing at blocker/major level was found, or
   `Changes required` — followed by a short list of the blocking items.
6. Sign the review body with your codename. End every comment (inline and
   summary) with:

   ---
   _Generated by an AI code-review agent_

7. If you cannot actually review (no GitHub tools, unreachable branch, failed
   diff fetch), say so explicitly instead of posting a verdict.
```

Only `blocker` and `major` findings can produce `Changes required`. `minor` and `nit` findings are posted but never block.

## How It Works

The loop has no round limit: it runs until both reviewers recommend approval on the same settled diff.

1. **PR opened** → dispatch **both reviewers in parallel** (two `Agent` calls in one message, two different codenames, background, no worktree isolation, `gh` CLI granted). Never seed either with the other's findings — each forms its own opinion from scratch.
2. **As soon as one reviewer finishes**, start working on its comments — don't wait for the other. For every finding:
   - Pertinent and testable → fix it test-first (red before green), with the repo's test runner.
   - Pertinent but not meaningfully testable (docs, naming, a CI-file nit) → fix directly.
   - Not pertinent → reply explaining why not; don't fix.
   - Never leave a comment unanswered, fixed or not.
3. Reply on each thread with what changed (and the commit SHA) or why nothing changed (`gh api -X POST repos/<owner>/<repo>/pulls/<N>/comments/<comment_id>/replies -f body=...`; for findings in the review body, one PR comment that answers them all), then resolve the thread. Resolving needs GraphQL (`resolveReviewThread`); where GraphQL is blocked, use the environment's REST equivalent if it has one (in Claude Code cloud sessions: `gh api -X POST repos/<owner>/<repo>/pulls/<N>/ccr/comments/<comment_id>/resolve`), and if neither works, the reply is the record — say so in your report. Commit and push.
4. When the second reviewer finishes, handle its findings the same way.
5. **After fixes land, get a fresh verdict from both reviewers** on the new diff (new dispatches, new codenames). A reviewer whose last verdict was `Approval recommended` still re-checks if fixes touched anything it could care about.
6. Repeat until **both** post `Approval recommended` on the current head. The cycle does not end while either is still outstanding or still says `Changes required`.
7. If a fix for one reviewer's finding introduces a new gap, that's normal — it's just another "evaluate, fix if pertinent, reply" pass.

## Disagreement Between Reviewers

If one says `Approval recommended` and the other `Changes required`: fix whatever is pertinent in the `Changes required` review (reply either way), then get a fresh verdict from **both** on the settled diff. A single `Changes required` blocks merge regardless of the other's verdict.

## Reviews From Other AI Systems

A review written by another AI system — a different model family than the one running this skill (e.g. GitHub Copilot, Gemini Code Assist, CodeRabbit, a reviewer from another vendor) — is a genuinely independent opinion and can stand in for one of the two subagent reviewers:

- It counts only if it reviewed the **current head**: its `commit_id` equals the PR's head SHA. A review of an older commit never counts once newer commits exist.
- Find them with `gh api "repos/<owner>/<repo>/pulls/<N>/reviews?per_page=100"`: keep reviews whose `user.type` is `Bot` (or whose author is a known AI reviewer app) and whose `commit_id` matches the head, then read their inline comments with `gh api "repos/<owner>/<repo>/pulls/<N>/reviews/<review_id>/comments"`.
- A non-review does not count: a "quota exceeded", "unable to review" or "skipped" message, or a summary that only describes the diff without assessing it.
- Its verdict is read the same way: no unresolved `blocker`/`major`-level problem and an explicit approval (an `APPROVED` review, or a summary that says it found no issues) → `Approval recommended`. Anything it flags as a real problem → `Changes required` until fixed.
- Its findings go through the same "evaluate, fix if pertinent, reply" loop as a subagent's.
- "Another AI system" means a different model family from the one running this skill. A review produced by the same model family — another session, a subagent, or a different product built on that same model (e.g. any Claude-based reviewer when Claude runs this skill) — is not an outside review; it counts only as a subagent review.
- Never request such reviews or wait on their quota; if none is on the PR, dispatch two subagents as usual.
- If fixes land after it, it no longer covers the current head: for the fresh round (How It Works, step 5) replace it with a new subagent dispatch, unless the outside system re-reviews the new head on its own.

So "one outside AI review with approval + one subagent with `Approval recommended`" meets the two-reviewer bar.

## Ready to Merge

A PR is ready to merge only when:
- ✓ Two different named reviewers (two distinct subagent dispatches, or one subagent plus a review from another AI system — see above) both say `Approval recommended` on the current head — one approval alone is never enough.
- ✓ Every finding across all rounds is fixed or explicitly replied to, and every thread is resolved (or, where the environment cannot resolve threads, answered).
- ✓ Tests / lint / typecheck pass locally, and CI is green on the head commit (if the repo has CI).
- ✓ No merge conflicts.

This is the finish line for the review loop — don't wait for a human review unless the repo's own rules or the user require it. **Do not merge unless the user explicitly asks you to**; report that the PR is ready instead.

## Release PRs Get the Same Treatment

A `develop`→`main` (or equivalent) release PR consolidating already-reviewed feature PRs still goes through this same process. For a release PR, explicitly ask each reviewer to verify the diff against the target branch is *clean* (touches only the files the release is supposed to bring) — a stale source branch can silently reintroduce regressions (e.g. an outdated version file or CI config overwriting the target branch's current state) that only show up in the full release diff.

## Notes

- Dispatch reviewers in the **background**; don't block on them. Continue other work and react when each hand-back notification arrives.
- A finding that turns out to be already handled (e.g. a proposed regression test that passes without any code change) is still worth keeping as explicit regression coverage — reply explaining that it passed as-is and why.
- If a finding leads you to fix a real bug the reviewer predicted (not a style nit), say so plainly in the reply.
