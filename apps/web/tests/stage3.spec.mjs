import { existsSync } from 'node:fs'
import { readFile } from 'node:fs/promises'
import { basename } from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'

const bundle = fileURLToPath(new URL('../../../artifacts/stage3/web-dist/', import.meta.url))
const nativePdf = fileURLToPath(new URL('../../../tests/fixtures/documents/battery-text.pdf', import.meta.url))
const host = 'http://stage3-workbench.test'
const created = '2026-11-19T08:00:00Z'
const conversation = { id: 'conversation', knowledge_base_id: 'base', title: '合成调研会话', created_at: created }
const document = { id: 'doc', knowledge_base_id: 'base', filename: '电池试验.pdf', format: 'pdf',
  created_at: created, status: 'ready', chunk_count: 3 }
const citation = { label: 'E1', evidence_id: 'boxed', source_kind: 'document', text: '电池试验片段',
  document_id: document.id, filename: document.filename, locators: [{ page_number: 2 }],
  file_url: '/api/documents/doc/file' }
const fallback = { ...citation, label: 'E2', evidence_id: 'page-only', text: '仅有页号的另一个片段' }
const report = (version) => ({ completion: 'complete', reason: null,
  markdown: `# 电池试验汇总 ${version}\n\n带坐标片段 [E1]，页码片段 [E2]。`, citations: [citation, fallback] })
const task = (id, status, more = {}) => ({ id, status, stage: status,
  knowledge_base_id: 'base', conversation_id: conversation.id, kind: 'answer', mode: 'research',
  created_at: created, result: null, ...more })

async function install(page, initial = []) {
  test.skip(!existsSync(`${bundle}index.html`), 'Build the isolated stage-3 frontend first.')
  const state = { tasks: initial, writes: [], receiptKey: '', streams: [], failStream: false,
    missingPostReceipt: true, failReceiptLookup: false, failBeforeCommit: false }
  const goal = '汇总已保存的电池试验。'
  await page.route(`${host}/**`, async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    const fulfill = (json, status = 200) => route.fulfill({ json, status })
    const list = (items) => fulfill({ items })
    if (path === '/api/auth/me') return route.fulfill({ json: { user: { id: 'fixture', username: 'reader', is_demo: false } } })
    if (path === '/') return route.fulfill({ path: `${bundle}index.html` })
    if (path === '/workbench.svg') return route.fulfill({ path: `${bundle}workbench.svg` })
    if (path.startsWith('/assets/')) return route.fulfill({ path: `${bundle}assets/${basename(path)}` })
    if (path === '/api/knowledge-bases') return list([{ id: 'base', name: '调研资料库', created_at: created }])
    if (path === '/api/documents') return list([document])
    if (path === '/api/conversations') return list([conversation])
    if (path === '/api/conversations/conversation') {
      return fulfill({ ...conversation, messages: state.tasks.length ? [{ id: 'message', role: 'user', content: goal,
        task_id: state.tasks[0].id, citations: [], created_at: created, status: 'completed' }] : [] })
    }
    if (path === '/api/tasks') return list(state.tasks)
    if (path === '/api/questions' && request.method() === 'POST') {
      const key = request.headers()['idempotency-key']
      state.writes.push({ action: 'ask', key })
      if (state.failBeforeCommit) return route.abort()
      if (!state.receiptKey) {
        state.receiptKey = key
        state.tasks.push(task('first', 'running', { stage: 'researching' }))
        if (state.missingPostReceipt) return route.abort()
      }
      return fulfill({ task_id: 'first', conversation_id: conversation.id }, 202)
    }
    if (path === '/api/questions/receipt') {
      if (state.failReceiptLookup) return route.abort()
      return request.headers()['idempotency-key'] === state.receiptKey
        ? fulfill({ task_id: 'first', conversation_id: conversation.id })
        : fulfill({ error: { code: 'NOT_FOUND' } }, 404)
    }
    if (path === '/api/evidence/boxed') return fulfill({ ...citation, preview_status: 'highlight', preview_url: '/api/evidence/boxed/highlight#page=2' })
    if (path === '/api/evidence/page-only') return fulfill({ ...fallback, preview_status: 'page' })
    if (path === '/api/evidence/boxed/highlight' || path === citation.file_url) {
      return route.fulfill({ path: nativePdf, contentType: 'application/pdf' })
    }
    const match = /^\/api\/tasks\/([^/]+)(?:\/(.+))?$/.exec(path)
    const current = state.tasks.find((item) => item.id === match?.[1])
    if (!current) return fulfill({ error: { code: 'NOT_FOUND', message: 'Missing fixture route' } }, 404)
    const [, id, suffix] = match
    if (!suffix) return fulfill(current)
    if (suffix === 'events') {
      state.streams.push({ id, after: request.headers()['last-event-id'] })
      if (state.failStream) return route.abort()
      return route.fulfill({ contentType: 'text/event-stream', body: `retry: 150\nid: 1\ndata: ${JSON.stringify({
        task_id: id, type: 'progress', seq: 1, data: { stage: 'researching' },
      })}\n\n` })
    }
    if (suffix === 'trace') return list([])
    if (suffix === 'usage') return fulfill({ elapsed_ms: 3200,
      estimate: { amount: null, currency: null, reason: '模型单价未配置。' }, calls: [] })
    if (suffix === 'research') return fulfill({ goal, scope: { document_ids: ['doc'], allow_web: false, web_domains: [] },
      version: 1, notes: [], evidence: [citation, fallback], report: current.result?.report ?? null })
    if (suffix === 'history') return fulfill({ attempts: state.tasks })
    if (suffix === 'resume' && request.method() === 'GET') return fulfill({ eligible: current.status === 'interrupted',
      reason: current.status === 'interrupted' ? null : '没有可续跑的检查点。',
      checkpoint: current.status === 'interrupted' ? { stage: 'notebook', created_at: created, evidence_count: 2, note_count: 1 } : null })
    if (suffix === 'cancel') {
      state.writes.push({ action: suffix, id })
      current.stage = 'cancel_requested'
      return fulfill(current)
    }
    if (request.method() === 'POST' && ['retry', 'resume', 'regenerate'].includes(suffix)) {
      state.writes.push({ action: suffix, id })
      const following = task(suffix + '-child', 'queued', {
        created_at: new Date(Date.parse(created) + 1000 * state.tasks.length).toISOString(),
        retry_of: id, ...(suffix === 'resume' ? { resume_of: id } : {}),
      })
      state.tasks.push(following)
      return fulfill(following, 202)
    }
    if (suffix === 'report.pdf' || suffix === 'report.docx') {
      return route.fulfill({
        headers: { 'Content-Disposition': `attachment; filename="${id}.${suffix.split('.').at(-1)}"` },
        contentType: 'application/octet-stream', body: Buffer.from(`fixture export: ${current.result.report.markdown}`),
      })
    }
    return fulfill({ error: { code: 'NOT_FOUND' } }, 404)
  })
  await page.goto(host)
  return state
}

