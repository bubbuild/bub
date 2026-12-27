# Contributing to `bub`

Contributions are welcome, and they are greatly appreciated!
Every little bit helps, and credit will always be given.

You can contribute in many ways:

## Where Your Help Matters Most

We welcome thoughtful, accountable contributions—whether written by hand or with AI assistance. Maintainer review attention is limited, so we prioritize issues and pull requests grounded in real usage over speculative code scanning.

The highest-value contributions usually come from:

1. **Real-world usage and downstream apps or plugins** — bugs, friction, and designs worked backwards from actually running Bub (`bub.core.Agent`, `BubAgent`, `bub chat`, `bub gateway`, `bub acp`), building plugins or channels (such as `bub-contrib`), or integrating Bub into real workflows.
2. **Proven patterns from peer frameworks** — battle-tested idioms from mature Agent, CLI, and Python frameworks (e.g., lifecycle handling, streaming, concurrency, or kernel/app boundaries).

### Triage and AI-Assisted Contributions

AI coding tools are welcome as an aid, with a human contributor taking responsibility for accuracy, design fit, and follow-through. When AI materially assists with an issue or PR, please note the agent and model used in the template's **AI Usage** field (or write `None`).

Please avoid using agents to scan the repository and bulk-file issues or PRs (such as defensive hardening, synthetic edge cases detached from real usage, boilerplate churn, or unaligned extensions). To protect review bandwidth, **issues and PRs that look valid in isolation but lack a clear real-world use case may be closed without feedback.** When unsure, please start in [GitHub Discussions](https://github.com/bubbuild/bub/discussions) first.

# Types of Contributions

## Report Bugs

Report bugs at https://github.com/bubbuild/bub/issues

If you are reporting a bug, please include:

- Your operating system name and version.
- Any details about your local setup that might be helpful in troubleshooting.
- Detailed steps to reproduce the bug.

## Fix Bugs

Look through the GitHub issues for bugs.
Anything tagged with "bug" and "help wanted" is open to whoever wants to implement a fix for it.

## Implement Features

Look through the GitHub issues for features.
Anything tagged with "enhancement" and "help wanted" is open to whoever wants to implement it.

## Write Documentation

bub could always use more documentation, whether as part of the official docs, in docstrings, or even on the web in blog posts, articles, and such.

## Submit Feedback

For open-ended questions, usage stories, or early design ideas—especially if you are unsure whether something belongs in an issue or PR—start a thread in [GitHub Discussions](https://github.com/bubbuild/bub/discussions).

If you are proposing a concrete feature or enhancement:

- Explain the real workflow or downstream use case behind it.
- Keep the scope focused so it is easy to review and maintain.

# Get Started!

Ready to contribute? Here's how to set up `bub` for local development.
Please note this documentation assumes you already have `uv` and `Git` installed and ready to go.

1. Fork the `bub` repo on GitHub.

2. Clone your fork locally:

```bash
cd <directory_in_which_repo_should_be_created>
git clone git@github.com:YOUR_NAME/bub.git
```

3. Now we need to install the environment. Navigate into the directory

```bash
cd bub
```

Then, install the Python and website environments with:

```bash
make install
```

4. If you only need the Python environment, `uv sync` is still enough. The
   full `make install` path also installs the new website dependencies and
   sets up `prek`.

5. Create a branch for local development:

```bash
git checkout -b name-of-your-bugfix-or-feature
```

Now you can make your changes locally.

6. Don't forget to add test cases for your added functionality to the `tests` directory.

7. When you're done making changes, check that your changes pass the formatting tests.

```bash
make check
```

Now, validate that all unit tests are passing:

```bash
make test
```

8. If your change touches the website/docs experience, also build the Astro site:

```bash
make docs-test
```

If you need to inspect the production-style site locally, run:

```bash
make docs-preview
```

9. Before raising a pull request you should also run tox.
   This will run the tests across different versions of Python:

```bash
tox
```

This requires you to have multiple versions of python installed.
This step is also triggered in the CI/CD pipeline, so you could also choose to skip this step locally.

10. Commit your changes and push your branch to GitHub:

```bash
git add .
git commit -m "Your detailed description of your changes."
git push origin name-of-your-bugfix-or-feature
```

11. Submit a pull request through the GitHub website.

# Pull Request Guidelines

- Include tests for new or changed behavior.
- Update the docs when behavior, CLI commands, or architecture changes.
