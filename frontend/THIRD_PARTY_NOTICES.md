# Frontend image third-party notices

The Media-Helper frontend is licensed under the MIT License; the complete
text is provided in `LICENSE` beside this file and in the published frontend
image at `/LICENSE`.

The frontend image includes bundled React and other npm packages. Their exact
versions, declared license identifiers, and any license text shipped with
those packages are generated into `/third-party-licenses/` during the image
build; the inventory is `/third-party-licenses/PACKAGE-LICENSES.md`. The package inventory is built from the locked `package-lock.json` via
`npm ci`; retain that directory when copying or redistributing the image.

The final nginx/Alpine image's package license files and installed package
versions are under `/usr/share/licenses/media-helper/system/`.

This file is a summary, not a replacement for the individual license texts
and notices in `/third-party-licenses/`.
