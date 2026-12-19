# Third-party notices

The `nas-file-indexer` project itself is licensed under the MIT License; see
[`LICENSE`](LICENSE).

The published container image is based on `debian:bookworm-slim` and installs
Debian packages (`plocate` and `python3`). Those components remain under their
own licenses and are redistributed unmodified by the image build:

- **plocate** — Copyright 2020 Steinar H. Gunderson and contributors; GPL-2+
  (some files GPL-2). Upstream: <https://plocate.sesse.net/>. Debian source
  package: `plocate` (available from the Debian archive and
  <https://sources.debian.org/src/plocate/>). The image retains the Debian
  copyright file at `/usr/share/doc/plocate/copyright` and GPL text at
  `/usr/share/common-licenses/GPL-2`.
- **Debian base image packages, including Python 3** — their Debian copyright
  files are retained under `/usr/share/doc/` in the image.

No warranty is provided for third-party components; refer to their respective
licenses for the full terms and source availability.