test('lost question response reconnects and refreshes by receipt without submitting again', async ({ page }) => {
  const state = await install(page)
  state.failStream = true
  state.failReceiptLookup = true
  await page.getByRole('radio', { name: '深度调研' }).check()
  await page.getByPlaceholder('输入研究目标…').fill('汇总已保存的电池试验。')
  await page.getByRole('button', { name: '发送问题' }).click()
  await expect(page.getByText('正在确认上次提交。')).toBeVisible()
  expect(await page.evaluate(() => sessionStorage.getItem('research-workbench.submission.conversation'))).toBe(state.receiptKey)
  expect(state.writes).toEqual([{ action: 'ask', key: expect.stringMatching(/^[0-9a-f]{32}$/) }])
  state.failReceiptLookup = false
  await page.reload()
  await expect(page.getByText('正在恢复实时更新').first()).toBeVisible()
  await expect.poll(() => page.evaluate(() => sessionStorage.getItem('research-workbench.submission.conversation'))).toBeNull()
  state.failStream = false
  await expect(page.getByText('研究目标：汇总已保存的电池试验。')).toBeVisible()
  await expect.poll(() => state.streams.some((stream) => stream.after === '1')).toBeTruthy()
  await page.getByRole('button', { name: '任务列表' }).click()
  const detail = page.getByRole('region', { name: '任务详情' })
  await expect(detail.getByText('处理中')).toBeVisible()
  await detail.getByRole('button', { name: '取消任务' }).click()
  await expect(detail.getByText('已请求取消，等待任务停止')).toBeVisible()
  expect(state.writes.map((write) => write.action)).toEqual(['ask', 'cancel'])
  state.tasks[0].status = 'cancelled'
  state.tasks[0].stage = 'cancelled'
  await expect(detail.getByText('已取消')).toBeVisible()
})

