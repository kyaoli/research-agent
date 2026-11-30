import { mkdir, mkdtemp, rm } from 'node:fs/promises'
import { basename, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'
import { build } from 'vite'

const host = 'http://review-workbench.test'
const webRoot = fileURLToPath(new URL('../', import.meta.url))
const artifactDir = fileURLToPath(new URL('../../../artifacts/report-review/', import.meta.url))
let bundle

test.beforeAll(async () => {
  await mkdir(artifactDir, { recursive: true })
  bundle = await mkdtemp(join(artifactDir, 'web-test-'))
  await build({ root: webRoot, build: { outDir: bundle }, logLevel: 'error' })
})
test.afterAll(async () => { if (bundle) await rm(bundle, { recursive: true, force: true }) })

const goal = '比较草案和现行规范的字符上限。'
const conversation = { id: 'chat', knowledge_base_id: 'base', title: '核对报告', created_at: '' }
const versions = [
  { id: 'old', title: '旧版', excerpt: '草案允许 512 个字符。', note: '草案的限制是什么？',
    rows: [{ section: '主要发现', text: '草案上限为 512 个字符。[E6]', labels: ['E6'], missing_numbers: [] }] },
  { id: 'new', title: '新版', excerpt: '规范规定最多 128 个 Unicode 字符。', note: '现行规范怎么写？',
    rows: [
      { section: '主要发现', text: '这里写成了 1128 个字符。[E6]', labels: ['E6'], missing_numbers: ['1128'] },
      { section: '逐项分析', text: '接口会为每次查询分配缓冲区。', labels: [], missing_numbers: [] },
      { section: '结论', text: '规范上限为 128 个字符。[E6]', labels: ['E6'], missing_numbers: [] },
    ] },
]

function versionData(version, index) {
  const { id, title, note, excerpt, rows } = version
  const doc = { id, filename: title + '规范.md', knowledge_base_id: 'base', format: 'md', status: 'ready' }
  const citation = { label: 'E6', source_kind: 'document', document_id: id, filename: doc.filename, evidence_id: id + '-ev',
    locators: [{ paragraph: 1 }], text: excerpt, file_url: '/api/documents/' + id + '/file' }
  const markdown = '# ' + title + '报告\n\n' + rows.map((row) => '## ' + row.section + '\n\n' + row.text).join('\n\n')
  const report = { completion: 'complete', markdown, citations: [citation], reason: null }
  const task = { id, kind: 'answer', mode: 'research', status: 'succeeded', stage: 'succeeded',
    created_at: '2026-11-20T00:0' + index + ':00Z', knowledge_base_id: 'base', conversation_id: 'chat',
    result: { answer: markdown, citations: [citation], report }, retry_of: index ? 'old' : null }
  const work = { goal, version: index + 1, report, notes: [{ subquestion: note, finding: '', gap: '', conflict: '', evidence_ids: [citation.evidence_id] }],
    evidence: [citation], scope: { allow_web: false, web_domains: [], document_ids: [id] } }
  return { doc, citation, task, work, rows }
}

async function install(page, running = false) {
  const data = versions.map(versionData)
  if (running) {
    Object.assign(data[1].task, { status: 'running', stage: 'researching', result: null })
    data[1].work.report = null
  }
  const tasks = data.map(({ task }) => task)
  const requests = []
  const writes = []
  page.on('request', (request) => {
    requests.push(new URL(request.url()).pathname)
    if (request.method() !== 'GET') writes.push(request.method())
  })
  await page.route(host + '/**', async (route) => {
    const path = new URL(route.request().url()).pathname
    if (route.request().method() !== 'GET') return route.abort()
    if (path === '/api/auth/me') return route.fulfill({ json: { user: { id: 'fixture', username: 'reader', is_demo: false } } })
    if (path === '/') return route.fulfill({ path: join(bundle, 'index.html') })
    if (path === '/workbench.svg' || path.startsWith('/assets/')) return route.fulfill({ path: join(bundle, path) })
    const reply = (json) => route.fulfill({ json })
    const list = (items) => reply({ items })
    if (path === '/api/knowledge-bases') return list([{ id: 'base', name: '报告核对' }])
    if (path === '/api/documents') return list(data.map(({ doc }) => doc))
    if (path === '/api/conversations') return list([conversation])
    if (path === '/api/conversations/chat') return reply({ ...conversation, messages: [
      { role: 'user', id: 'question', task_id: 'old', content: goal, citations: [], status: 'completed' },
    ] })
    if (path === '/api/tasks') return list(tasks)
    for (const { task, work, citation, rows } of data) {
      if (path === '/api/evidence/' + citation.evidence_id) return reply(citation)
      const prefix = '/api/tasks/' + task.id
      if (path === prefix) return reply(task)
      if (!path.startsWith(prefix + '/')) continue
      switch (basename(path)) {
        case 'research': return reply(work)
        case 'report-review': return reply({ rows })
        case 'history': return reply({ attempts: tasks })
        case 'trace': return list([])
        case 'events': return route.fulfill({ contentType: 'text/event-stream', body: 'retry: 60000\n\n' })
      }
    }
    return route.fulfill({ status: 404, json: { error: { code: 'NOT_FOUND' } } })
  })
  await page.goto(host)
  const work = page.getByRole('region', { name: '深度调研成果' })
  const select = work.getByLabel('查看报告版本')
  await expect(select).toHaveValue(running ? 'old' : 'new')
  return { work, select, review: work.locator('details.report-review'), data, requests, writes }
}

test('report review loads on demand, compares actual excerpts and follows the selected version on a narrow screen', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  const { work, select, review, requests, writes } = await install(page)
  const notebook = work.getByRole('region', { name: '所选报告的研究记录' })
  await expect(notebook.getByRole('heading', { name: versions[1].note })).toBeVisible()
  expect(requests.filter((path) => path.endsWith('/report-review'))).toEqual([])
  await review.getByText('逐段核对', { exact: true }).click()
  await expect(review.getByRole('button', { name: '需要核对（2）' })).toHaveAttribute('aria-pressed', 'true')
  await expect(review.getByText(versions[1].rows[0].text, { exact: true })).toBeVisible()
  await expect(review.getByText('所引摘录中未见数字 1128。')).toBeVisible()
  await expect(review.locator('blockquote')).toHaveText(versions[1].excerpt)
  await expect(review.getByText('本段未标注引用。')).toBeVisible()
  await expect(review.getByText(versions[1].rows[2].text, { exact: true })).toHaveCount(0)
  await review.getByRole('button', { name: '查看 E6 原文' }).click()
  await expect(page.getByRole('region', { name: '提取片段' })).toHaveText('提取片段' + versions[1].excerpt)
  await page.getByRole('button', { name: '关闭来源' }).click()
  await review.getByRole('button', { name: '查看全部（3）' }).click()
  await expect(review.getByText(versions[1].rows[2].text, { exact: true })).toBeVisible()
  await select.selectOption('old')
  await expect(notebook.getByRole('heading', { name: versions[0].note })).toBeVisible()
  await expect(notebook.getByText(versions[1].note)).toHaveCount(0)
  await expect(notebook.locator('[aria-label="已保存的证据"]')).toHaveText('E6旧版规范.md')
  await expect(review.getByRole('button', { name: '需要核对（0）' })).toHaveAttribute('aria-pressed', 'true')
  await review.getByRole('button', { name: '查看全部（1）' }).click()
  await expect(review.locator('blockquote')).toHaveText(versions[0].excerpt)
  await review.getByRole('button', { name: '查看 E6 原文' }).click()
  await expect(page.getByRole('region', { name: '提取片段' })).toContainText(versions[0].excerpt)
  await page.getByRole('button', { name: '关闭来源' }).click()
  await expect(page.locator('body')).toHaveJSProperty('scrollWidth', 390)
  expect(requests.filter((path) => path.endsWith('/report-review'))).toEqual([
    '/api/tasks/new/report-review', '/api/tasks/old/report-review',
  ])
  expect(writes).toEqual([])
})

