# Third-party notices

## Python packages at run time

The keeper and ghosts install these packages from [uv.lock](uv.lock), including indirect dependencies.
The licence identifiers come from the installed distributions. The source repository contains no copies of these packages.

| Package | Version | Licence |
| --- | --- | --- |
| aiosqlite | 0.22.1 | MIT |
| annotated-doc | 0.0.7 | MIT |
| annotated-types | 0.8.0 | MIT |
| anyio | 4.16.0 | MIT |
| certifi | 2026.11.20 | MPL-2.0 |
| click | 8.5.1 | BSD-3-Clause |
| fastapi | 0.168.5 | MIT |
| h11 | 0.16.0 | MIT |
| httpcore | 1.0.9 | BSD-3-Clause |
| httpx | 0.29.0 | BSD-3-Clause |
| icalendar | 7.3.3 | BSD-2-Clause |
| idna | 3.22 | BSD-3-Clause |
| opentelemetry-api | 1.46.2 | Apache-2.0 |
| pydantic | 2.14.4 | MIT |
| pydantic-core | 2.50.5 | MIT |
| pydantic-settings | 2.16.4 | MIT |
| python-dateutil | 4.0.0 | BSD-3-Clause |
| python-dotenv | 1.2.5 | BSD-3-Clause |
| starlette | 1.11.2 | BSD-3-Clause |
| typing-extensions | 4.16.0 | PSF-2.0 |
| typing-inspection | 0.4.5 | MIT |
| tzdata | 2026.6 | Apache-2.0 |
| uvicorn | 0.58.0 | BSD-3-Clause |

The certifi distribution includes Mozilla certificate data under MPL-2.0.
The python-dateutil licence also covers some contributions under Apache-2.0.

## Font

[Ultra Regular](packages/keeper/src/keeper/adapters/web/static/fonts/ultra.woff2), version 1.001,
is copyright © 2010 Brian J. Bonislawsky DBA Astigmatic (AOETI).
We converted the [Google Fonts TrueType file](https://github.com/google/fonts/tree/main/apache/ultra)
to WOFF2. The [Apache License 2.0](packages/keeper/src/keeper/adapters/web/static/fonts/LICENSE.txt) applies.

## Linux programs

[The installer](scripts/install_release.sh) uses the distribution's packages on the ghost template.
The distribution selects the versions. We do not ship either program.

- [bubblewrap](https://github.com/containers/bubblewrap/blob/v0.11.1/bubblewrap.c) isolates commands.
  The tested version was 0.11.1 (LGPL-2.0-or-later).
- [poppler-utils](https://packages.debian.org/sid/poppler-utils) supplies
  [pdftotext](https://github.com/tsdgeos/poppler_mirror/blob/master/utils/pdftotext.cc)
  for PDF attachments (GPL-2.0-or-later).
  For both packages, see the installed copyright files under `/usr/share/doc` for the terms of the exact build.

## Original media

We made the [house pictures](packages/keeper/src/keeper/adapters/web/static/house/),
[interface sounds](packages/keeper/src/keeper/adapters/web/static/sound/) and video music
for Yet to Come with ChatGPT. We synthesised the sounds and music without samples.

## Parallel test runner

pytest-xdist and its dependency execnet are used for development under the MIT license. [pytest-xdist license](https://github.com/pytest-dev/pytest-xdist/blob/master/LICENSE) · [execnet license](https://github.com/pytest-dev/execnet/blob/master/LICENSE)