test('retry after the server confirms no receipt reuses the same submission key', async ({ page }) => {
  const state = await install(page)
  state.failBeforeCommit = true
  await page.getByRole('radio', { name: '深度调研' }).check()
  await page.getByPlaceholder('输入研究目标…').fill('汇总已保存的电池试验。')
  const send = page.getByRole('button', { name: '发送问题' })
  await send.click()
  await expect(page.getByText(/还未找到此提交/)).toBeVisible()
  expect(state.tasks).toHaveLength(0)
  state.failBeforeCommit = false
  state.missingPostReceipt = false
  await send.click()
  await expect(page.getByText('研究目标：汇总已保存的电池试验。')).toBeVisible()
  expect(state.tasks).toHaveLength(1)
  expect(state.writes).toHaveLength(2)
  expect(state.writes[0].key).toBe(state.writes[1].key)
})

test('task list distinguishes terminal retry from eligible checkpoint continuation', async ({ page }) => {
  const state = await install(page, [task('first', 'interrupted', { error: { code: 'INTERRUPTED', message: '处理进程中断。' } })])
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: '任务列表' }).click()
  const detail = page.getByRole('region', { name: '任务详情' })
  await expect(detail.getByText('处理已中断')).toBeVisible()
  await expect(detail.getByText('模型单价未配置。')).toBeVisible()
  await expect(detail.getByText('3.2 秒')).toBeVisible()
  await expect(detail.getByRole('button', { name: '重新尝试' })).toBeVisible()
  await expect(detail.getByText(/已有 2 条证据、1 条笔记/)).toBeVisible()
  await detail.getByRole('button', { name: '从检查点续跑' }).click()
  await expect(detail.getByText('深度调研 / 第 2 次（从检查点续跑）')).toBeVisible()
  expect(state.writes).toEqual([{ action: 'resume', id: 'first' }])
  state.tasks[1].status = 'failed'
  state.tasks[1].stage = 'failed'
  await expect(detail.getByRole('button', { name: '重新尝试' })).toBeVisible()
  await expect(detail.getByRole('button', { name: '从检查点续跑' })).toHaveCount(0)
  await detail.getByRole('button', { name: '重新尝试' }).click()
  await expect(detail.getByText('深度调研 / 第 3 次')).toBeVisible()
  expect(state.writes).toEqual([{ action: 'resume', id: 'first' }, { action: 'retry', id: 'resume-child' }])
  await expect(page.locator('body')).toHaveJSProperty('scrollWidth', 390)
})

test('saved versions select independent exports and PDF citation preview; regeneration is explicit', async ({ page }) => {
  const old = report('一')
  const latest = report('二')
  const state = await install(page, [
    task('first', 'succeeded', { result: { report: old } }),
    task('second', 'succeeded', { retry_of: 'first', result: { report: latest } }),
  ])
  const work = page.getByRole('region', { name: '深度调研成果' })
  const article = work.getByRole('article', { name: '研究报告' })
  await expect(article.getByRole('heading', { name: '电池试验汇总 二' })).toBeVisible()
  await work.getByLabel('报告版本').selectOption('first')
  await expect(article.getByRole('heading', { name: '电池试验汇总 一' })).toBeVisible()
  for (const [label, suffix] of [['PDF', 'pdf'], ['DOCX', 'docx']]) {
    const [download] = await Promise.all([page.waitForEvent('download'), work.getByRole('link', { name: '下载 ' + label }).click()])
    expect(download.suggestedFilename()).toBe('first.' + suffix)
    expect(await readFile(await download.path(), 'utf8')).toContain(old.markdown)
  }
  await article.getByRole('button', { name: /打开引用 E1/ }).click()
  const panel = page.getByRole('complementary', { name: '引用来源' })
  await expect(panel.getByText(/已按原文坐标高亮引用/)).toBeVisible()
  await expect(panel.locator('iframe')).toHaveAttribute('src', /\/api\/evidence\/boxed\/highlight#page=2/)
  await panel.getByRole('button', { name: '查看引用 E2' }).click()
  await expect(panel.getByText(/暂无可用的精确坐标/)).toBeVisible()
  await expect(panel.locator('iframe')).toHaveAttribute('src', /\/api\/documents\/doc\/file#page=2/)
  await panel.getByRole('button', { name: '关闭来源' }).click()
  await page.reload()
  await expect(article.getByRole('heading', { name: '电池试验汇总 二' })).toBeVisible()
  await work.getByRole('button', { name: '生成新版报告' }).click()
  expect(state.writes).toEqual([])
  await work.getByRole('button', { name: '确认生成新版' }).click()
  await expect(article.getByRole('heading', { name: '电池试验汇总 二' })).toBeVisible()
  expect(state.writes).toEqual([{ action: 'regenerate', id: 'second' }])
})
