# Backend image third-party notices

The Media-Helper backend application code is licensed under the MIT License;
the complete text is in `LICENSE` in this directory and in the image at
`/usr/share/licenses/media-helper/LICENSE`.

The backend image also contains software under licenses different from MIT.
The image includes a build-specific package inventory and copies available
license texts to `/usr/share/licenses/media-helper/python/` and
`/usr/share/licenses/media-helper/system/`. Installed OS package versions are
recorded in `system/PACKAGES.txt`. The exact FFmpeg version and configuration
used by the image are recorded in `/usr/share/licenses/media-helper/ffmpeg-build.txt`.

## Components requiring particular attention

- **Mutagen** is used by the music-renaming code and is licensed under GPL-2.0
  or later. Its corresponding source is available from
  <https://github.com/quodlibet/mutagen>; use the version in
  `python/PACKAGE-LICENSES.md` to identify the matching release. The image
  contains the package license text when supplied by the distribution.
- **FFmpeg** is Debian's `ffmpeg` package on every architecture, built with
  `--enable-gpl`, so the FFmpeg libraries are distributed under GPL-2.0 or
  later. Its codec libraries (x264, x265, SVT-AV1, libvpx, ...) and the GPU
  drivers (Mesa VAAPI drivers; on amd64 Intel's iHD/i965 VAAPI drivers and
  the oneVPL runtime) are separate Debian packages, each with its copyright
  file under `system/`. The version and build configuration are recorded in
  `ffmpeg-build.txt`; the matching source for every Debian package is at
  <https://sources.debian.org/> (or via `apt-get source <package>=<version>`).
  FFmpeg's licensing guidance is at <https://ffmpeg.org/legal.html>.
- **CPython** (the Python interpreter) is built from source by the base image
  rather than installed as an OS or pip package. Its version and PSF license
  text are recorded in `python/PACKAGE-LICENSES.md` and `python/CPython-<version>/`.
- **Deno** (`/usr/local/bin/deno`, the JavaScript runtime yt-dlp uses for
  YouTube's challenges) is the official static binary from the
  `denoland/deno:bin` image, licensed under MIT; it bundles V8 and other
  third-party components. Licenses and source:
  <https://github.com/denoland/deno> (see `LICENSE.md` and the release matching
  `deno --version`).
- The remaining Python and operating-system packages are listed in the
  generated image inventory; retain the corresponding notices when copying
  or redistributing the image.

This file is a summary, not a replacement for the individual license texts
and source obligations of included components.
