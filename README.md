---
title: JEOL SP3 Export
emoji: 🔬
colorFrom: blue
colorTo: gray
sdk: gradio
sdk_version: 6.33.0
python_version: "3.13"
app_file: app.py
license: gpl-3.0
short_description: Convert a JEOL SEM-EDS session to open formats
suggested_hardware: cpu-basic
datasets:
  - nikidimitrow/jeol-sp3-synthetic
tags:
  - microscopy
  - sem-eds
  - jeol
  - spectroscopy
---

# JEOL SEM-EDS session to open formats

A small web page around [jeol-sp3-export](https://github.com/nikidimitrow/jeol-sp3-export). Upload a ZIP of one JEOL
Analysis Station session (JED-2300, "2003" record layout: one `.asw` project with its `.SP3` spectra and `.BMP` image)
and get EMSA/MAS `.msa`, CSV, TIFF and JSON files back, with the result of every check, an inline SEM/spectra preview,
and an experimental physical residual scan for unquantified elements and pile-up/Si-escape artifacts.

> **Uploads go to a public server.** The results contain the operator name, the instrument name and the original
> file names. Do not upload data that you are not allowed to share. For confidential data, run
> [the same program](https://github.com/nikidimitrow/jeol-sp3-export#use) on your own computer.

- Source code and tests: [jeol-sp3-space](https://github.com/nikidimitrow/jeol-sp3-space) on GitHub. This Space is updated from there
  after the tests have passed; please report problems there.
- The exporter in `vendor/` is an unchanged copy of a tagged release; `VENDOR.json` has the tag, commit and SHA-256.
- Cite the exporter (Zenodo, all versions): [10.5281/zenodo.25277275](https://doi.org/10.5281/zenodo.25277275)
- File format: [Reading JEOL JED-2300 `.SP3` EDS spectra](https://huggingface.co/datasets/nikidimitrow/jeol-sp3-synthetic)
- Hugging Face collection: [JEOL SEM-EDS (.SP3)](https://hf.co/collections/nikidimitrow/jeol-sem-eds-sp3)
- The reader bug it works around: [hyperspy/rosettasciio#501](https://github.com/hyperspy/rosettasciio/issues/501)

## Result

| Exit code | Meaning | Name of the ZIP |
|---|---|---|
| 0 | no mandatory check failed (look at `SKIPPED` and `WARN` too) | `jeol-export.zip` |
| 1 | **not validated**: at least one mandatory check failed | `jeol-export-NOT-VALIDATED.zip` |
| 2 | **could not be decoded**: an input is damaged, unknown or missing, or the expectations file is invalid | `jeol-export-NOT-DECODED.zip` |

## What happens to an upload

- Every conversion has its own temporary folder, which is deleted when the conversion ends, together with the upload.
- An upload that is not converted, and the result ZIP, are deleted after about 15 minutes.
- The app writes no file names or contents to the server log. Run history and usage statistics of Gradio are off.
- The ZIP is refused if it contains absolute paths, `..`, links, duplicate names, a password, or no or several
  `.asw` files.

| Limit | Value |
|---|---|
| ZIP file | 50 MB |
| Unpacked | 200 MB, 500 entries |
| Conversion | 120 seconds, 3 GB of memory, 500 MB of output |

The limits are constants at the top of `convert.py`.

## Run it on your own computer

Python 3.11 or newer:

```
python -m pip install -r requirements-dev.txt
python app.py
python -m pytest
```

The tests use synthetic files only. To move to another release of the exporter, run
`python tools/vendor_exporter.py TAG` and then the tests.

## License

Copyright (C) 2026 nikidimitrow. GPL-3.0-or-later, see [LICENSE](LICENSE): this Space distributes and runs
jeol-sp3-export, which imports rosettasciio (both GPL-3.0-or-later). `eds_scan/` and
`vendor/jeol-sp3-export/tests/synthetic_session.py` are Apache-2.0, see
[Apache-2.0](vendor/jeol-sp3-export/LICENSES/Apache-2.0.txt). Not affiliated with JEOL.
