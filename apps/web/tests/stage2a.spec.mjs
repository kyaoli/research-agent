import { existsSync } from 'node:fs'
import { mkdir } from 'node:fs/promises'
import { basename } from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'

const stage = fileURLToPath(new URL('../../../artifacts/stage2a/', import.meta.url))
const fixtureStage = process.env.STAGE3_FIXTURES ? 'stage3' : process.env.STAGE2B_FIXTURES ? 'stage2b' : 'stage2a'
const bundle = fileURLToPath(new URL(`../../../artifacts/${fixtureStage}/web-dist`, import.meta.url))
const screenshots = `${stage}/screenshots`

test('fixture: networking defaults off, filters validate, and past attempts keep separate observations', async ({ page }) => {
  test.skip(!existsSync(`${bundle}/index.html`), 'Build the isolated frontend first.')
  const host = 'http://workbench.test:18114'
  const submissions = []
  let showHistory = false
  const attempt = {
    kind: 'answer', mode: 'agent', allow_web: false, conversation_id: 'conversation', knowledge_base_id: 'base',
    created_at: '2026-01-01T00:00:00Z', result: null,
  }
  const cancelled = { ...attempt, id: 'cancelled', status: 'cancelled', stage: 'cancelled', error: { code: 'CANCELLED' } }
  const budget = { ...attempt, id: 'budget', retry_of: cancelled.id, status: 'failed', stage: 'failed', error: { code: 'BUDGET_EXCEEDED' } }
  const legacyCitation = {
    label: 'E1', evidence_id: 'legacy-evidence', document_id: 'legacy-document', filename: '旧版测试.pdf',
    text: '合成的旧版引用片段', locators: [{ page_number: 2 }], file_url: '/api/documents/legacy-document/file',
  }
  const legacyTask = {
    id: 'legacy', kind: 'answer', conversation_id: 'conversation', knowledge_base_id: 'base',
    created_at: attempt.created_at, status: 'succeeded', stage: 'completed', error: null,
    result: { answer: '旧版文档回答。[E1]', citations: [legacyCitation], refused: false, degraded: false },
  }
  const legacyDoc = {
    id: 'legacy-document', knowledge_base_id: 'base', filename: legacyCitation.filename,
    format: 'pdf', status: 'ready', error: null, created_at: attempt.created_at, chunk_count: 1,
  }
  const recorded = (task, seq, type, data = {}) => ({ task_id: task.id, seq, type, data, created_at: attempt.created_at })
  await page.route(`${host}/**`, async (route) => {
    const path = new URL(route.request().url()).pathname
    const list = (items) => route.fulfill({ json: { items } })
    if (path === '/api/auth/me') return route.fulfill({ json: { user: { id: 'fixture', username: 'reader', is_demo: false } } })
    if (path === '/') return route.fulfill({ path: `${bundle}/index.html` })
    if (path === '/workbench.svg') return route.fulfill({ path: `${bundle}/workbench.svg` })
    if (path.startsWith('/assets/')) return route.fulfill({ path: `${bundle}/assets/${basename(path)}` })
    if (path === '/api/knowledge-bases') return list([{ id: 'base', name: '合成空资料库', created_at: '' }])
    if (path === '/api/conversations') return list([{ id: 'conversation', title: '合成会话', created_at: '', knowledge_base_id: 'base' }])
    if (path === '/api/conversations/conversation') {
      const messages = showHistory ? [
        { id: 'legacy-user', role: 'user', content: '旧版文档问题', task_id: 'legacy', citations: [], status: 'completed' },
        { id: 'legacy-answer', role: 'assistant', content: legacyTask.result.answer, task_id: 'legacy',
          citations: [legacyCitation], status: 'completed' },
        { id: 'user-message', role: 'user', content: '合成任务的历史问题',
          task_id: cancelled.id, citations: [], status: 'completed' },
      ].map((message) => ({ ...message, created_at: attempt.created_at })) : []
      return route.fulfill({ json: { id: 'conversation', title: '合成会话', created_at: '', knowledge_base_id: 'base', messages } })
    }
    if (path === '/api/questions' && route.request().method() === 'POST') {
      submissions.push(route.request().postDataJSON())
      return route.fulfill({ status: 503, json: { error: { code: 'SOURCE_UNAVAILABLE', message: '模拟不可用' } } })
    }
    if (path === '/api/documents') return list(showHistory ? [legacyDoc] : [])
    if (path === '/api/tasks') return list(showHistory ? [budget, cancelled, legacyTask] : [])
    if (path === '/api/evidence/legacy-evidence') return route.fulfill({ json: legacyCitation })
    if (path === '/api/tasks/cancelled/trace') {
      return list([
        recorded(cancelled, 1, 'model.started'),
        recorded(cancelled, 2, 'tool.started', { name: 'read_source', call_id: 'read' }),
        recorded(cancelled, 3, 'cancelled'),
      ])
    }
    if (path === '/api/tasks/budget/trace') {
      return list([
        recorded(budget, 1, 'model.started'),
        recorded(budget, 3, 'tool.started', {
          name: 'search_documents', call_id: 'find', arguments: { query: '合成检索词', thinking: '隐藏字段探针' },
        }),
        recorded(budget, 4, 'tool.completed', { name: 'search_documents', call_id: 'find', status: 'partial', truncated: true }),
        recorded(budget, 5, 'model.started'),
        recorded(budget, 6, 'failed'),
      ])
    }
    return route.fulfill({ status: 404, json: { error: { code: 'NOT_FOUND', message: 'No fixture route' } } })
  })
  await page.setViewportSize({ width: 390, height: 820 })
  await page.goto(host)
  const rag = page.getByRole('radio', { name: '文档问答' })
  const agent = page.getByRole('radio', { name: 'Agent 查证' })
  const allowWeb = page.getByRole('checkbox', { name: '允许联网' })
  const send = page.getByRole('button', { name: '发送问题' })
  await expect(rag).toBeChecked()
  await expect(allowWeb).toHaveCount(0)
  await agent.check()
  await expect(allowWeb).not.toBeChecked()
  await expect(page.locator('.web-filters')).toHaveCount(0)
  await page.getByRole('textbox', { name: '输入你的问题' }).fill('用于浏览器测试的合成问题。')
  await expect(send).toBeDisabled()
  await allowWeb.check()
  await expect(page.getByText('仅查网页')).toBeVisible()
  const filters = page.locator('.web-filters')
  await expect(filters).not.toHaveAttribute('open')
  await filters.locator('summary').click()
  await page.getByLabel('限定域名').fill('https://example.org/path')
  await send.click()
  await expect(page.getByText('请填写网站域名，例如 example.org。')).toBeVisible()
  expect(submissions).toHaveLength(0)
  await page.getByLabel('限定域名').fill('Example.org，docs.example.org')
  await page.getByLabel('最早发布日期').fill('2026-05-10')
  await page.getByLabel('最晚发布日期').fill('2026-05-09')
  await send.click()
  await expect(page.getByText('结束日期不能早于起始日期。')).toBeVisible()
  expect(submissions).toHaveLength(0)
  await page.getByLabel('最晚发布日期').fill('2026-05-11')
  await send.click()
  await expect(page.getByText(fixtureStage === 'stage3' ? '发送结果待确认。工作台将查询原提交。'
    : '问题未发送。你的文字已保留，请再试一次。')).toBeVisible()
  expect(submissions).toEqual([{
    conversation_id: 'conversation',
    question: '用于浏览器测试的合成问题。',
    document_ids: [],
    mode: 'agent',
    allow_web: true,
    web_domains: ['example.org', 'docs.example.org'],
    web_date_from: '2026-05-10',
    web_date_to: '2026-05-11',
  }])
  await rag.check()
  await agent.check()
  await expect(allowWeb).not.toBeChecked()
  await expect(filters).toHaveCount(0)
  await expect(page.locator('body')).toHaveJSProperty('scrollWidth', 390)

  showHistory = true
  await page.reload()
  await expect(page.getByText('已达到查证上限', { exact: true })).toBeVisible()
  const history = page.locator('.agent-trace')
  await expect(history.getByText('联网未开启')).toBeVisible()
  await history.locator('summary').click()
  await expect(history.getByText('2 次模型调用', { exact: true })).toBeVisible()
  await expect(history.getByText('合成检索词')).toBeVisible()
  await expect(history.getByText('结果已截断')).toBeVisible()
  await expect(history.getByText('隐藏字段探针')).toHaveCount(0)
  await history.getByRole('combobox', { name: '查看查证尝试' }).selectOption(cancelled.id)
  await expect(history.getByText('1 次模型调用', { exact: true })).toBeVisible()
  await expect(history.locator('.trace-step-status')).toHaveText('已取消')
  await expect(history.getByText('结果已截断')).toHaveCount(0)
  const legacy = page.locator('.turn').filter({ hasText: '旧版文档问题' })
  await expect(legacy.locator('.agent-trace')).toHaveCount(0)
  await legacy.getByRole('button', { name: '打开引用 E1：旧版测试.pdf' }).click()
  const oldSource = page.getByRole('dialog', { name: '引用来源' })
  await expect(oldSource.getByRole('region', { name: '提取片段' })).toContainText('合成的旧版引用片段')
  await expect(oldSource.locator('iframe')).toHaveAttribute('src', /#page=2(?:&|$)/)
})

async function resultsByBase(api, baseName) {
  const { items: bases } = await (await api.get('/api/knowledge-bases')).json()
  const base = bases.find((item) => item.name === baseName)
  expect(base, `Expected a saved evaluation library named ${baseName}`).toBeTruthy()
  const query = `?knowledge_base_id=${encodeURIComponent(base.id)}`
  const [{ items: tasks }, { items: conversations }] = await Promise.all([
    api.get(`/api/tasks${query}`).then((r) => r.json()),
    api.get(`/api/conversations${query}`).then((r) => r.json()),
  ])
  return { tasks, conversations }
}

async function openTurn(page, base, task, tasks, conversations) {
  const conversation = conversations.find((item) => item.id === task.conversation_id)
  const details = await (await page.request.get(`/api/conversations/${conversation.id}`)).json()
  let original = task
  while (original.retry_of) original = tasks.find((item) => item.id === original.retry_of)
  const message = details.messages.find((item) => item.role === 'user' && item.task_id === original.id)
  await page.goto('/')
  await page.getByRole('combobox', { name: '选择资料库' }).selectOption({ label: base })
  await page.getByRole('button', { name: conversation.title, exact: true }).click()
  const locate = () => page.locator('.turn').filter({ has: page.getByText(message.content, { exact: true }) }).last()
  await expect(locate()).toBeVisible({ timeout: 15_000 })
  return locate()
}

test('saved evaluation: mixed sources, observations and attempt settings survive a refresh', async ({ page }) => {
  const base = process.env.STAGE2A_EVALUATION_BASE
  test.skip(!process.env.STAGE2A_URL || !base, 'Use a completed synthetic/public mixed-source evaluation library.')
  const { tasks, conversations } = await resultsByBase(page.request, base)
  const task = tasks.find((candidate) => candidate.mode === 'agent' && candidate.status === 'succeeded'
    && candidate.result?.citations?.some((cite) => cite.source_kind === 'web')
    && candidate.result.citations.some((cite) => cite.source_kind !== 'web'))
  expect(task, 'Expected a completed Agent answer citing both document and web sources').toBeTruthy()
  const web = task.result.citations.find((cite) => cite.source_kind === 'web')
  const document = task.result.citations.find((cite) => cite.source_kind !== 'web')
  const traceResponse = await page.request.get(`/api/tasks/${task.id}/trace`)
  expect(traceResponse.ok()).toBeTruthy()
  const { items: trace } = await traceResponse.json()
  const modelCount = task.result.model_requests ?? trace.filter((event) => event.type === 'model.started').length
  expect(modelCount).toBeGreaterThan(0)
  expect(trace.some((event) => event.type === 'tool.completed' && event.data.name === 'fetch_web_source')).toBeTruthy()
  const turn = await openTurn(page, base, task, tasks, conversations)
  const panel = turn.locator('.agent-trace')
  const traceHeading = panel.locator(':scope > summary')
  await traceHeading.click()
  await expect(panel.getByText(`${modelCount} 次模型调用`, { exact: true })).toBeVisible()
  await expect(panel.getByText('已允许联网')).toBeVisible()
  if (task.web_domains?.length) await expect(panel.getByText(`限定域名 ${task.web_domains.join('、')}`)).toBeVisible()
  await expect(panel.getByText('查找文档', { exact: true }).first()).toBeVisible()
  await expect(panel.getByText('抓取网页', { exact: true }).first()).toBeVisible()
  await expect(panel.getByText('已抓取原文快照').first()).toBeVisible()
  const searches = trace.filter((event) => event.type === 'tool.completed' && event.data.name === 'search_web' && event.data.candidate_ids?.length)
  if (searches.length) await expect(panel.getByText(/个候选，只有摘要/).first()).toBeVisible()
  const excerpts = panel.locator('.trace-excerpts').first()
  await excerpts.locator('summary').click()
  await expect(excerpts.locator('blockquote').first()).toBeVisible()
  await excerpts.locator('summary').click()
  await expect(panel).toHaveAttribute('open')

  const answer = turn.getByRole('article', { name: '回答' })
  const source = page.getByRole('complementary', { name: '引用来源' })
  await answer.getByRole('button', { name: `打开引用 ${web.label}：${web.title || web.filename}`, exact: true }).first().click()
  await expect(source.getByRole('region', { name: '快照片段' })).toContainText(web.text)
  await expect(source.locator('time')).toHaveAttribute('datetime', new Date(web.fetched_at).toISOString())
  await expect(source.getByRole('link').first()).toHaveAttribute('href', new URL(web.url).href)
  await expect(source.locator('iframe')).toHaveCount(0)
  const pane = await page.locator('.conversation-pane').boundingBox()
  const header = await page.locator('.conversation-header').boundingBox()
  const composer = await page.locator('.composer').boundingBox()
  expect(header.x + header.width).toBeLessThanOrEqual(pane.x + pane.width + 1)
  expect(composer.x + composer.width).toBeLessThanOrEqual(pane.x + pane.width + 1)
  await mkdir(screenshots, { recursive: true })
  await page.screenshot({ path: `${screenshots}/01-web-source-and-trace.png` })
  await traceHeading.evaluate((element) => element.scrollIntoView({ block: 'start' }))
  await page.screenshot({ path: `${screenshots}/03-saved-trace.png` })

  await source.getByRole('button', { name: `查看引用 ${document.label}` }).click()
  await expect(source.getByRole('region', { name: '提取片段' })).toBeVisible()
  const pageNumber = document.locators.find((item) => item.page_number)?.page_number
  if (pageNumber) await expect(source.locator('iframe')).toHaveAttribute('src', new RegExp(`#page=${pageNumber}(?:&|$)`))
  await source.getByRole('button', { name: '关闭来源' }).click()
  await page.reload()
  await expect(answer).toBeVisible()
  await expect(page.getByRole('radio', { name: '文档问答' })).toBeChecked()
  await traceHeading.click()
  await expect(panel.getByText('抓取网页', { exact: true }).first()).toBeVisible()
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.locator('body')).toHaveJSProperty('scrollWidth', 390)
  await answer.getByRole('button', { name: `打开引用 ${web.label}：${web.title || web.filename}`, exact: true }).first().click()
  const mobile = page.getByRole('dialog', { name: '引用来源' })
  await expect(mobile.getByRole('region', { name: '快照片段' })).toBeVisible()
  await page.screenshot({ path: `${screenshots}/02-mobile-web-source.png` })
})
