# Third-party notices

Zoro bundles or depends on the following third-party software. Each component
keeps its own licence; the notices below are summaries — see the referenced
files for full text.

## Companion (`zoro.exe`, Rust)

| Component | Licence | Source |
| --- | --- | --- |
| `serde` / `serde_json` | MIT OR Apache-2.0 | https://github.com/serde-rs/json |
| `windows-sys` | Apache-2.0 OR MIT | https://github.com/microsoft/windows-rs |
| `windows-link` | Apache-2.0 OR MIT | part of windows-rs |
| `itoa`, `memchr`, `zmij` | MIT OR Apache-2.0 / Unicode-DFS-2016 | respective crates.io pages |
| `proc-macro2`, `quote`, `syn`, `unicode-ident` | MIT OR Apache-2.0 | respective crates.io pages |

Rust standard library: MIT OR Apache-2.0.

## Brain (`zoro-brain`, Python)

| Component | Licence |
| --- | --- |
| Python interpreter (CPython) | PSF-2.0 |
| FastAPI | MIT |
| Starlette | BSD-3-Clause |
| Uvicorn | BSD-3-Clause |
| Pydantic | MIT |
| httpx | BSD-3-Clause |
| Pillow | MIT-CMU |
| openai (Python SDK) | Apache-2.0 |
| sounddevice (optional voice extra) | MIT |
| pytest (dev extra) | MIT |
| setuptools (build) | MIT |

The packaged (frozen) build embeds CPython and the packages above; the full
per-package SBOM with exact versions is generated at packaging time into
`dist/sbom.txt` and shipped next to the installer.

## Fonts and assets

The pet sprites and fonts are generated in code by Zoro itself (see `src/sprites.rs`
and `src/font.rs`); no third-party font or image files are bundled.

## Windows components used (not bundled)

WinHTTP, user32, GDI, and DPAPI (crypt32) are part of Windows and are used at
runtime, not redistributed.