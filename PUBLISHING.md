# Publishing this Space

State on 2026-12-15: the Space https://huggingface.co/spaces/nikidimitrow/jeol-sp3-export and this repository are public.
Sections 2 and 3 are done and stay here as a record of how it was set up. Section 4 is a proposal. This file is for the
maintainer and is left out of the upload to Hugging Face.

## 1. Where it runs

Decided: a Gradio Space on `cpu-basic` in a PRO account.

- PRO ($9 per month) is needed because "Gradio and Docker Spaces run on compute and require a paid plan to create"
  ([Spaces overview](https://huggingface.co/docs/hub/spaces-overview)). The hardware itself has no hourly cost.
- `cpu-basic`: 2 vCPU, 16 GB of memory, 50 GB of disk that is lost at a restart. The Space sleeps after 48 hours without
  visitors and starts again with the next one.
- What the app needs: about 1 second and well under 1 GB for the synthetic session. At most two conversions run at the
  same time, each limited to 3 GB and 120 seconds.
- Not chosen: a [static Space](https://huggingface.co/docs/hub/spaces-sdks-static) that runs the exporter in the visitor's
  browser. It is free and uploads would never leave the visitor's computer, but it needs a new front end and a WebAssembly
  build of rosettasciio.

## 2. Test on Linux

Spaces run on Linux. `.github/workflows/space.yml` runs the tests on Linux and Windows; both passed on 2026-12-15. One
difference stays: Hugging Face turns on Gradio's server-side rendering (`GRADIO_SSR_MODE`), and the tests run without it.

Before every push: run the tests, and check that no value from real measurement data is in the files. The tests and the
example use synthetic data only.

The repository started as private and was made public after the tests had passed:

```powershell
git init -b main
git config user.name nikidimitrow
git config user.email 10328871+nikidimitrow@users.noreply.github.com
git add -A
git commit -m "JEOL SEM-EDS converter Space"
gh repo create nikidimitrow/jeol-sp3-space --private --source . --push
gh run watch
```

## 3. Publish the Space

In PowerShell, in this folder, after the Ubuntu job is green. `hf auth login` asks for a token that you create at
https://huggingface.co/settings/tokens. `hf upload` does not use your git e-mail address.

```powershell
py -m pip install -U huggingface_hub
hf auth login
hf repos create nikidimitrow/jeol-sp3-export --type space --space-sdk gradio --flavor cpu-basic --private
hf upload nikidimitrow/jeol-sp3-export . . --type space --exclude "PUBLISHING.md" --exclude ".git*" --exclude "*__pycache__*" --exclude ".pytest_cache/*" --exclude ".venv/*" --exclude "venv/*" --commit-message "First version"
```

Then, at https://huggingface.co/spaces/nikidimitrow/jeol-sp3-export:

1. Wait until the build is done (tab *Logs*).
2. Press *Load synthetic example*, then *Convert*: exit code 0, 83 PASS, 0 WARN, 1 SKIPPED, 0 FAIL. Download the ZIP.
3. Upload a ZIP with one changed byte in an `.SP3` file: exit code 2 with "at offset 0x...".
4. Look at the container log: it must not contain a file name.
5. Check on the live Space that a result ZIP and an unused upload are deleted after about 15 minutes.
6. *Settings*: change the visibility to public. The app needs no secrets and no variables.
7. Make the GitHub repository public, and link the Space from the README of jeol-sp3-export and from the dataset card.

To take it offline: *Settings*, *Pause this Space*, or make it private again.

## 4. Keep it in sync with GitHub (proposal)

**One source.** The GitHub repository `nikidimitrow/jeol-sp3-space` holds this folder. The Space is only a copy of it
and is never edited on Hugging Face. Commits use the GitHub noreply address, as in jeol-sp3-export.

**The exporter stays pinned.** `vendor/` is a copy of one tag, recorded by commit and SHA-256. A new release of the
exporter changes nothing here until someone runs

```powershell
python tools/vendor_exporter.py TAG
python -m pytest
```

and commits the result. An automatic update on every push to jeol-sp3-export is not a good idea: an untested exporter
would go live, and the fix for rosettasciio is tied to one version of it.

**The upload is automatic after the tests.** Recommended: a
[Trusted Publisher](https://huggingface.co/docs/hub/trusted-publishers), so that no token is stored. After section 3, open
*Settings*, *Trusted Publishers* of the Space and add: provider GitHub Actions, `repository` =
`nikidimitrow/jeol-sp3-space`, `branch` = `main`, `workflow` = `space.yml`. Then add this job to `.github/workflows/space.yml`:

```yaml
  publish:
    needs: test
    if: github.event_name == 'push' && github.ref == 'refs/heads/main'
    runs-on: ubuntu-latest
    permissions:
      contents: read
      id-token: write
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-python@v7
        with:
          python-version: "3.13"
      - run: python -m pip install "huggingface_hub>=1.19.0"
      - env:
          HF_OIDC_RESOURCE: spaces/nikidimitrow/jeol-sp3-export
        run: >
          hf upload nikidimitrow/jeol-sp3-export . . --type space --delete "*"
          --exclude ".git*" --exclude "PUBLISHING.md"
          --commit-message "Sync ${GITHUB_SHA::7}"
```

**Alternative with a secret.** You create a *fine-grained* token with write access to this one Space at
https://huggingface.co/settings/tokens, and store it yourself as the GitHub Actions secret `HF_TOKEN`. In the job,
replace the `HF_OIDC_RESOURCE` line with `HF_TOKEN: ${{ secrets.HF_TOKEN }}` and remove `id-token: write`. The official
action [`huggingface/hub-sync`](https://huggingface.co/docs/hub/spaces-github-actions) also works with that secret, but
it would copy this file too. A stored token works until you revoke it.

## 5. Known limits

- A point label that cannot be part of a file name, such as `1/2` or `12:30`, ends with exit code 2 and a message that
  names the label. The exporter is meant to work like this since 1.1.1. Never go back to 1.1.0 here: its changelog says
  not to use it on files from other people.
- Text in the `.asw` and `.SP3` files must be UTF-8 or Shift-JIS, so Japanese names work. Windows Cyrillic ends with exit
  code 2 or, rarely, gives wrong characters ("Limits" in the README of jeol-sp3-export). The same two encodings are
  understood for names in a ZIP that has no UTF-8 marker.
- File names in the ZIP must match the names in the `.asw` project in upper and lower case.
- The limits on size and time are for one request. There is no limit per visitor; at most 20 requests wait in the queue.
