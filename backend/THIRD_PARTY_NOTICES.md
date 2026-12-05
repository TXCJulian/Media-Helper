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
- **FFmpeg / Jellyfin FFmpeg** is installed as a package: on amd64 from
  Jellyfin's apt repository (`jellyfin-ffmpeg7`), on ARM from Debian. FFmpeg may be GPL-covered depending on the enabled components.
  FFmpeg's licensing guidance is at <https://ffmpeg.org/legal.html>; Jellyfin
  FFmpeg source and license information is at
  <https://github.com/jellyfin/jellyfin-ffmpeg>. Use the version and build
  configuration recorded in the image to identify the matching source and
  included codecs. Debian ARM images use Debian's FFmpeg package and source
  at <https://sources.debian.org/src/ffmpeg/>; amd64 images use Jellyfin's
  package and source repository.
- **CPython** (the Python interpreter) is built from source by the base image
  rather than installed as an OS or pip package. Its version and PSF license
  text are recorded in `python/PACKAGE-LICENSES.md` and `python/CPython-<version>/`.
- The remaining Python and operating-system packages are listed in the
  generated image inventory; retain the corresponding notices when copying
  or redistributing the image.

This file is a summary, not a replacement for the individual license texts
and source obligations of included components.
