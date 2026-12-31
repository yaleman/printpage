# printpage

Small FastAPI app for generating label PDFs and sending them to a Brother label printer through CUPS.

It may have gotten a little out of hand.

## Requirements

- Linux
- CUPS running locally
- A configured printer queue
- Required CUPS commands available in `PATH` or at their system locations:
  - `lp`
  - `lpstat`
  - `lpoptions`

## Running On macOS

macOS is useful for local development, but the deployed target is still Linux.

Install the Homebrew system dependency first:

```sh
brew install pygobject3
```

Then install Python dependencies and start the app:

```sh
uv sync
uv run uvicorn printpage:app --host 0.0.0.0 --port 8000
```

## Running

Install dependencies with `uv`, then run the app with Uvicorn:

```sh
uv run uvicorn printpage:app --host 0.0.0.0 --port 8000
```

## Browser Tests

Install the browser once before running the Playwright regression:

```sh
pnpm exec playwright install chromium
```

Then run the browser test directly or through the normal check pipeline:

```sh
pnpm test:playwright
mise check
```

## Running With Docker

Build and run the local container with `mise`:

```sh
mise run run_container
```

Or run the equivalent Docker commands directly:

```sh
docker build -t printpage:local .
docker run --rm -it -p 8000:8000 printpage:local
```

This container is aimed at local app startup and PDF preview. Real printer administration still depends on CUPS access and `sudo /usr/sbin/lpadmin` in the runtime environment.

The Docker image now also starts a local CUPS daemon and seeds a file-backed fake `Brother_QL700` queue for integration testing. Print jobs written inside the container are sent to `/tmp/printpage-jobs/label-output.pdf` by default.

## Rendering Notes

Label rendering is documented in [docs/dynamic-fitting.md](docs/dynamic-fitting.md).

Dynamic rows are fitted server-side before `templates/labels/label.html` is rendered to PDF. The fitting code uses WeasyPrint layout metrics, not browser measurement or Pillow, so preview PDFs and real print PDFs use the same font selection, CSS units, bold weight, and italic face.

## Printer Administration

The application reads CUPS queue options and the actual PPD's paper dimensions
and imageable area. It submits each job with an explicitly advertised
`PageSize` key and portrait feed orientation; the prepared PDF rotates artwork
as needed. Queue defaults are **not** changed per print. The preview uses the
same physical dimensions and margins as a registered form, and identifies an
estimated or design-only preview when the driver cannot be verified.

Brother's Linux driver distinguishes die-cut labels (`62x29`, `62x100`) from
continuous roll stock (`62X1`, custom `BrL…` keys). A numeric size such as
`62x15` is not a valid arbitrary media key for its fixed-size PPD and can
silently produce a 100 mm label. The supported procedure is
[Brother's paper-size tool](https://support.brother.com/g/b/sp/faqend.aspx?c=au&faqid=faqp00100409_000&lang=en&prod=lpql700eas).
The QL-700 [specifications](https://support.brother.com/g/b/spec.aspx?c=au&lang=en&prod=lpql700eas)
limit printing width to 59 mm and length to 12.7–1000 mm.

### Automatic continuous media registration

For the existing `Brother_QL700` queue only, install
`scripts/printpage-register-media` as root-owned
`/usr/local/sbin/printpage-register-media` (0755), outside the application
service's writable directory. Give the dedicated service account narrowly
scoped passwordless access to that helper, **not** the vendor tool or a shell:

```sudoers
printpage ALL=(root) NOPASSWD: /usr/local/sbin/printpage-register-media
```

The helper accepts exactly two integer arguments (a supported roll width and
13–1000 mm feed length); it does not accept a queue or media name. It validates
the live driver and root-owned, non-group/world-writable inputs, takes an
exclusive lock, uses the installed Brother tool in a private Linux mount
namespace, and atomically installs only verified media data. This avoids the
vendor tool's permissive file modes on the live system. The VM must permit
private mount namespaces and the driver data directory must be root-owned and
0755, data files not group/world-writable. Deploy this through the host's
configuration management system and verify the printer remains functional.

The app registers only on explicit Print, and only if the exact size is
missing; it then re-reads CUPS options and the PPD, and aborts on any failure.
No print is sent without an exact registered form. Existing named forms
require no privileged action. Fixed/die-cut stock and other queues never
trigger automatic registration. No service restart or background jobs are
created by the helper.
