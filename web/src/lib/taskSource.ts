import type { ResolveCommitResponse } from '../api/sources'

const OWNER = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/
const REPOSITORY = /^[A-Za-z0-9_.-]{1,100}$/
const COMMIT_SHA = /^[0-9a-fA-F]{40}$/

function githubPath(value: string): string | null {
  const input = value.trim()
  if (!input || /[\s\u0000-\u001f\u007f]/.test(input) || input.includes('?') || input.includes('#')) return null
  let url: URL
  try {
    url = new URL(input)
  } catch {
    return null
  }
  if (
    url.protocol !== 'https:'
    || url.hostname !== 'github.com'
    || url.username
    || url.password
    || url.port
    || url.search
    || url.hash
  ) return null
  return url.pathname
}

function repositoryFromPath(path: string, allowCloneSuffix: boolean): string | null {
  const normalizedPath = allowCloneSuffix && path.endsWith('/') ? path.slice(0, -1) : path
  const parts = normalizedPath.split('/')
  if (parts.length !== 3 || parts[0]) return null
  const owner = parts[1]!
  let repository = parts[2]!
  if (allowCloneSuffix && repository.endsWith('.git')) repository = repository.slice(0, -4)
  if (!OWNER.test(owner) || !REPOSITORY.test(repository) || repository === '.' || repository === '..') return null
  return `https://github.com/${owner.toLowerCase()}/${repository.toLowerCase()}`
}

function normalizeRepositoryUrl(value: string): string | null {
  const path = githubPath(value)
  return path === null ? null : repositoryFromPath(path, true)
}

export function repositoryFromIssue(issueUrl: string): string | null {
  const path = githubPath(issueUrl)
  if (path === null) return null
  const parts = path.split('/')
  if (
    parts.length !== 5
    || parts[0]
    || parts[3] !== 'issues'
    || !/^[0-9]+$/.test(parts[4]!)
    || !/[1-9]/.test(parts[4]!)
    || parts[2]!.endsWith('.git')
  ) return null
  return repositoryFromPath(parts.slice(0, 3).join('/'), false)
}

export function validateCommitResolution(value: unknown, requestedRepository: string): ResolveCommitResponse | null {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return null
  const candidate = value as Partial<ResolveCommitResponse>
  if (
    typeof candidate.repository_url !== 'string'
    || typeof candidate.ref !== 'string'
    || !candidate.ref.trim()
    || typeof candidate.commit_sha !== 'string'
    || !COMMIT_SHA.test(candidate.commit_sha)
  ) return null
  const expectedRepository = normalizeRepositoryUrl(requestedRepository)
  const actualRepository = normalizeRepositoryUrl(candidate.repository_url)
  if (expectedRepository === null || actualRepository !== expectedRepository) return null
  return {
    repository_url: expectedRepository,
    ref: candidate.ref.trim(),
    commit_sha: candidate.commit_sha.toLowerCase(),
  }
}
