import { describe, expect, it } from 'vitest'
import { nextDiffLineCount, parsePatch, visibleDiffHunks } from './patch'

describe('parsePatch', () => {
  it('keeps unquoted spaces and rename endpoints distinct', () => {
    const [file] = parsePatch([
      'diff --git a/old name.txt b/new name.txt',
      'rename from old name.txt',
      'rename to new name.txt',
      '--- a/old name.txt',
      '+++ b/new name.txt',
      '@@ -1 +1 @@',
      '-old',
      '+new',
    ].join('\n'))
    expect(file).toMatchObject({
      oldPath: 'old name.txt', newPath: 'new name.txt', path: 'new name.txt', add: 1, del: 1,
    })
    expect(file!.hunks[0]!.lines).toEqual([
      { kind: 'del', text: 'old', oldNo: 1, newNo: null },
      { kind: 'add', text: 'new', oldNo: null, newNo: 1 },
    ])
  })

  it('decodes Git C-quoted UTF-8 bytes without mojibake', () => {
    const [file] = parsePatch([
      'diff --git "a/\\346\\226\\207\\344\\273\\266.txt" "b/\\346\\226\\207\\344\\273\\266.txt"',
      '--- "a/\\346\\226\\207\\344\\273\\266.txt"',
      '+++ "b/\\346\\226\\207\\344\\273\\266.txt"',
    ].join('\n'))
    expect(file!.path).toBe('文件.txt')
  })

  it('represents deleted and binary files without fake text hunks', () => {
    const files = parsePatch([
      'diff --git a/gone.txt b/gone.txt',
      '--- a/gone.txt',
      '+++ /dev/null',
      '@@ -1 +0,0 @@',
      '-gone',
      'diff --git a/image.png b/image.png',
      'Binary files a/image.png and b/image.png differ',
      'literal payload must not become a diff line',
    ].join('\n'))
    expect(files).toHaveLength(2)
    expect(files[0]).toMatchObject({ path: 'gone.txt', newPath: '/dev/null', del: 1 })
    expect(files[1]).toMatchObject({ path: 'image.png', binary: true, lineCount: 0 })
  })

  it('bounds initial line rendering across hunk boundaries', () => {
    const lines = Array.from({ length: 305 }, (_, index) => ` line ${index}`)
    const [file] = parsePatch([
      'diff --git a/large.txt b/large.txt',
      '--- a/large.txt',
      '+++ b/large.txt',
      '@@ -1,305 +1,305 @@',
      ...lines,
    ].join('\n'))
    const visible = visibleDiffHunks(file!, 300)
    expect(visible.reduce((count, hunk) => count + hunk.lines.length, 0)).toBe(300)
    expect(file!.lineCount).toBe(305)
    expect(nextDiffLineCount(300, file!.lineCount)).toBe(305)
  })
})
