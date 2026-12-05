import { cp, mkdir, readdir, readFile, writeFile } from 'node:fs/promises'
import path from 'node:path'

const root = path.resolve('node_modules')
const output = path.resolve(process.argv[2] ?? 'dist/third-party-licenses')
const packages = new Map()

async function walk(directory) {
  let entries
  try {
    entries = await readdir(directory, { withFileTypes: true })
  } catch {
    return
  }

  for (const entry of entries) {
    if (!entry.isDirectory()) continue
    const packagePath = path.join(directory, entry.name)
    if (entry.name === '.bin') continue

    if (entry.name.startsWith('@')) {
      await walk(packagePath)
      continue
    }

    let metadata
    try {
      metadata = JSON.parse(await readFile(path.join(packagePath, 'package.json'), 'utf8'))
    } catch {
      await walk(packagePath)
      continue
    }

    const name = metadata.name ?? entry.name
    const version = metadata.version ?? 'unknown'
    const key = `${name}@${version}`
    if (packages.has(key)) continue

    const license = typeof metadata.license === 'string'
      ? metadata.license
      : Array.isArray(metadata.licenses)
        ? metadata.licenses.map((item) => item.type ?? 'unknown').join(' OR ')
        : 'not declared'
    const slug = `${name.replaceAll('/', '__').replaceAll(/[^A-Za-z0-9._-]/g, '_')}-${version}`
    const destination = path.join(output, slug)
    const files = (await readdir(packagePath, { withFileTypes: true }))
      .filter((file) => file.isFile() && /^(license|copying|notice)(\.|$)/i.test(file.name))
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

    await walk(path.join(packagePath, 'node_modules'))
  }
}

await walk(root)
await mkdir(output, { recursive: true })
const rows = [...packages.values()].sort((a, b) => a.name.localeCompare(b.name))
const lines = [
  '# npm package license inventory',
  '',
  'Generated from installed package metadata during image build. License identifiers are package declarations; copied license files are authoritative.',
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
