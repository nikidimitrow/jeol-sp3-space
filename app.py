# SPDX-FileCopyrightText: 2026 nikidimitrow
# SPDX-License-Identifier: GPL-3.0-or-later
"""Gradio page around convert.py. Run it with `python app.py`."""

import atexit
import contextlib
import html
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

# Uploads and results live in one folder that only this process uses. It has to be set before
# gradio is imported, and it is deleted when the server stops.
CACHE = Path(tempfile.mkdtemp(prefix="jeol-space-")).resolve()
os.environ["GRADIO_TEMP_DIR"] = str(CACHE)
atexit.register(shutil.rmtree, CACHE, ignore_errors=True)

import gradio as gr  # noqa: E402

import convert as cv  # noqa: E402

KEEP_SECONDS = 15 * 60          # unused uploads and results are deleted after this time
SWEEP_SECONDS = 60
REPO = "https://github.com/nikidimitrow/jeol-sp3-export"
TAG = json.loads((cv.EXPORTER_DIR / "VENDOR.json").read_text(encoding="utf-8"))["tag"]
DOI = "https://doi.org/10.5281/zenodo.25277275"
ARTICLE = "https://huggingface.co/datasets/nikidimitrow/jeol-sp3-synthetic"
COLLECTION = "https://hf.co/collections/nikidimitrow/jeol-sem-eds-sp3"
ISSUE = "https://github.com/hyperspy/rosettasciio/issues/501"

INTRO = f"""
# JEOL SEM-EDS session to open formats

Converts one JEOL Analysis Station session (JED-2300, "2003" record layout: one `.asw` project with its `.SP3`
spectra and `.BMP` image) to EMSA/MAS `.msa`, CSV, TIFF and JSON, and checks the result.
It runs [jeol-sp3-export {TAG}]({REPO}/tree/{TAG}) without changes.
"""

NOTICE = f"""
<div class="notice">
<strong>Your files go to a public server.</strong>
The results contain the operator name, the instrument name and the original file names.
Do not upload data that you are not allowed to share. For confidential data, run
<a href="{REPO}#use" target="_blank" rel="noopener">the same program on your own computer</a>.
<br>The upload is deleted as soon as the conversion ends. An upload that is not converted, and the result ZIP,
are deleted after about {KEEP_SECONDS // 60} minutes.
</div>
"""

ABOUT = f"""
**What to upload.** A ZIP of one session folder. It must contain exactly one `.asw` file, with the `.SP3` and `.BMP`
files in the subfolders where Analysis Station put them. `img.txt` and `pnu.bmp` from the microscope are used for
extra checks if they are there. Limits: {cv.MAX_ZIP_BYTES // cv.MB} MB as a ZIP, {cv.MAX_UNPACKED_BYTES // cv.MB} MB
unpacked, {cv.MAX_ENTRIES} entries, {cv.MAX_SECONDS} seconds.

**Expectations file (optional).** Values that you know from outside the files, for example the accelerating voltage or
the X-ray lines that must be present. The checks that need them are `SKIPPED` without it.
See the [format]({REPO}#expectations-file).

**What the exit code means**

| Exit code | Meaning |
|---|---|
| 0 | no mandatory check failed (look at the `SKIPPED` and `WARN` lines too) |
| 1 | **not validated**: at least one mandatory check failed |
| 2 | **could not be decoded**: an input is damaged, unknown or missing, or the expectations file is invalid |

**Background.** [Reading JEOL JED-2300 .SP3 EDS spectra]({ARTICLE}) describes the file format;
[JEOL SEM-EDS (.SP3)]({COLLECTION}) collects the related Hugging Face resources;
[hyperspy/rosettasciio#501]({ISSUE}) is the reader bug that the exporter works around;
cite the exporter via Zenodo DOI [10.5281/zenodo.25277275]({DOI}).

**License.** GPL-3.0-or-later, because the exporter imports rosettasciio (GPL-3.0-or-later). The source of this page is
in the *Files* tab of the Space. There is no warranty. Not affiliated with JEOL.
"""

