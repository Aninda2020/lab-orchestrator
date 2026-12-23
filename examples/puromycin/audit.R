# Independent refit used for the Stage 3 audit. Run: Rscript audit.R
d <- read.csv("data/puromycin.csv")
d$t <- d$state == "treated"

# Full model: separate Vmax and Km for each state, one residual variance
full <- nls(rate ~ (V + t * dV) * conc / (K + t * dK + conc), d,
            start = list(V = 160, dV = 50, K = 0.05, dK = 0.015))
sep <- nls(rate ~ ifelse(t, V1, V2) * conc / (ifelse(t, K1, K2) + conc), d,
           start = list(V1 = 200, V2 = 160, K1 = 0.05, K2 = 0.05))
same_V <- nls(rate ~ V * conc / (ifelse(t, K1, K2) + conc), d,
              start = list(V = 180, K1 = 0.05, K2 = 0.05))
same_K <- nls(rate ~ (V + t * dV) * conc / (K + conc), d,
              start = list(V = 160, dV = 50, K = 0.05))
none <- nls(rate ~ V * conc / (K + conc), d, start = list(V = 180, K = 0.05))

cat("== Vmax (V) and Km (K): 1 treated, 2 untreated\n")
print(summary(sep)$coefficients)
print(suppressMessages(confint(sep)))
cat("== Differences, treated minus untreated\n")
print(summary(full)$coefficients)
print(suppressMessages(confint(full)))
cat("== Same Vmax?\n"); print(anova(same_V, sep))
cat("== Same Km?\n"); print(anova(same_K, full))
cat("== No effect at all?\n"); print(anova(none, full))
cat("== Shared-Km model\n"); print(summary(same_K)$coefficients)

cat("== Lack of fit against replicate error\n")
pure <- lm(rate ~ interaction(conc, state), d)
rss <- deviance(pure); df <- df.residual(pure); k <- df.residual(full) - df
f <- ((deviance(full) - rss) / k) / (rss / df)
cat("replicate SD", sqrt(rss / df), " F", f, " df", k, df, " p", pf(f, k, df, lower.tail = FALSE), "\n")

cat("== Concentrations below each Km\n")
km <- coef(sep)[c("K1", "K2")]
cat("treated:", unique(d$conc[d$conc < km[1]]), " untreated:", unique(d$conc[d$conc < km[2]]), "\n")