test('slow old results stay out of the current report and notebook during a rapid version switch', async ({ page }) => {
  const { work, select, review, data } = await install(page)
  const notebook = work.getByRole('region', { name: '所选报告的研究记录' })
  await review.locator('summary').click()
  await expect(review.getByText('所引摘录中未见数字 1128。')).toBeVisible()
  let release
  const gate = new Promise((resolve) => { release = resolve })
  const received = []
  const completed = []
  await page.route(/\/api\/tasks\/old\/(research|report-review)$/, async (route) => {
    const suffix = basename(new URL(route.request().url()).pathname)
    received.push(suffix)
    await gate
    await route.fulfill({ json: suffix === 'research' ? data[0].work : { rows: data[0].rows } })
    completed.push(suffix)
  })
  try {
    await select.selectOption('old')
    await expect.poll(() => received.length).toBe(2)
    await expect(review.getByText('正在读取此版本的核对段落…')).toBeVisible()
    await expect(notebook.getByText('正在读取研究记录…')).toBeVisible()
    await expect(notebook.getByText(versions[1].note)).toHaveCount(0)
    await expect(review.locator('blockquote')).toHaveCount(0)
    await select.selectOption('new')
  } finally { release() }
  await expect.poll(() => completed.length).toBe(2)
  await expect(review.locator('blockquote')).toHaveText(versions[1].excerpt)
  await expect(notebook.getByRole('heading', { name: versions[1].note })).toBeVisible()
  await expect(notebook.getByText(versions[0].note)).toHaveCount(0)
})

