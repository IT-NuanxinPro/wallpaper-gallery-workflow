import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { execFileSync } from 'node:child_process'
import { reserveReleaseTag } from './reserve-release-tag.mjs'

function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'release-reservation-'))
  t.after(() => fs.rmSync(root, { recursive: true, force: true }))
  const remote = path.join(root, 'origin.git'), checkout = path.join(root, 'checkout')
  fs.mkdirSync(checkout)
  const git = (...args) => execFileSync('git', args, { cwd: checkout, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }).trim()
  git('init', '--bare', '-q', remote)
  git('init', '-q'); git('config', 'user.email', 'test@example.test'); git('config', 'user.name', 'Test')
  git('remote', 'add', 'origin', remote)
  const commit = name => {
    fs.writeFileSync(path.join(checkout, name), name)
    git('add', name); git('commit', '-qm', name); git('push', '-u', 'origin', 'HEAD')
    return git('rev-parse', 'HEAD')
  }
  commit('base')
  return { root, remote, checkout, git, commit }
}

test('resource tags do not occupy numeric versions and retries reuse the reserved tag', t => {
  const { checkout, git } = fixture(t)
  git('tag', 'v999.0.0-schedule-batch'); git('push', 'origin', '--tags')
  assert.equal(reserveReleaseTag(checkout), 'v1.0.1')
  assert.equal(reserveReleaseTag(checkout), 'v1.0.1')
  assert.equal(git('tag', '--list', 'v1.*'), 'v1.0.1')
})

test('annotated releases are recovered by their commit and version rollover is preserved', t => {
  const { checkout, git, commit } = fixture(t)
  git('tag', '-a', 'v1.9.99', '-m', 'release'); git('push', 'origin', '--tags')
  assert.equal(reserveReleaseTag(checkout), 'v1.9.99')
  commit('next')
  assert.equal(reserveReleaseTag(checkout), 'v2.0.0')
})

test('a competing reservation is never overwritten and the loser uses the next version', t => {
  const { root, remote, checkout, git, commit } = fixture(t)
  git('tag', 'v1.5.70'); git('push', 'origin', '--tags')
  const competitor = commit('other-batch'), ours = commit('our-batch')
  const bin = path.join(root, 'bin'); fs.mkdirSync(bin)
  const realGit = execFileSync('which', ['git'], { encoding: 'utf8' }).trim()
  fs.writeFileSync(path.join(bin, 'git'), `#!/bin/bash
if [ "$1" = push ] && [ ! -f "$RESERVATION_MARKER" ]; then
  touch "$RESERVATION_MARKER"
  "$REAL_GIT" --git-dir="$RESERVATION_REMOTE" update-ref refs/tags/v1.5.71 "$RESERVATION_COMPETITOR"
fi
exec "$REAL_GIT" "$@"
`, { mode: 0o755 })
  const tag = execFileSync(process.execPath, [path.resolve('scripts/lib/reserve-release-tag.mjs'), checkout], {
    encoding: 'utf8', env: { ...process.env, PATH: bin + ':' + process.env.PATH, REAL_GIT: realGit,
      RESERVATION_MARKER: path.join(root, 'competed'), RESERVATION_REMOTE: remote, RESERVATION_COMPETITOR: competitor }
  }).trim()
  assert.equal(tag, 'v1.5.72')
  assert.equal(git('--git-dir=' + remote, 'rev-parse', 'refs/tags/v1.5.71'), competitor)
  assert.equal(git('--git-dir=' + remote, 'rev-parse', 'refs/tags/v1.5.72'), ours)
  assert.equal(reserveReleaseTag(checkout, competitor), 'v1.5.71')
})

test('Bing reserves its version before writing timestamps or statistics', () => {
  const patch = fs.readFileSync('docs/scheduled-images/release-version-compat.patch', 'utf8')
  assert.match(patch, /\+      - name: Reserve release version/)
  assert.match(patch, /\+          NEW_TAG=\$\(node \.\/scripts\/lib\/reserve-release-tag\.mjs \.\)/)
  assert.match(patch, /-      - name: Create tag/)
  assert.match(patch, /\+            git add -- timestamps-backup-all\.txt metadata\//)
})

test('instant publication does not allocate another version when resuming after its stats commit', t => {
  const { root, checkout, git, commit } = fixture(t)
  git('tag', 'v1.5.70'); git('push', 'origin', '--tags')
  const tagFile = path.join(root, 'new-tag.txt')
  const run = () => execFileSync('bash', [path.resolve('scripts/create-tag.sh'), checkout, 'new images'], {
    env: { ...process.env, NEW_TAG_FILE: tagFile }, stdio: 'pipe'
  })
  fs.writeFileSync(path.join(checkout, 'image.jpg'), 'image')
  run()
  assert.equal(fs.readFileSync(tagFile, 'utf8').trim(), 'v1.5.71')
  commit('stats.json')
  run()
  assert.equal(fs.readFileSync(tagFile, 'utf8').trim(), 'v1.5.71')
  assert.equal(git('tag', '--list', 'v1.5.72'), '')
})

test('an unchanged checkout does not turn a resource tag into a new public release', t => {
  const { root, checkout, git } = fixture(t)
  git('tag', 'v0.0.0-schedule-existing'); git('push', 'origin', '--tags')
  const tagFile = path.join(root, 'missing-tag.txt')
  execFileSync('bash', [path.resolve('scripts/create-tag.sh'), checkout], {
    env: { ...process.env, NEW_TAG_FILE: tagFile }, stdio: 'pipe'
  })
  assert.equal(fs.existsSync(tagFile), false)
  assert.equal(git('tag', '--list', 'v1.*'), '')
})

test('an invalid leftover output is removed before an unchanged checkout returns', t => {
  const { root, checkout } = fixture(t)
  const tagFile = path.join(root, 'stale-tag.txt')
  fs.writeFileSync(tagFile, 'v1.2.99\n')
  execFileSync('bash', [path.resolve('scripts/create-tag.sh'), checkout], {
    env: { ...process.env, NEW_TAG_FILE: tagFile }, stdio: 'pipe'
  })
  assert.equal(fs.existsSync(tagFile), false)
})

test('Bing creates releases with semantic latest selection and does not promote retries', () => {
  const workflow = fs.readFileSync('docs/scheduled-images/release-version-compat.patch', 'utf8')
  assert.match(workflow, /\+            gh release edit "\$NEW_TAG" --title "\$NEW_TAG" --notes "\$BODY"\n/)
  assert.match(workflow, /\+              -f tag_name="\$NEW_TAG" -f name="\$NEW_TAG" -f body="\$BODY" -f make_latest=legacy/)
  assert.doesNotMatch(workflow, /^\+.*--latest/m)
})
