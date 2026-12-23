# GH Address CR

Deterministic PR review-resolution control plane for AI coding agents.

This plugin packages the `gh-address-cr` skill adapter for Antigravity. The
skill delegates session state, intake routing, GitHub side effects, reply
evidence, leases, and `final-gate` truth to the deterministic `gh-address-cr`
runtime CLI.

## Runtime prerequisite

This plugin does not bundle or upgrade the Python runtime CLI. Install it
separately:

```bash
pipx install gh-address-cr
```

To upgrade an existing installation:

```bash
pipx upgrade gh-address-cr
```

## Example prompts

- Use GH Address CR to handle this PR review.
- Run final-gate proof for this pull request.
- Resolve stale PR review threads safely.

## Links

- Repository: https://github.com/RbBtSn0w/gh-address-cr
- Privacy: https://github.com/RbBtSn0w/gh-address-cr/blob/main/PRIVACY.md
- Terms: https://github.com/RbBtSn0w/gh-address-cr/blob/main/TERMS.md