CSS = """
.notice, .outcome { border-left: 6px solid; border-radius: 4px; padding: 12px 16px; line-height: 1.5;
    color: var(--body-text-color); background: var(--background-fill-secondary); }
.notice { border-color: #d97706; }
.notice a { padding: 0 !important; }
.outcome { border-color: #6b7280; }
.outcome.ok { border-color: #15803d; }
.outcome.not_validated, .outcome.not_decoded, .outcome.stopped { border-color: #b91c1c; }
.outcome .title { font-size: 1.25em; font-weight: 600; }
.outcome .counts { display: flex; flex-wrap: wrap; gap: 8px 28px; margin-top: 10px; }
.outcome .counts b { font-size: 1.4em; font-variant-numeric: tabular-nums; margin-right: 6px; }
.preview-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 16px; margin-top: 4px; }
.preview-card { border: 1px solid var(--border-color-primary); border-radius: 6px; padding: 12px;
    background: var(--background-fill-secondary); color: var(--body-text-color); }
.preview-head { font-weight: 600; font-size: 0.95em; margin-bottom: 8px; }
.preview-card img, .preview-card svg { display: block; width: 100%; height: auto; border-radius: 4px; }
.preview-cap { font-size: 0.85em; opacity: 0.8; margin-top: 8px; }
.preview-legend { display: flex; flex-wrap: wrap; gap: 6px 14px; font-size: 0.85em; margin-top: 8px; }
.preview-legend span { display: inline-flex; align-items: center; gap: 6px; }
.preview-legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; }
.scan-card { border: 1px solid var(--border-color-primary); border-radius: 6px; padding: 12px 16px; margin-top: 4px;
    background: var(--background-fill-secondary); color: var(--body-text-color); line-height: 1.5; }
.scan-head { font-weight: 600; font-size: 0.98em; }
.scan-sub { font-size: 0.84em; opacity: 0.78; margin: 2px 0 10px; }
.scan-point { border-top: 1px solid var(--border-color-primary); padding: 8px 0; }
.scan-point:first-of-type { border-top: none; padding-top: 2px; }
.scan-pt-head { font-size: 0.92em; margin-bottom: 4px; }
.scan-pt-rep { opacity: 0.8; margin-left: 8px; font-size: 0.92em; }
.scan-hit { margin: 3px 0 3px 4px; font-size: 0.9em; }
.scan-badge { display: inline-block; font-size: 0.75em; font-weight: 700; padding: 1px 6px; border-radius: 3px;
    margin-right: 6px; vertical-align: middle; color: #ffffff; }
.scan-badge.high { background: #b91c1c; }
.scan-badge.medium { background: #b45309; }
.scan-badge.artifact { background: #4b5563; }
.scan-note { opacity: 0.8; font-size: 0.88em; margin-left: 6px; }
.scan-art { font-size: 0.84em; opacity: 0.78; margin: 4px 0 0 4px; }
.scan-clean { font-size: 0.88em; opacity: 0.78; margin: 2px 0 0 4px; }
"""

TITLES = {
    cv.OK: ("Exit code 0: no mandatory check failed", ""),
    cv.NOT_VALIDATED: ("Exit code 1: NOT VALIDATED",
                       "At least one mandatory check failed. Read the FAIL rows before you use any of these files."),
    cv.NOT_DECODED: ("Exit code 2: COULD NOT BE DECODED",
                     "The session was not converted. The ZIP holds the report and whatever was written before "
                     "the stop. Use it only to find the cause."),
    cv.STOPPED: ("Stopped: no result", "Nothing was converted."),
}
WAITING = '<div class="outcome">No conversion yet.</div>'


def outcome_html(status, title, text="", counts=None):
    tiles = "".join(f"<span><b>{counts[k]}</b>{k}</span>" for k in cv.STATUSES) if counts else ""
    return (f'<div class="outcome {status}"><div class="title">{html.escape(title)}</div>{html.escape(text)}'
            + (f'<div class="counts">{tiles}</div>' if tiles else "") + "</div>")


def new_folder():
    """A folder with a random name inside the cache: gradio may serve files from it, sweep() deletes them."""
    return Path(tempfile.mkdtemp(dir=CACHE))


def discard(*uploads):
    for upload in uploads:
        path = Path(upload).resolve() if upload else CACHE
        if CACHE in path.parents:
            path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):      # not empty, or gone already
                path.parent.rmdir()


def sweep():
    """
    Delete everything in the cache that nobody has touched for KEEP_SECONDS. Gradio's own `delete_cache` is
    not enough: it does not know the partial file of an upload that was broken off.
    """
    limit = time.time() - KEEP_SECONDS
    for path in sorted(CACHE.rglob("*"), reverse=True):     # files before their folder
        with contextlib.suppress(OSError):
            info = path.lstat()
            if max(info.st_mtime, info.st_ctime) < limit:
                path.rmdir() if path.is_dir() else path.unlink()


