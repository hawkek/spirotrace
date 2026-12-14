# rspiro_bridge.R: called by spirotrace.rspiro (never run by hand).
# Computes GLI predicted, LLN and z-score ranges with the rspiro package for each
# input row, at the corners of the age and height intervals implied by the
# report's rounding, and over the printed value's rounding interval.
#   Usage: Rscript rspiro_bridge.R gli_input.csv gli_output.csv
#   Exit status: 0 ok, 2 rspiro not installed, 3 self-test failed (nothing written).
# Spirometry: GLI-2012 (zscore_GLI, with the ethnic group) and GLI global 2022
# (pred_GLIgl, LLN_GLIgl, zscore_GLIgl; no ethnic group). A row with a blank
# ethnic group gets the GLI global columns only.
# Diffusing capacity: GLI 2017 (zscore_GLIdiff; height in metres).

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 2) stop("usage: Rscript rspiro_bridge.R gli_input.csv gli_output.csv")
if (!requireNamespace("rspiro", quietly = TRUE)) {
  message("R package 'rspiro' is not installed. In R, run: install.packages(\"rspiro\")")
  quit(status = 2)
}
suppressPackageStartupMessages(library(rspiro))

num <- function(x) as.numeric(unlist(x))[1]
# one bad input row (rspiro stops on it) must not lose every other subject's result
safe <- function(expr) tryCatch(expr, error = function(e) NA_real_)

spiro_params <- c("FEV1", "FVC", "FEV1FVC")
diff_params <- c("TLCO", "KCO", "VA")

pred_s <- function(age, ht, sex, eth, p) safe(num(pred_GLI(age, ht, gender = sex, ethnicity = eth, param = p)))
lln_s <- function(age, ht, sex, eth, p) safe(num(LLN_GLI(age, ht, gender = sex, ethnicity = eth, param = p)))
z_s <- function(age, ht, sex, eth, p, y) {
  a <- list(age = age, height = ht, gender = sex, ethnicity = eth)
  a[[p]] <- y
  safe(num(do.call(zscore_GLI, a)))
}
has_gl <- exists("zscore_GLIgl", where = asNamespace("rspiro"), mode = "function")
z_gl <- function(age, ht, sex, p, y) {
  if (!has_gl) return(NA_real_)
  a <- list(age = age, height = ht, gender = sex)
  a[[p]] <- y
  safe(num(do.call(zscore_GLIgl, a)))
}
pred_gl <- function(age, ht, sex, p) {
  if (!has_gl) return(NA_real_)
  safe(num(pred_GLIgl(age, ht, gender = sex, param = p)))
}
lln_gl <- function(age, ht, sex, p) {
  if (!has_gl) return(NA_real_)
  safe(num(LLN_GLIgl(age, ht, gender = sex, param = p)))
}
has_diff <- exists("zscore_GLIdiff", where = asNamespace("rspiro"), mode = "function")
pred_d <- function(age, ht, sex, p, si) {
  if (!has_diff) return(NA_real_)
  safe(num(pred_GLIdiff(age, ht, gender = sex, param = p, SI = si)))
}
lln_d <- function(age, ht, sex, p, si) {
  if (!has_diff) return(NA_real_)
  safe(num(LLN_GLIdiff(age, ht, gender = sex, param = p, SI = si)))
}
z_d <- function(age, ht, sex, p, y, si) {
  if (!has_diff) return(NA_real_)
  a <- list(age = age, height = ht, gender = sex, SI = si)
  a[[p]] <- y
  safe(num(do.call(zscore_GLIdiff, a)))
}

# ---- self-test against the device's example report (GLI 2012, female, Caucasian, 172.5 cm,
# ---- 24.07 years): predicted, LLN, the best value's rounding interval, printed z.
expected <- list(FVC = c(4.36, 3.49, 4.495, 4.505, 0.25), FEV1 = c(3.74, 3.00, 3.845, 3.855, 0.25),
                 FEV1FVC = c(0.863, 0.747, 3.845 / 4.505, 3.855 / 4.495, -0.10))
