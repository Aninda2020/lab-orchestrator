# Example: Michaelis–Menten kinetics of puromycin-treated enzyme

This campaign tests whether puromycin treatment alters the maximal velocity (<i>V</i><sub>max</sub>) or the Michaelis constant (<i>K</i><sub>m</sub>) of galactosyltransferase.

<p align="center">
  <img src="../../docs/assets/puromycin.png" alt="Reaction velocity against substrate concentration for puromycin-treated and untreated enzyme, with Michaelis-Menten fits. Vmax is higher in treated enzyme, p = 7.1e-5. The Km difference is not statistically significant, p = 0.21." width="100%">
</p>
<p align="center"><sub>Points: individual measurements. Curves: fitted model with pointwise 95% confidence bands. Error bars: 95% profile-likelihood confidence intervals. <i>p</i> values: extra sum-of-squares F tests.</sub></p>

## Campaign record

| Step | Performed by | Outcome |
| :--- | :--- | :--- |
| Parameter estimation | `fit.py` (`shell`) | [<i>V</i><sub>max</sub> and <i>K</i><sub>m</sub> for each group](results/mm_fit.json) |
| Interpretation | Gemini (`agy`) | [Five quantitative claims](results/round_1/interpret.json) |
| Audit, round 1 | Claude (`external_handoff`), by independent refit in R ([`audit.R`](audit.R)) | [Two claims required rewording](results/round_1/claude_audit.json). Status `qc_blocked` |
| Revision | Gemini | [Both claims corrected](results/round_2/interpret.json) |
| Audit, round 2 | Claude | [Six of six claims supported](results/round_2/claude_audit.json) |
| Report | Gemini | [report.md](results/report.md) |

The audit identified two errors:

- **Replicate standard deviation.** The reported value was 9.98 counts/min/min. The correct value is 9.97 counts/min/min.
- **Substrate concentrations below <i>K</i><sub>m</sub>.** Only 0.02 ppm was reported as below <i>K</i><sub>m</sub>. For treated enzyme (<i>K</i><sub>m</sub> = 0.064 ppm), 0.06 ppm is also below <i>K</i><sub>m</sub>.

The complete record is available in [orchestrator.log](results/orchestrator.log).

## Reproduction

Requirements: `agy` with an active sign-in, NumPy, SciPy, and Claude Science for the audit. R is required only for `audit.R`.

```bash
cd examples/puromycin
lab-orchestrator doctor --spec campaign.json
lab-orchestrator submit campaign.json --job-id puromycin
lab-orchestrator status puromycin
```

At status `awaiting_external`, the audit request in `_orchestration/puromycin/03_qc/claude_audit_REQUEST.md` must be completed in Claude Science. Model output is not deterministic, so claims and audits will differ from the archived versions.

## Archived results

- Directory and program paths were replaced with `{project_dir}`, `{run_dir}`, and `lab-orchestrator`, and trailing spaces were removed. Claims, audits, and the report are otherwise unedited.
- `campaign.json` differs from the original specification in its generalized paths and package versions, and in `max_iterations`, which is initially 2 to permit automated revision. The original campaign started with a value of 1, was blocked, and was resumed with a value of 2.
- `audit.R` combines the principal audit calculations in one script.

## Data

`data/puromycin.csv` is the `Puromycin` dataset distributed with R. It contains 23 measurements of reaction velocity (counts/min/min) and substrate concentration (ppm).

- Treloar, M. A. (1974). *Effects of Puromycin on Galactosyltransferase in Golgi Membranes*. M.Sc. thesis, University of Toronto.
- Bates, D. M. and Watts, D. G. (1988). *Nonlinear Regression Analysis and Its Applications*. Wiley, Appendix A1.3.
