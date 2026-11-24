import { describe, expect, it } from 'vitest'
import { repositoryFromIssue, validateCommitResolution } from './taskSource'

const REPOSITORY = 'https://github.com/example/project'
const SHA = 'ab'.repeat(20)

function resolution(repositoryUrl = REPOSITORY, commitSha = SHA) {
  return { repository_url: repositoryUrl, ref: 'main', commit_sha: commitSha }
}

describe('task source helpers', () => {
  it('derives a canonical repository from a valid GitHub Issue URL', () => {
    expect(repositoryFromIssue('https://github.com/Example/Project/issues/7')).toBe(REPOSITORY)
  })

  it.each([
    'http://github.com/example/project/issues/7',
    'https://github.com/example/project/pull/7',
    'https://github.com/example/project/issues/0',
    'https://github.com/example/project/issues/7?token=secret',
    'https://other.example/example/project/issues/7',
  ])('rejects an invalid Issue path without deriving a repository: %s', issueUrl => {
    expect(repositoryFromIssue(issueUrl)).toBeNull()
  })

  it('accepts a matching repository and a full hexadecimal commit SHA', () => {
    expect(validateCommitResolution(resolution(REPOSITORY, SHA.toUpperCase()), REPOSITORY)).toEqual({
      repository_url: REPOSITORY,
      ref: 'main',
      commit_sha: SHA,
    })
  })

  it('rejects a resolution returned for a different repository', () => {
    expect(validateCommitResolution(resolution('https://github.com/example/other'), REPOSITORY)).toBeNull()
  })

  it('rejects a short commit SHA', () => {
    expect(validateCommitResolution(resolution(REPOSITORY, SHA.slice(0, 39)), REPOSITORY)).toBeNull()
  })
})