fails <- character(0)
for (p in names(expected)) {
  e <- expected[[p]]
  tol <- if (p == "FEV1FVC") 0.0006 else 0.006
  got <- c(pred_s(24.07, 1.725, 2, 1, p), lln_s(24.07, 1.725, 2, 1, p))
  zr <- sort(c(z_s(24.07, 1.725, 2, 1, p, e[3]), z_s(24.07, 1.725, 2, 1, p, e[4])))
  if (is.na(got[1]) || abs(got[1] - e[1]) > tol) fails <- c(fails, sprintf("%s pred %.3f (expected %.3f)", p, got[1], e[1]))
  if (is.na(got[2]) || abs(got[2] - e[2]) > tol) fails <- c(fails, sprintf("%s LLN %.3f (expected %.3f)", p, got[2], e[2]))
  if (length(zr) < 2 || e[5] < zr[1] - 0.01 || e[5] > zr[2] + 0.01)
    fails <- c(fails, sprintf("%s z %.3f to %.3f (expected %.2f)", p, zr[1], zr[2], e[5]))
}
if (length(fails)) {
  message("GLI self-test failed:\n  ", paste(fails, collapse = "\n  "))
  quit(status = 3)
}

# ---- rows
# rspiro works on whole vectors, so each equation is one call over every corner of
# every subject instead of one call per number (about 200 calls a subject, each a
# few milliseconds: minutes for a cohort). The numbers are the same either way.
inp <- read.csv(args[1], stringsAsFactors = FALSE, fileEncoding = "UTF-8", colClasses = c(id = "character"))
n <- nrow(inp)
mn <- function(x) if (length(x) && all(!is.na(x))) min(x) else NA_real_
mx <- function(x) if (length(x) && all(!is.na(x))) max(x) else NA_real_
cols <- c("id", "param", "pred_min", "pred_max", "lln_min", "lln_max", "z_min", "z_max",
          "zgl_min", "zgl_max", "predgl_min", "predgl_max", "llngl_min", "llngl_max",
          paste0("zeth", rep(1:5, each = 2), c("_min", "_max")))

# One vector call for k rows. rspiro stops on some inputs, and a vector call then
# stops for every row in it: each row is tried alone instead, so one bad input row
# still cannot lose every other subject's result.
vec <- function(fn, k, vectors, fixed = list()) {
  if (k == 0) return(numeric(0))
  v <- tryCatch(as.numeric(unlist(do.call(fn, c(vectors, fixed)))), error = function(e) NULL)
  if (!is.null(v) && length(v) == k) return(v)
  vapply(seq_len(k), function(i) safe(num(do.call(fn, c(lapply(vectors, `[`, i), fixed)))), numeric(1))
}
# min or max per subject, over all n subjects: NA for a subject with no value
per <- function(v, subject, f) {
  out <- rep(NA_real_, n)
  if (length(v)) {
    g <- split(v, subject)
    out[as.integer(names(g))] <- vapply(g, f, numeric(1))
  }
  out
}
column <- function(name) {
  v <- suppressWarnings(as.numeric(inp[[name]]))
  if (length(v) == n) v else rep(NA_real_, n)
}
ranges <- function(i, p, pr, l, z, zg, pg, lg, ze) {
  d <- data.frame(i = i, id = inp$id[i], param = rep(p, length(i)),
                  pred_min = per(pr$v, pr$s, mn)[i], pred_max = per(pr$v, pr$s, mx)[i],
                  lln_min = per(l$v, l$s, mn)[i], lln_max = per(l$v, l$s, mx)[i],
                  z_min = per(z$v, z$s, mn)[i], z_max = per(z$v, z$s, mx)[i],
                  zgl_min = per(zg$v, zg$s, mn)[i], zgl_max = per(zg$v, zg$s, mx)[i],
                  predgl_min = per(pg$v, pg$s, mn)[i], predgl_max = per(pg$v, pg$s, mx)[i],
                  llngl_min = per(lg$v, lg$s, mn)[i], llngl_max = per(lg$v, lg$s, mx)[i],
                  stringsAsFactors = FALSE)
  for (e in 1:5) {
    d[[paste0("zeth", e, "_min")]] <- per(ze[[e]]$v, ze[[e]]$s, mn)[i]
    d[[paste0("zeth", e, "_max")]] <- per(ze[[e]]$v, ze[[e]]$s, mx)[i]
  }
  d
}
none <- list(v = numeric(0), s = integer(0))

