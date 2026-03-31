# Coding Standards

> This document defines the coding standards for our Python and TypeScript/JavaScript codebase.
> It covers general principles, language-specific conventions, and Git/code review practices.

---

## Table of Contents

1. [General](#general)
2. [Python](#python)
3. [TypeScript / JavaScript](#typescript--javascript)
4. [Git & Code Reviews](#git--code-reviews)

---

## General

### Naming & Structure

- **Use descriptive, intention-revealing names.** Avoid abbreviations. `get_user_by_id` beats `get_u`.
- **One file = one responsibility.** Split files that serve more than one purpose.
- **Keep functions small (≤ 20–30 lines).** If a function does more than one thing, extract it.

### Comments & Documentation

- **Comment the *why*, not the *what*.** Code says what it does; comments say why you chose it.
- **Every public function has a docstring / JSDoc.** Include params, return type, and a one-line description.
- **No commented-out dead code in `main`.** Delete it — git history is your backup.

### Error Handling

- **Never swallow exceptions silently.** Log or re-raise; empty `catch`/`except` blocks are bugs.
- **Fail fast and loudly at boundaries.** Validate inputs at the entry point, not deep in logic.
- **Use custom error types for domain errors.** `ValueError` / `Error` subclasses carry context better than generic exceptions.

---

## Python

### Style (PEP 8 + extras)

- **Format with [Black](https://black.readthedocs.io/) (line length 88).** Non-negotiable — no manual style debates.
- **Lint with [Ruff](https://docs.astral.sh/ruff/) (replaces flake8 + isort).** Run `ruff check .` as part of CI.
- **Naming conventions:**
  - `snake_case` for variables and functions
  - `PascalCase` for classes
  - `SCREAMING_SNAKE_CASE` for module-level constants

### Python Type Safety

- **All function signatures have type hints.** Use `from __future__ import annotations` for forward references.
- **Run `mypy --strict` in CI.** No `# type: ignore` without an inline comment explaining why.
- **Prefer `dataclasses` / Pydantic models over plain dicts.** Structured types catch mistakes at definition time.

### Python Testing

- **Use [pytest](https://pytest.org/) for all tests; [pytest-cov](https://pytest-cov.readthedocs.io/) for coverage.** Target ≥ 80% line coverage on new code.
- **Name tests `test_[what]_[when_condition]`.** e.g. `test_login_when_password_is_wrong`
- **Fixtures live in `conftest.py`; no global test state.** Tests must be independent and order-agnostic.

---

## TypeScript / JavaScript

### Style & Tooling

- **Format with [Prettier](https://prettier.io/) (default config).** No manual formatting discussions — let the tool decide.
- **Lint with [ESLint](https://eslint.org/) + [typescript-eslint](https://typescript-eslint.io/) (strict preset).** Run as a pre-commit hook and in CI.
- **Naming conventions:**
  - `camelCase` for variables and functions
  - `PascalCase` for types and classes
  - `SCREAMING_SNAKE_CASE` for top-level constants

### Typescript Type Safety

- **`strict: true` in `tsconfig.json`.** No `any` without a comment. Use `unknown` and narrow the type.
- **Prefer `type` over `interface`** (use `interface` only for extension/augmentation).
- **No non-null assertion (`!`) without a guard comment.** Narrow the type instead whenever possible.

### Typescript Testing

- **[Vitest](https://vitest.dev/) (or Jest) for unit tests; [Playwright](https://playwright.dev/) for E2E.**
  Co-locate unit tests with source: `foo.test.ts` beside `foo.ts`.
- **Mock at the module boundary, not deep internals.** Use `vi.mock` / `jest.mock` at the import level only.
- **No `test.only` / `test.skip` committed to `main`.** These silently skip other tests in CI.

---

## Git & Code Reviews

### Commits

- **Use [Conventional Commits](https://www.conventionalcommits.org/) format.**
  Prefixes: `feat:` / `fix:` / `chore:` / `docs:` / `refactor:`
- **One logical change per commit.** Don't bundle a feature, a bugfix, and a reformat together.
- **Commit message subject ≤ 72 chars, imperative mood.** "add login validation" not "added" or "adding".

### Pull Requests

- **PRs should be small (≤ 400 lines changed).** Large PRs get poor reviews. Split by concern.
- **PR description must include: what, why, and how to test.** Link to a ticket. Include screenshots for UI changes.
- **All CI checks must pass before merge.** No bypass merges except during declared incidents.

### Code Review Etiquette

- **Distinguish blocking vs non-blocking comments.** Prefix non-blocking suggestions with `[nit]` or `[suggestion]`.
- **Review the code, not the person.** "This function is complex" not "you made this too complex".
- **Respond to all review comments before re-requesting review.** Mark resolved or reply with a rationale for not changing.

---

#### Last updated: March 2026
