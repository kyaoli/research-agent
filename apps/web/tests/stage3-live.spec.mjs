import { readFile } from 'node:fs/promises'
import { expect, test } from '@playwright/test'

test('saved research opens and exports its committed version without writes', async ({ page }) => {
  const id = process.env.STAGE3_TASK_ID
  test.skip(!process.env.STAGE3_URL || !id, 'Provide STAGE3_URL and a completed STAGE3_TASK_ID.')
  const blocked = []
  await page.route('**/*', (route) => {
    const request = route.request()
    if (['GET', 'HEAD'].includes(request.method())) return route.continue()
    blocked.push({ method: request.method(), path: new URL(request.url()).pathname })
    return route.abort()
  })
  const get = async (path) => {
    const response = await page.request.get(path)
    expect(response.ok(), path).toBeTruthy()
    return response.json()
  }
  const { user } = await get('/api/auth/me')
  const task = await get('/api/tasks/' + id)
  const history = await get('/api/tasks/' + id + '/history')
  const published = history.attempts.filter((attempt) => attempt.result?.report?.markdown)
  expect(published.map((attempt) => attempt.id)).toContain(id)
  const traces = () => Promise.all(history.attempts.map((attempt) => get('/api/tasks/' + attempt.id + '/trace')))
  const before = await traces()
  await page.addInitScript(({ baseId, conversationId, owner }) => {
    localStorage.setItem('research-workbench.base.' + owner, baseId)
    localStorage.setItem('research-workbench.conversation.' + owner + '.' + baseId, conversationId)
  }, { owner: user.id, baseId: task.knowledge_base_id, conversationId: task.conversation_id })
  await page.goto('/')
  const work = page.getByRole('region', { name: '深度调研成果' }).filter({ has: page.locator(`option[value="${id}"]`) })
  const version = work.getByLabel('报告版本')
  await expect(version).toBeVisible()
  await expect(version).toHaveValue(published.at(-1).id)
  expect(await version.locator('option').evaluateAll((options) => options.map((option) => option.value)))
    .toEqual(published.map((attempt) => attempt.id))
  await version.selectOption(id)
  const report = work.getByRole('article', { name: '研究报告' })
  await expect(report).toBeVisible()
  const notebook = await get('/api/tasks/' + id + '/research')
  await expect(work.getByRole('region', { name: '所选报告的研究记录' }).locator('.research-notes li h3'))
    .toHaveText(notebook.notes.map(note => note.subquestion))
  const { rows } = await get('/api/tasks/' + id + '/report-review')
  const review = work.locator('.report-review')
  await review.locator('summary').click()
  if (rows.length) {
    await review.getByRole('button', { name: '查看全部（' + rows.length + '）' }).click()
    await expect(review.locator('.review-text')).toHaveText(rows.map(row => row.text))
    // E labels are per attempt. Check the displayed excerpts against this saved version.
    const byLabel = new Map(task.result.report.citations.map(cite => [cite.label, cite]))
    for (const [index, row] of rows.entries()) {
      await expect(review.locator('.review-row').nth(index).locator('blockquote'))
        .toHaveText(row.labels.map(label => byLabel.get(label)?.text).filter(Boolean))
    }
    const web = task.result.report.citations.find(cite => cite.source_kind === 'web'
      && rows.some(row => row.labels.includes(cite.label)))
    if (web) {
      await review.getByRole('button', { name: '查看 ' + web.label + ' 原文' }).first().click()
      await expect(page.getByRole('region', { name: '快照片段' })).toContainText(web.text)
      await expect(page.locator('.web-source-link')).toHaveAttribute('href', web.url)
      await page.getByRole('button', { name: '关闭来源' }).click()
    }
  } else {
    await expect(review).toContainText('此版本没有可逐段核对的正文')
  }
  await review.locator('summary').click()
  const [markdown] = await Promise.all([
    page.waitForEvent('download'), work.getByRole('button', { name: '下载报告 Markdown' }).click(),
  ])
  expect(await readFile(await markdown.path(), 'utf8')).toContain(task.result.report.markdown)
  for (const [label, magic] of [['PDF', '%PDF'], ['DOCX', 'PK']]) {
    const exportLink = work.getByRole('link', { name: '下载 ' + label })
    await expect(exportLink).toHaveAttribute('href', `/api/tasks/${id}/report.${label.toLowerCase()}`)
    const [file] = await Promise.all([page.waitForEvent('download'), exportLink.click()])
    expect((await readFile(await file.path())).subarray(0, magic.length).toString()).toBe(magic)
  }

  const pdf = task.result.report.citations.find((cite) => cite.source_kind !== 'web' && /\.pdf$/i.test(cite.filename))
  if (pdf) {
    const detail = await get('/api/evidence/' + pdf.evidence_id)
    const cited = report.getByRole('button', { name: new RegExp('打开引用 ' + pdf.label + '：') })
    await cited.first().click()
    const preview = page.getByRole('region', { name: 'PDF 预览' })
    await expect(preview).toBeVisible()
    const expectedUrl = detail.preview_status === 'highlight' ? detail.preview_url.split('#')[0] : pdf.file_url
    await expect.poll(async () => (await preview.locator('iframe').getAttribute('src'))?.split('#')[0]).toBe(expectedUrl)
    if (detail.preview_status === 'highlight') {
      const marked = await page.request.get(expectedUrl)
      expect(marked.headers()['x-preview-status']).toBe('highlight')
      expect((await marked.body()).subarray(0, 4).toString()).toBe('%PDF')
    }
    await page.getByRole('button', { name: '关闭来源' }).click()
  }
  await page.setViewportSize({ width: 390, height: 844 })
  await page.reload()
  await expect(version).toBeVisible()
  await page.getByRole('button', { name: '任务列表' }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('list', { name: '资料库任务' })).toBeVisible()
  await expect(page.locator('body')).toHaveJSProperty('scrollWidth', 390)
  expect(await get('/api/tasks/' + id + '/history')).toEqual(history)
  expect(await traces()).toEqual(before)
  expect(blocked).toEqual([])
})
