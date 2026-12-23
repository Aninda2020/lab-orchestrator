import csv, json, sys
import numpy as np
from scipy.optimize import least_squares
from scipy.stats import f as F
rows = list(csv.DictReader(open(sys.argv[1])))
c = np.array([float(r["conc"]) for r in rows]); v = np.array([float(r["rate"]) for r in rows]); t = np.array([r["state"] == "treated" for r in rows])
def fit(idx, p0):
    g = lambda p: np.where(t, p[idx[0]], p[idx[1]]) * c / (np.where(t, p[idx[2]], p[idx[3]]) + c) - v
    s = least_squares(g, p0, x_scale=np.abs(p0)); return s.x, 2 * s.cost, s.jac
p, rss, J = fit([0, 1, 2, 3], [200., 160., .05, .05]); n = len(v); df = n - 4
se = np.sqrt(np.diag(np.linalg.inv(J.T @ J)) * rss / df)
def ftest(r0): f = (r0 - rss) / (rss / df); return dict(F=f, df=[1, df], p=float(F.sf(f, 1, df)))
out = dict(model="rate = Vmax*conc/(Km+conc), least squares, shared residual variance", n=n, n_treated=int(t.sum()), n_untreated=int((~t).sum()),
  treated=dict(Vmax=p[0], Vmax_se=se[0], Km=p[2], Km_se=se[2]), untreated=dict(Vmax=p[1], Vmax_se=se[1], Km=p[3], Km_se=se[3]),
  test_same_Vmax=ftest(fit([0, 0, 1, 2], [180., .05, .05])[1]), test_same_Km=ftest(fit([0, 1, 2, 2], [200., 160., .05])[1]), residual_sd=float(np.sqrt(rss / df)))
json.dump(out, open(sys.argv[2], "w"), indent=1)
