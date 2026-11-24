export type DiffLineKind = 'add' | 'del' | 'ctx' | 'meta'

export interface DiffLine {
  kind: DiffLineKind
  text: string
  oldNo: number | null
  newNo: number | null
}

export interface DiffHunk {
  header: string
  lines: DiffLine[]
}

export interface DiffFile {
  path: string
  oldPath: string
  newPath: string
  meta: string
  hunks: DiffHunk[]
  add: number
  del: number
  lineCount: number
  binary: boolean
}

interface HeaderPaths {
  oldPath: string
  newPath: string
}

const encoder = new TextEncoder()
const decoder = new TextDecoder()

function unprefix(path: string): string {
  return path.startsWith('a/') || path.startsWith('b/') ? path.slice(2) : path
}

function displayPath(oldPath: string, newPath: string): string {
  if (newPath && newPath !== '/dev/null') return newPath
  if (oldPath && oldPath !== '/dev/null') return oldPath
  return newPath || oldPath
}

function quotedToken(value: string): { token: string; end: number } | null {
  if (!value.startsWith('"')) return null
  for (let index = 1; index < value.length; index++) {
    if (value[index] === '\\') {
      index++
    } else if (value[index] === '"') {
      return { token: value.slice(0, index + 1), end: index + 1 }
    }
  }
  return null
}

// Git quotes non-ASCII path bytes as octal C escapes. Decode bytes first so a
// multi-byte UTF-8 character is not turned into several mojibake characters.
export function decodeGitPath(token: string): string {
  if (!token.startsWith('"') || !token.endsWith('"')) return token
  const value = token.slice(1, -1)
  const bytes: number[] = []
  const simple: Record<string, number> = {
    a: 7, b: 8, t: 9, n: 10, v: 11, f: 12, r: 13, '"': 34, '\\': 92,
  }
  for (let index = 0; index < value.length; index++) {
    const char = value[index]!
    if (char !== '\\') {
      const codePoint = value.codePointAt(index)!
      const text = String.fromCodePoint(codePoint)
      bytes.push(...encoder.encode(text))
      if (text.length > 1) index++
      continue
    }
    const escaped = value[++index]
    if (escaped === undefined) {
      bytes.push(92)
      break
    }
    if (/^[0-7]$/.test(escaped)) {
      let octal = escaped
      while (octal.length < 3 && /^[0-7]$/.test(value[index + 1] ?? '')) {
        octal += value[++index]
      }
      bytes.push(Number.parseInt(octal, 8) & 0xff)
    } else if (simple[escaped] !== undefined) {
      bytes.push(simple[escaped]!)
    } else {
      bytes.push(...encoder.encode(escaped))
    }
  }
  return decoder.decode(new Uint8Array(bytes))
}

function markerPath(raw: string, stripPrefix = true): string {
  const quoted = quotedToken(raw)
  // Unified-diff timestamps, when present, are separated from the path by a
  // tab. Spaces are valid path characters and must not be trimmed away.
  const token = quoted?.token ?? raw.split('\t', 1)[0]!
  const path = decodeGitPath(token)
  return stripPrefix ? unprefix(path) : path
}

export function parseDiffGitHeader(line: string): HeaderPaths | null {
  if (!line.startsWith('diff --git ')) return null
  const body = line.slice('diff --git '.length)
  const firstQuoted = quotedToken(body)
  if (firstQuoted) {
    const rest = body.slice(firstQuoted.end).replace(/^ +/, '')
    const secondQuoted = quotedToken(rest)
    const second = secondQuoted?.token ?? rest.split('\t', 1)[0]!
    if (!second) return null
    return {
      oldPath: unprefix(decodeGitPath(firstQuoted.token)),
      newPath: unprefix(decodeGitPath(second)),
    }
  }

  // Unquoted Git paths may contain spaces. For the usual same-name diff, the
  // actual separator is the candidate for which both normalized paths match.
  // Rename/copy metadata below is authoritative when the two names differ.
  const candidates: number[] = []
  let offset = 0
  while (offset < body.length) {
    const index = body.indexOf(' b/', offset)
    if (index < 0) break
    candidates.push(index)
    offset = index + 2
  }
  let separator = candidates[0] ?? -1
  for (const candidate of candidates) {
    const left = unprefix(body.slice(0, candidate))
    const right = unprefix(body.slice(candidate + 1))
    if (left === right) {
      separator = candidate
      break
    }
  }
  if (separator < 0) return null
  return {
    oldPath: unprefix(body.slice(0, separator)),
    newPath: unprefix(body.slice(separator + 1)),
  }
}