test('failed reads retry the selected historical version while its published report remains available', async ({ page }) => {
  const { work, select, review, writes } = await install(page)
  const counts = { 'report-review': 0, research: 0 }
  await page.route(/\/api\/tasks\/old\/(research|report-review)$/, async (route) => {
    const suffix = basename(new URL(route.request().url()).pathname)
    counts[suffix]++
    if (counts[suffix] > 1) return route.fallback()
    return route.fulfill({ status: 503, json: { error: { code: 'TEMPORARY' } } })
  })
  await select.selectOption('old')
  await review.locator('summary').click()
  await expect(work.getByRole('heading', { name: '旧版报告' })).toBeVisible()
  await expect(review.getByText(/暂时无法读取此版本/)).toBeVisible()
  await work.getByRole('button', { name: '重新加载研究记录' }).click()
  await expect(work.getByRole('heading', { name: versions[0].note })).toBeVisible()
  await review.getByRole('button', { name: '重新加载核对段落' }).click()
  await review.getByRole('button', { name: '查看全部（1）' }).click()
  await expect(review.locator('blockquote')).toHaveText(versions[0].excerpt)
  expect(counts).toEqual({ research: 2, 'report-review': 2 })
  expect(writes).toEqual([])
})

test('a running revision still polls its own notes beside the saved report', async ({ page }) => {
  const { work, review, data, requests } = await install(page, true)
  const active = work.getByRole('region', { name: '本次调研进度' })
  const saved = work.getByRole('region', { name: '所选报告的研究记录' })
  await expect(active.getByRole('heading', { name: versions[1].note })).toBeVisible()
  await expect(saved.getByRole('heading', { name: versions[0].note })).toBeVisible()
  await review.locator('summary').click()
  await review.getByRole('button', { name: '查看全部（1）' }).click()
  await expect(review.locator('blockquote')).toHaveText(versions[0].excerpt)
  data[1].work.notes[0].finding = '后台刚保存的新发现'
  await expect(active.getByText(/后台刚保存的新发现/)).toBeVisible({ timeout: 9000 })
  await expect(saved.getByText(/后台刚保存的新发现/)).toHaveCount(0)
  expect(requests.filter((path) => path.endsWith('/report-review'))).toEqual(['/api/tasks/old/report-review'])
})
