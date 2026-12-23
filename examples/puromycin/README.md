# Example: does puromycin change an enzyme?

A small, real campaign that you can read in a few minutes or run yourself.

<p align="center">
  <img src="../../docs/assets/puromycin.png" alt="Reaction rate against substrate for treated and untreated enzyme, with fitted Vmax and Km. Vmax is higher with puromycin, p = 0.00007. The Km difference is not significant, p = 0.21." width="100%">
</p>

## What happened

| Step | Who | Result |
| :--- | :--- | :--- |
| Fit the data | `fit.py` (`shell`) | [Vmax and Km for each group](results/mm_fit.json) |
| Interpret the fit | Gemini (`agy`) | [Five claims](results/round_1/interpret.json) |
| Audit, round 1 | Claude (`external_handoff`), refitting in R with [`audit.R`](audit.R) | [Two claims need rewording](results/round_1/claude_audit.json), so the campaign stopped at `qc_blocked` |
| Revise | Gemini | [Both claims corrected](results/round_2/interpret.json) |
| Audit, round 2 | Claude | [All six claims supported](results/round_2/claude_audit.json) |
| Report | Gemini | [report.md](results/report.md) |

The two mistakes were small, and easy to miss:

- The replicate standard deviation was given as 9.98. It is 9.97.
- 0.02 ppm was called the only concentration below Km. For the treated enzyme, 0.06 ppm is below Km too.

The full record is in [orchestrator.log](results/orchestrator.log).

## Run it yourself

You need `agy` signed in, plus NumPy and SciPy. The audit is done in Claude Science. R is needed only for `audit.R`.

```bash
cd examples/puromycin
lab-orchestrator doctor --spec campaign.json
lab-orchestrator submit campaign.json --job-id puromycin
lab-orchestrator status puromycin
```

When `status` shows `awaiting_external`, ask Claude Science to complete the request in `_orchestration/puromycin/03_qc/claude_audit_REQUEST.md`. AI answers vary, so your claims and audit will differ from the saved ones.

## About the saved results

- Folder and program paths were replaced with `{project_dir}`, `{run_dir}`, and `lab-orchestrator`, and trailing spaces were removed. The claims, audits, and report are otherwise unedited.
- `campaign.json` differs from the original run in small ways. Its paths and package versions are general, and `max_iterations` starts at 2, so a revision happens without a stop. The original run started at 1. After the first stop, it was raised to 2 and the campaign was resumed.
- `audit.R` combines the main checks from the audit into one script.

## Data

`data/puromycin.csv` is the `Puromycin` dataset that comes with R: reaction rate (counts/min/min) against substrate concentration (ppm).

- Treloar, M. A. (1974). *Effects of Puromycin on Galactosyltransferase in Golgi Membranes*. M.Sc. thesis, University of Toronto.
- Bates, D. M. and Watts, D. G. (1988). *Nonlinear Regression Analysis and Its Applications*. Wiley, Appendix A1.3.