export function parsePatch(patch: string): DiffFile[] {
  const files: DiffFile[] = []
  let file: DiffFile | null = null
  let hunk: DiffHunk | null = null
  let oldNo = 0
  let newNo = 0
  let oldRemaining = 0
  let newRemaining = 0
  let sawNewMarker = false
  let inBinary = false

  const syncPath = () => {
    if (file) file.path = displayPath(file.oldPath, file.newPath)
  }
  const start = (oldPath = '', newPath = ''): DiffFile => {
    const item: DiffFile = {
      path: displayPath(oldPath, newPath), oldPath, newPath, meta: '', hunks: [],
      add: 0, del: 0, lineCount: 0, binary: false,
    }
    files.push(item)
    hunk = null
    sawNewMarker = false
    inBinary = false
    return item
  }
  const appendMeta = (text: string) => {
    if (!file || !text) return
    file.meta = file.meta ? `${file.meta} · ${text}` : text
  }
  const hunkComplete = () => !!hunk && oldRemaining <= 0 && newRemaining <= 0
  const pushLine = (line: DiffLine) => {
    if (!file || !hunk) return
    hunk.lines.push(line)
    file.lineCount++
  }

  for (const raw of patch.split('\n')) {
    if (raw.startsWith('diff --git ')) {
      const paths = parseDiffGitHeader(raw)
      file = start(paths?.oldPath ?? '', paths?.newPath ?? raw.slice('diff --git '.length))
      continue
    }

    if (hunk && !hunkComplete()) {
      if (raw.startsWith('+')) {
        file!.add++
        newRemaining--
        pushLine({ kind: 'add', text: raw.slice(1), oldNo: null, newNo: newNo++ })
      } else if (raw.startsWith('-')) {
        file!.del++
        oldRemaining--
        pushLine({ kind: 'del', text: raw.slice(1), oldNo: oldNo++, newNo: null })
      } else if (raw.startsWith(' ') || raw === '') {
        oldRemaining--
        newRemaining--
        pushLine({ kind: 'ctx', text: raw.slice(1), oldNo: oldNo++, newNo: newNo++ })
      } else if (raw.startsWith('\\')) {
        pushLine({ kind: 'meta', text: raw, oldNo: null, newNo: null })
      }
      continue
    }
    if (hunk && raw.startsWith('\\')) {
      pushLine({ kind: 'meta', text: raw, oldNo: null, newNo: null })
      continue
    }

    if (raw.startsWith('@@') && file && !inBinary) {
      const match = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(raw)
      oldNo = match ? Number(match[1]) : 0
      newNo = match ? Number(match[3]) : 0
      oldRemaining = match ? Number(match[2] ?? 1) : 0
      newRemaining = match ? Number(match[4] ?? 1) : 0
      hunk = { header: raw, lines: [] }
      file.hunks.push(hunk)
      continue
    }

    if (raw === 'GIT binary patch' || raw.startsWith('Binary files ')) {
      if (file) file.binary = true
      hunk = null
      inBinary = true
      continue
    }
    if (inBinary) continue

    if (raw.startsWith('--- ')) {
      const oldPath = markerPath(raw.slice(4))
      if (!file || sawNewMarker) file = start()
      file.oldPath = oldPath
      syncPath()
      hunk = null
      sawNewMarker = false
      continue
    }
    if (raw.startsWith('+++ ')) {
      const newPath = markerPath(raw.slice(4))
      if (!file) file = start()
      file.newPath = newPath
      syncPath()
      hunk = null
      sawNewMarker = true
      continue
    }
    if (!file) continue

    if (raw.startsWith('rename from ')) {
      file.oldPath = markerPath(raw.slice('rename from '.length), false)
      syncPath()
    } else if (raw.startsWith('rename to ')) {
      file.newPath = markerPath(raw.slice('rename to '.length), false)
      syncPath()
    } else if (raw.startsWith('copy from ')) {
      file.oldPath = markerPath(raw.slice('copy from '.length), false)
      syncPath()
    } else if (raw.startsWith('copy to ')) {
      file.newPath = markerPath(raw.slice('copy to '.length), false)
      syncPath()
    }

    // Blob hashes and binary literals are not useful review content. Mode,
    // rename and copy notes remain visible without rendering binary payloads.
    const meta = raw.trim()
    if (meta && !meta.startsWith('index ')) appendMeta(meta)
  }
  return files.filter(item => !!item.path)
}

// Slicing happens before render: collapsed files create no line DOM, and an
// expanded file initially creates at most 300 line rows across all its hunks.
export function visibleDiffHunks(file: DiffFile, limit: number): DiffHunk[] {
  if (limit <= 0) return []
  let remaining = Math.floor(limit)
  const result: DiffHunk[] = []
  for (const hunk of file.hunks) {
    if (remaining <= 0) break
    if (!hunk.lines.length) continue
    const lines = hunk.lines.slice(0, remaining)
    result.push(lines.length === hunk.lines.length ? hunk : { ...hunk, lines })
    remaining -= lines.length
  }
  return result
}

export function nextDiffLineCount(current: number, total: number, batch = 300): number {
  return Math.min(total, Math.max(0, current) + Math.max(1, Math.floor(batch)))
}