parts <- list()
if (n > 0) {
  alt <- !is.na(column("alt")) & column("alt") == 1
  si <- !is.na(column("si")) & column("si") == 1
  # the corners of each subject: four ages across the age interval, at both heights
  s <- rep(seq_len(n), each = 8)
  age <- unlist(lapply(seq_len(n), function(i) rep(seq(inp$age_lo[i], inp$age_hi[i], length.out = 4), each = 2)))
  ht <- unlist(lapply(seq_len(n), function(i) rep(c(inp$ht_lo[i], inp$ht_hi[i]) / 100, times = 4)))
  sex <- inp$sex[s]
  eth <- inp$eth[s]
  somat <- function(w, group = eth[w]) list(age = age[w], height = ht[w], gender = sex[w], ethnicity = group)
  somat3 <- function(w) list(age = age[w], height = ht[w], gender = sex[w])
  every <- seq_along(s)
  na <- function(w) rep(NA_real_, length(w))
  # z over the printed value's rounding interval: both ends at every corner
  z_both <- function(fn, w, p, lo, hi, vectors, fixed = list()) {
    k <- length(w)
    list(v = c(vec(fn, k, c(vectors, setNames(list(lo), p)), fixed),
               vec(fn, k, c(vectors, setNames(list(hi), p)), fixed)),
         s = c(s[w], s[w]))
  }

  for (p in spiro_params) {
    y <- column(p)
    hy <- column(paste0(p, "_h"))
    hy[is.na(hy)] <- 0
    pr <- list(v = vec(pred_GLI, length(every), somat(every), list(param = p)), s = s)
    l <- list(v = vec(LLN_GLI, length(every), somat(every), list(param = p)), s = s)
    pg <- list(v = if (has_gl) vec(pred_GLIgl, length(every), somat3(every), list(param = p)) else na(every), s = s)
    lg <- list(v = if (has_gl) vec(LLN_GLIgl, length(every), somat3(every), list(param = p)) else na(every), s = s)
    w <- which(!is.na(y)[s])
    lo <- (y - hy)[s][w]
    hi <- (y + hy)[s][w]
    z <- z_both(zscore_GLI, w, p, lo, hi, somat(w))
    zg <- if (has_gl) z_both(zscore_GLIgl, w, p, lo, hi, somat3(w)) else list(v = c(na(w), na(w)), s = c(s[w], s[w]))
    # alt: the same value under each GLI-2012 ethnic group, to identify a second z column
    wa <- which((!is.na(y) & alt)[s])
    ze <- lapply(1:5, function(e) z_both(zscore_GLI, wa, p, (y - hy)[s][wa], (y + hy)[s][wa],
                                         somat(wa, rep(e, length(wa)))))
    parts[[length(parts) + 1]] <- ranges(seq_len(n), p, pr, l, z, zg, pg, lg, ze)
  }

  for (p in diff_params) {
    y <- column(p)
    hy <- column(paste0(p, "_h"))
    hy[is.na(hy)] <- 0
    pr <- l <- z <- none
    # SI is one setting for a whole call: the subjects in SI units, then the others
    for (in_si in c(TRUE, FALSE)) {
      w <- which((!is.na(y) & si == in_si)[s])
      if (!length(w)) next
      fixed <- list(param = p, SI = in_si)
      pv <- if (has_diff) vec(pred_GLIdiff, length(w), somat3(w), fixed) else na(w)
      lv <- if (has_diff) vec(LLN_GLIdiff, length(w), somat3(w), fixed) else na(w)
      zv <- if (has_diff) z_both(zscore_GLIdiff, w, p, (y - hy)[s][w], (y + hy)[s][w], somat3(w), list(SI = in_si))
            else list(v = c(na(w), na(w)), s = c(s[w], s[w]))
      pr <- list(v = c(pr$v, pv), s = c(pr$s, s[w]))
      l <- list(v = c(l$v, lv), s = c(l$s, s[w]))
      z <- list(v = c(z$v, zv$v), s = c(z$s, zv$s))
    }
    measured <- which(!is.na(y))
    if (length(measured))
      parts[[length(parts) + 1]] <- ranges(measured, p, pr, l, z, none, none, none, rep(list(none), 5))
  }
}
res <- if (length(parts)) {
  d <- do.call(rbind, parts)
  # as before: subjects in input order, each with its parameters in order
  d <- d[order(d$i, match(d$param, c(spiro_params, diff_params))), cols]
  rownames(d) <- NULL
  d
} else
  as.data.frame(setNames(replicate(length(cols), character(0), simplify = FALSE), cols))
write.csv(res, args[2], row.names = FALSE, fileEncoding = "UTF-8")