def sweep_forever():
    while True:
        time.sleep(SWEEP_SECONDS)
        with contextlib.suppress(OSError):      # a folder that disappears meanwhile must not end this thread
            sweep()


def show(outcome, message="", checks=(), report="", archive=None, preview="", scan=""):
    """Values for all output components; both file inputs are emptied, their files are gone."""
    return [
        outcome,
        gr.update(value=message, visible=bool(message)),
        gr.update(value=str(archive) if archive else None, visible=archive is not None),
        gr.update(value=list(checks), visible=bool(checks)),
        gr.update(value=report, visible=bool(report)),
        gr.update(value=preview, visible=bool(preview)),
        gr.update(value=scan, visible=bool(scan)),
        None,
        None,
    ]


def on_convert(upload, expect):
    if not upload:
        return show(outcome_html("", "Choose a ZIP file first"))
    results, r = new_folder(), None
    try:
        r = cv.convert(Path(upload), Path(expect) if expect else None, results)
        title, text = TITLES[r.status]
        if r.status == cv.NOT_DECODED and r.message.startswith("invalid expectations file"):
            title, text = "Exit code 2: the expectations file is invalid", "The session was not converted."
        elif r.status == cv.OK and r.counts and r.counts["SKIPPED"]:
            text = f"{r.counts['SKIPPED']} check(s) did not run and do not count as passed."
        return show(outcome_html(r.status, title, text, r.counts), r.message, r.checks, r.report, r.archive,
                    r.preview, r.scan)
    except cv.Rejected as e:
        return show(outcome_html("stopped", "Upload rejected", str(e)))
    except FileNotFoundError:
        return show(outcome_html("stopped", "The upload has expired", "Upload the file again."))
    except Exception as e:  # noqa: BLE001 - a traceback in the server log could contain file names
        print(f"internal error: {type(e).__name__}", file=sys.stderr)
        return show(outcome_html("stopped", "Internal error", "Nothing was converted."))
    finally:
        discard(upload, expect)
        if r is None or r.archive is None:
            shutil.rmtree(results, ignore_errors=True)


def on_example():
    zip_path, expect_path = cv.write_example(new_folder())
    return str(zip_path), str(expect_path)


with gr.Blocks(title="JEOL SEM-EDS session to open formats", analytics_enabled=False) as demo:
    gr.Markdown(INTRO)
    gr.HTML(NOTICE)
    with gr.Row():
        with gr.Column(scale=2):
            upload = gr.File(label="Session folder as a ZIP file", file_types=[".zip"], height=150)
            expect = gr.File(label="Expectations file (optional)", file_types=[".json"], height=150)
            with gr.Row():
                convert_button = gr.Button("Convert", variant="primary", scale=2, min_width=100)
                example_button = gr.Button("Load synthetic example", scale=3, min_width=200)
        with gr.Column(scale=3):
            outcome = gr.HTML(WAITING)
            archive = gr.File(label="Result", interactive=False, visible=False)
    preview = gr.HTML(visible=False)
    scan = gr.HTML(visible=False)
    message = gr.Code(label="Message from the exporter", language=None, interactive=False, wrap_lines=True,
                      visible=False)
    checks = gr.Dataframe(label="Checks that failed, warned or did not run", datatype="str", interactive=False,
                          headers=["status", "group", "check", "expected", "observed", "note"], wrap=True,
                          column_widths=["9%", "15%", "26%", "20%", "20%", "10%"], visible=False)
    report = gr.Code(label="Full report", language=None, interactive=False, max_lines=30, visible=False)
    with gr.Accordion("What to upload, exit codes, license", open=False):
        gr.Markdown(ABOUT)

    convert_button.click(on_convert, [upload, expect],
                         [outcome, message, archive, checks, report, preview, scan, upload, expect],
                         api_visibility="private", concurrency_limit=2)
    example_button.click(on_example, None, [upload, expect], api_visibility="private", concurrency_limit=2)

demo.queue(max_size=20)

# run_history would keep the results in the visitor's browser; enable_monitoring would publish usage data.
LAUNCH = dict(css=CSS, max_file_size=cv.MAX_ZIP_BYTES, show_error=False, run_history=False, enable_monitoring=False,
              footer_links=["gradio"])


def main():
    threading.Thread(target=sweep_forever, daemon=True).start()
    demo.launch(**LAUNCH)


if __name__ == "__main__":
    main()
