import assert from 'node:assert/strict'
import { mkdir, readFile, writeFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'

const stage = fileURLToPath(new URL('../../../artifacts/stage2b/', import.meta.url))

test('saved research: real complete and partial reports, original source, download and refresh', async ({ page }) => {
  test.skip(!process.env.STAGE2B_URL, 'Provide the read-only saved-evaluation service URL.')
  const saved = JSON.parse(await readFile(stage + 'answers.json'))
  const out = stage + 'screenshots'
  const writes = []
  await page.route('**/*', (route) => {
    const method = route.request().method()
    if (['GET', 'HEAD'].includes(method)) return route.continue()
    writes.push({ method, path: new URL(route.request().url()).pathname })
    return route.abort()
  })
  const get = async (path) => {
    const response = await page.request.get(path)
    assert.ok(response.ok(), path)
    return response.json()
  }
  const traceCount = async (id) => (await get('/api/tasks/' + id + '/trace')).items
    .filter((event) => event.type === 'model.started').length
  await mkdir(out, { recursive: true })
  const { user } = await get('/api/auth/me')
  const checks = []
  for (const [key, completion, viewport] of [
    ['b04', 'complete', { width: 1440, height: 900 }],
    ['b05', 'partial', { width: 390, height: 844 }],
  ]) {
    const attempt = saved.cases[key + ':research'].attempts[0]
    const id = attempt.task_id
    const traceBefore = await traceCount(id)
    const current = await get('/api/tasks/' + id + '/research')
    expect(current.report.completion).toBe(completion)
    await page.addInitScript(({ base, conversation, owner }) => {
      localStorage.setItem('research-workbench.base.' + owner, base)
      localStorage.setItem('research-workbench.conversation.' + owner + '.' + base, conversation)
    }, { owner: user.id, base: saved.knowledge_bases.local, conversation: attempt.conversation_id })
    await page.setViewportSize(viewport)
    await page.goto('/')
    const work = page.getByRole('region', { name: '深度调研成果' })
    const label = work.getByText(completion === 'complete' ? '完整报告' : '部分成果', { exact: true })
    await expect(label).toBeVisible()
    await label.scrollIntoViewIfNeeded()
    await page.screenshot({ path: out + '/' + key + '-' + completion + '.png' })
    const report = work.getByRole('article', { name: '研究报告' })
    const citation = current.report.citations.find((item) => item.source_kind !== 'web' && item.file_url && item.text.length > 25)
    await report.getByRole('button', { name: new RegExp('打开引用 ' + citation.label + '：') }).first().click()
    const source = page.getByRole(viewport.width === 390 ? 'dialog' : 'complementary', { name: '引用来源' })
    await expect(source.getByRole('region', { name: '提取片段' })).toContainText(citation.text)
    const original = source.getByRole('link', { name: '下载原文件' })
    await expect(original).toHaveAttribute('href', citation.file_url)
    const [originalFile] = await Promise.all([page.waitForEvent('download'), original.click()])
    expect(originalFile.suggestedFilename()).toBe(citation.filename)
    expect(await readFile(await originalFile.path(), 'utf8')).toContain(citation.text)
    await page.screenshot({ path: out + '/' + key + '-citation.png' })
    await source.getByRole('button', { name: '关闭来源' }).click()
    const [file] = await Promise.all([
      page.waitForEvent('download'), work.getByRole('button', { name: '下载报告 Markdown' }).click(),
    ])
    expect(await readFile(await file.path(), 'utf8')).toContain(current.report.markdown)
    await page.reload()
    await expect(label).toBeVisible()
    await expect(report).toBeVisible()
    await expect(page.locator('body')).toHaveJSProperty('scrollWidth', viewport.width)
    const traceAfter = await traceCount(id)
    expect(traceAfter).toBe(traceBefore)
    checks.push({ key, task_id: id, completion, viewport, opened_citation: citation.label,
      downloaded_original: citation.filename, source_text_matched: true, report_download: file.suggestedFilename(),
      markdown_contains_api_report: true, restored_after_reload: true,
      model_started_before: traceBefore, model_started_after: traceAfter,
      screenshots: [key + '-' + completion + '.png', key + '-citation.png'] })
  }
  expect(writes).toEqual([])
  await writeFile(out + '/live-browser-check.json', JSON.stringify({
    service: process.env.STAGE2B_URL, mode: 'read-only saved evaluation conversations',
    blocked_non_read_requests: writes, checks,
  }, null, 2) + '\n')
})
