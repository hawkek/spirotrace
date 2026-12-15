# spirotrace

**Traceable extraction of lung function data from printed and scanned reports.**

> Status: early development. There is no usable release yet. The commands `init`, `run`, `review` and `export` work in the development study; reading reports needs a layout reader, and the study's two are site-specific and not in this repository. The extraction error rate has not yet been measured against a manual reference sample.

## Statement of need

Lung function results (spirometry, lung volumes, gas transfer) often reach researchers only as printed or scanned PDF reports, not as structured data. Typing them by hand is slow and error-prone, and generic PDF or OCR extraction gives values with no indication of which ones are wrong.

spirotrace turns such reports into an audited, analysis-ready dataset. It is built so that the error rate can be measured:

- **Extraction.** A layout reader (a Python module named in the project's settings) reads the tables and text of each report, using the package's shared reading tools. An optional second OCR reading of each value is compared with the first.
- **Auditability.** Every value keeps its raw text, its position on the page, how it was read, and every human correction made to it (who, when, before, after). Corrections are added to a log and never overwrite what was read.
- **Physiology-informed checks.** Values are checked against each other and against reference equations (for example, the printed z-score against a GLI recalculation, FEV1/FVC against FEV1 and FVC, LLN against the sign of the z-score), so errors that look like plausible numbers can still be caught.
- **Local review.** A page in your browser lists the problems found, shows each one on the report page, and records the answers.
- **Measured reliability (in progress).** The package can draw a reference sample and write blinded coding workbooks. Comparing the coded values with the extraction (accuracy, flag sensitivity, silent errors) is still to come.
- **Local by default.** Everything runs on the user's machine. Nothing is uploaded; there is no telemetry.

Similar tools exist ([PFT-Extractor](https://github.com/lindseyboulet/PFT-Extractor), an R app for Vmax reports; [pft-extractor](https://github.com/Automate-Medical/pft-extractor), a cloud pipeline using Amazon Textract). Neither describes validation of the extracted values or detection of extraction errors.

## What works now

| Command | What it does |
| --- | --- |
| `spirotrace init <folder>` | Creates a study project folder with a settings file (`spiro.toml`) |
| `spirotrace run` | Reads and checks every PDF in `reports/` |
| `spirotrace review` | Opens the review screen, served on your own computer only |
| `spirotrace export` | Applies the review answers and writes the dataset (CSV and Excel), a data dictionary and a QC report with the distribution of each variable |

Derived variables (ATS/ERS 2022 pattern, severity, PRISm, bronchodilator response) are worked out after review, from the reviewed values. Two outside programs are optional: R with [rspiro](https://cran.r-project.org/package=rspiro) for the GLI recalculation, and Tesseract for the second OCR reading.

## Still to come

- Comparison with the manual reference sample.
- A layout reader in the package, and templates for adding your own layouts.
- A first release on PyPI, with fuller documentation.
- Later: installers for non-programmers, a template editor, further OCR engines.

## Data protection

spirotrace is meant for clinical reports. Please:

- **never** attach a report, a screenshot of one, or extracted values to an issue or pull request;
- describe layout problems in words instead (see [CONTRIBUTING.md](CONTRIBUTING.md));
- check that your ethics and data-access approvals cover your use.

Outputs written to a project's `share/` folder are masked or aggregate by default. Whether any file may be shared is a decision for your study's governance, not something the software can certify.

## Installation

There is no usable release yet; the `spirotrace` package on PyPI (0.0.1) only holds the name. To try the current code, use Python 3.11 or later and install from GitHub:

```
python -m pip install "https://github.com/hawkek/spirotrace/archive/refs/heads/main.zip"
```

`spirotrace run` stops with a message until `spiro.toml` names a layout reader.

If someone has given you a dataset made with spirotrace, [docs/guide-for-researchers.md](docs/guide-for-researchers.md) says how to read it and how to install the code from GitHub to look at the report pages yourself.

## Documentation

- [Guide for researchers given a dataset](docs/guide-for-researchers.md)
- [Changelog](CHANGELOG.md)
- [Contributing](CONTRIBUTING.md)
- [Design of the stored files, export and review](docs/plan-store-export-review.md)
- [Evaluation analysis plan (draft)](docs/analysis-plan.md)

## Citation

See [CITATION.cff](CITATION.cff). A software paper is planned.

## Licence

Not chosen yet (an OSI-approved permissive licence is intended). Until one is added, no licence to reuse the code is given.
