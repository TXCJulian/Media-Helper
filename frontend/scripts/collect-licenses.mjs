import { cp, mkdir, readdir, readFile, writeFile } from 'node:fs/promises'
import path from 'node:path'

const output = path.resolve(process.argv[2] ?? 'dist/third-party-licenses')
const packages = new Map()

// LICENSE, LICENCE, COPYING, NOTICE, optionally followed by a suffix such as
// ".md", "-MIT", "_BSD" (LICENSE-APACHE, LICENCE.txt, COPYING.LESSER, ...).
const LICENSE_NAME = /^(licen[cs]e|copying|notice)([._-]|$)/i
// Modules such as license.js or notice-utils.mjs are code, not notices.
const CODE_EXTENSION = /\.(c|m)?(j|t)sx?$|\.d\.ts$|\.map$|\.json$/i

function isLicenseFile(filename) {
  return LICENSE_NAME.test(filename) && !CODE_EXTENSION.test(filename)
}

// Accepts the SPDX string form, the deprecated {type, url} object form, and the
// deprecated `licenses` array of objects or plain strings.
function describeLicense(metadata) {
  const entry = (item) => (typeof item === 'string' ? item : item?.type ?? 'unknown')
  if (typeof metadata.license === 'string') return metadata.license
  if (metadata.license && typeof metadata.license === 'object') return entry(metadata.license)
  if (Array.isArray(metadata.licenses) && metadata.licenses.length) {
    return metadata.licenses.map(entry).join(' OR ')
  }
  return 'not declared'
}

// Production packages only: package-lock.json marks packages reachable solely
// through devDependencies (build and test tooling that never reaches dist/)
// with `dev` or `devOptional`. Optional packages for other platforms are in
// the lock but not installed, so they are skipped when their directory is absent.
// Build tools whose own code ends up in dist/ although they are devDependencies:
// Tailwind's generated CSS (preflight), Vite's module-preload polyfill, and
// Rolldown's runtime helpers.
const BUNDLED_BUILD_PACKAGES = new Set(['tailwindcss', 'vite', 'rolldown'])
const lock = JSON.parse(await readFile('package-lock.json', 'utf8'))

for (const [lockPath, entry] of Object.entries(lock.packages ?? {})) {
  if (!lockPath || entry.link) continue
  const bundledBuildTool = BUNDLED_BUILD_PACKAGES.has(lockPath.replace(/^node_modules\//, ''))
  if ((entry.dev || entry.devOptional) && !bundledBuildTool) continue
  const packagePath = path.resolve(lockPath)

  let metadata
  try {
    metadata = JSON.parse(await readFile(path.join(packagePath, 'package.json'), 'utf8'))
  } catch {
    continue
  }

  const name = metadata.name ?? lockPath.split('node_modules/').at(-1)
  const version = metadata.version ?? entry.version ?? 'unknown'
  const key = `${name}@${version}`
  if (packages.has(key)) continue

  const license = describeLicense(metadata)
  const slug = `${name.replaceAll('/', '__').replaceAll(/[^A-Za-z0-9._-]/g, '_')}-${version}`
  const destination = path.join(output, slug)
  const files = (await readdir(packagePath, { withFileTypes: true }))
    .filter((file) => file.isFile() && isLicenseFile(file.name))
    .map((file) => file.name)
  const copied = []

  for (const filename of files) {
    await mkdir(destination, { recursive: true })
    await cp(path.join(packagePath, filename), path.join(destination, filename))
    copied.push(`${slug}/${filename}`)
  }

  packages.set(key, {
    name,
    version,
    license,
    repository: metadata.repository?.url ?? metadata.homepage ?? '',
    files: copied,
  })
}

await mkdir(output, { recursive: true })
const rows = [...packages.values()].sort((a, b) => a.name.localeCompare(b.name))
const lines = [
  '# npm package license inventory',
  '',
  'Production npm packages (dependencies, not devDependencies) from package-lock.json, plus the build tools whose code is emitted into the bundle (tailwindcss, vite, rolldown), read from installed package metadata during image build. License identifiers are package declarations; copied license files are authoritative.',
  '',
]

for (const item of rows) {
  const files = item.files.length
    ? `; license text: ${item.files.map((file) => `\`${file}\``).join(', ')}`
    : '; no license text file found in the installed package'
  const repository = item.repository ? `; source: ${item.repository}` : ''
  lines.push(`- **${item.name} ${item.version}** — ${item.license}${files}${repository}.`)
}

await writeFile(path.join(output, 'PACKAGE-LICENSES.md'), `${lines.join('\n')}\n`)
