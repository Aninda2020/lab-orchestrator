# Contributing

Bug reports, fixes, and documentation improvements are welcome.

## Report a problem

Open an [issue](https://github.com/Aninda2020/lab-orchestrator/issues) with:

- your operating system, Python version, and `tmux -V`
- the smallest campaign file that shows the problem
- what you expected and what happened, with the relevant log lines

Logs and campaign files can contain file paths, host names, prompts, and keys. Remove anything private before you post.

## Set up for development

```bash
git clone https://github.com/Aninda2020/lab-orchestrator.git
cd lab-orchestrator
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
python -m unittest discover -s tests -v
```

The tests need no model access. They use a small stand-in for `agy`. Tests that need `bash` or `tmux` are skipped where those are missing, so run them on Linux with `tmux` before you submit a change to the runner.

## Guidelines

- **Standard library only.** Code in `src/` must not import third-party packages.
- **Python 3.10 and newer.**
- **Add a test for each bug fix.** It should fail before the fix.
- **Fail safe.** When a result is missing or unclear, the campaign should stop and say why.
- **Keep the model routing policy.** Do not change model names, stage defaults, or the rule that keeps `claude-*` models off `agy` as part of another change. Open an issue first.
- **Keep `--accept-qc` for humans.** Do not add anything that lets a model or script accept a QC result.
- **No private details.** Use neutral examples, with no real host names, user names, paths, or project data.
- **Use LF line endings.** `.gitattributes` handles this for Git.

Add a line to [CHANGELOG.md](CHANGELOG.md) for any change that users will notice.
