# Frontend image third-party notices

The Media-Helper frontend is licensed under the MIT License; the complete
text is provided in `LICENSE` beside this file. In the published frontend
image it is at `/usr/share/nginx/html/LICENSE`, served at the URL `/LICENSE`.

The frontend bundle contains code from the production npm packages (React,
React DOM, scheduler) and from the build tools that emit code into it
(Tailwind CSS, Vite, Rolldown). Their exact versions, declared license
identifiers, and any license text shipped with those packages are generated
during the image build into
`/usr/share/nginx/html/third-party-licenses/`, served at the URL
`/third-party-licenses/`; the inventory is `PACKAGE-LICENSES.md` in that
directory. The package inventory is built from the locked `package-lock.json`
via `npm ci`; retain that directory when copying or redistributing the image.

The self-hosted fonts are licensed under the SIL Open Font License 1.1:
**Geist** (`public/fonts/OFL-Geist.txt`) and **JetBrains Mono**
(`public/fonts/OFL-JetBrainsMono.txt`). Both license files ship beside the
font files at `/usr/share/nginx/html/fonts/`, served at the URL `/fonts/`.

The nginx/Alpine runtime packages are listed with their declared licenses in
`/usr/share/licenses/media-helper/system/apk-packages.txt`. The texts of
those licenses are in `system/spdx/` (nginx's own license is in
`system/nginx/`); corresponding source is in Alpine's aports repository at the
matching release and package version.

This file is a summary, not a replacement for the individual license texts
and notices in `/third-party-licenses/` and `/usr/share/licenses/media-helper/`.
