import { existsSync } from 'node:fs'
import { readFile } from 'node:fs/promises'
import { basename } from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'

const fixtureStage = process.env.STAGE3_FIXTURES ? 'stage3' : 'stage2b'
const bundle = fileURLToPath(new URL(`../../../artifacts/${fixtureStage}/web-dist/`, import.meta.url))
const host = 'http://stage2b-workbench.test'
const firstDocument = { id: 'doc', knowledge_base_id: 'base', filename: '合成资料.md', format: 'md', status: 'ready', chunk_count: 1 }
const anotherDocument = { ...firstDocument, id: 'extra', filename: '未选资料.md' }
const citation = {
  label: 'E1', evidence_id: 'evidence', source_kind: 'document', document_id: firstDocument.id,
  filename: firstDocument.filename, text: '来自合成资料的核验片段', locators: [{ section: '记录', paragraph: 2 }], file_url: null,
}
const scope = { document_ids: [firstDocument.id], allow_web: false, web_domains: [], web_date_from: null, web_date_to: null }
const note = { subquestion: '两份记录的口径是否相同？', finding: '两次测量日期不同。', gap: '缺少第三次测量。',
  conflict: '原始记录和摘要采用不同单位。', evidence_ids: [citation.evidence_id] }
const completeReport = { completion: 'complete', reason: null, markdown: '# 研究结论\n\n口径有差别。[E1]', citations: [citation] }
const partialReport = { completion: 'partial', reason: '最终综合失败，保留已保存工作。', markdown: '# 已取得的部分资料', citations: [] }

async function installFixture(page, initialStatus) {
  test.skip(!existsSync(`${bundle}index.html`), 'Build the isolated stage-2B frontend first.')
  let status = initialStatus
  let goal = '厘清测量口径差异。'
  let version = 3
  const submissions = []
  let cancellations = 0
  const conversation = { id: 'conversation', title: '合成调研会话', created_at: '', knowledge_base_id: 'base' }
  await page.route(`${host}/**`, async (route) => {
    const path = new URL(route.request().url()).pathname
    const list = (items) => route.fulfill({ json: { items } })
    const report = status === 'succeeded' ? completeReport : status === 'failed' ? partialReport : null
    const result = status === 'succeeded' ? { mode: 'research', answer: report.markdown,
      citations: report.citations, refused: false, degraded: false } : null
    const task = { id: 'research', mode: 'research', kind: 'answer', conversation_id: conversation.id,
      knowledge_base_id: 'base', created_at: '', status, stage: status, error: null, result }
    if (path === '/api/auth/me') return route.fulfill({ json: { user: { id: 'fixture', username: 'reader', is_demo: false } } })
    if (path === '/') return route.fulfill({ path: `${bundle}index.html` })
    if (path === '/workbench.svg') return route.fulfill({ path: `${bundle}workbench.svg` })
    if (path.startsWith('/assets/')) return route.fulfill({ path: `${bundle}assets/${basename(path)}` })
    if (path === '/api/knowledge-bases') return list([{ id: 'base', name: '调研资料库', created_at: '' }])
    if (path === '/api/documents') return list([firstDocument, anotherDocument])
    if (path === '/api/conversations') return list([conversation])
    if (path === '/api/conversations/conversation') return route.fulfill({ json: { ...conversation,
      messages: status ? [{ id: 'message', role: 'user', content: goal, task_id: task.id,
        citations: [], created_at: '', status: 'completed' }] : [] } })
    if (path === '/api/tasks') return list(status ? [task] : [])
    if (path === '/api/questions' && route.request().method() === 'POST') {
      const submission = route.request().postDataJSON()
      submissions.push(submission)
      status = 'running'
      goal = submission.question
      return route.fulfill({ status: 202, json: { task_id: task.id, conversation_id: conversation.id } })
    }
    if (path === '/api/tasks/research') return route.fulfill({ json: task })
    if (path === '/api/tasks/research/research') return route.fulfill({ json: { goal, scope, version,
      notes: [note], evidence: [citation], report } })
    if (path === '/api/tasks/research/events') return route.fulfill({ contentType: 'text/event-stream', body: ': fixture\n\n' })
    if (path === '/api/tasks/research/trace') return list([])
    if (path === '/api/tasks/research/cancel' && route.request().method() === 'POST') {
      status = 'cancelled'
      cancellations += 1
      return route.fulfill({ json: { ...task, status, stage: status } })
    }
    if (path === '/api/evidence/evidence') return route.fulfill({ json: citation })
    return route.fulfill({ status: 404, json: { error: { code: 'NOT_FOUND', message: 'Missing fixture route' } } })
  })
  await page.goto(host)
  return { submissions, cancellations: () => cancellations, updateNotes: () => { version += 1 } }
}

test('fixture: complete research report opens its citation, downloads and survives refresh', async ({ page }) => {
  await installFixture(page, 'succeeded')
  const work = page.getByRole('region', { name: '深度调研成果' })
  await expect(work.getByText('完整报告', { exact: true })).toBeVisible()
  await expect(work.getByText('研究笔记 · 版本 3 · 1 个子问题')).toBeVisible()
  await expect(work.getByText(/证据缺口：缺少第三次测量/)).toBeVisible()
  await expect(work.getByText(/来源矛盾：原始记录和摘要采用不同单位/)).toBeVisible()
  await expect(work.getByText('文档范围：合成资料.md')).toBeVisible()
  await expect(work.getByText('联网范围：不联网')).toBeVisible()

  const report = work.getByRole('article', { name: '研究报告' })
  await report.getByRole('button', { name: /打开引用 E1/ }).click()
  await expect(page.getByRole('region', { name: '提取片段' })).toContainText(citation.text)
  await page.getByRole('button', { name: '关闭来源' }).click()
  const [download] = await Promise.all([
    page.waitForEvent('download'), work.getByRole('button', { name: '下载报告 Markdown' }).click(),
  ])
  expect(download.suggestedFilename()).toBe('研究报告.md')
  const markdown = await readFile(await download.path(), 'utf8')
  expect(markdown).toContain(completeReport.markdown)
  expect(markdown).toContain('## 来源定位')
  expect(markdown).toContain(citation.filename + '（章节：记录 / 第 2 段）')
  await page.reload()
  await expect(report.getByRole('heading', { name: '研究结论' })).toBeVisible()
})

test('fixture: research submits only the selected document, updates notes, and keeps them after cancelling', async ({ page }) => {
  const fixture = await installFixture(page, null)
  const research = page.getByRole('radio', { name: '深度调研' })
  const allowWeb = page.getByRole('checkbox', { name: '允许联网' })
  await page.getByRole('radio', { name: 'Agent 查证' }).check()
  await allowWeb.check()
  await research.check()
  await expect(allowWeb).not.toBeChecked()
  await page.getByRole('checkbox', { name: `选择文档 ${firstDocument.filename}` }).check()
  const goal = '仅使用选中的文档调查口径差异。'
  await page.getByPlaceholder('输入研究目标…').fill(goal)
  await page.getByRole('button', { name: '发送问题' }).click()
  const work = page.getByRole('region', { name: '深度调研成果' })
  await expect(work.getByText(`研究目标：${goal}`)).toBeVisible()
  expect(fixture.submissions).toEqual([{ conversation_id: 'conversation', question: goal, mode: 'research', ...scope }])
  await expect(work.getByText('研究笔记 · 版本 3 · 1 个子问题')).toBeVisible()
  fixture.updateNotes()
  await expect(work.getByText('研究笔记 · 版本 4 · 1 个子问题')).toBeVisible({ timeout: 9000 })
  await page.getByRole('button', { name: '取消调研' }).click()
  await expect(work.getByText('部分成果', { exact: true })).toBeVisible()
  expect(fixture.cancellations()).toBe(1)
  await page.reload()
  await expect(work.getByText('研究笔记 · 版本 4 · 1 个子问题')).toBeVisible()
  await work.locator('[aria-label="子问题引用"]').getByRole('button').click()
  await expect(page.getByRole('region', { name: '提取片段' })).toContainText(citation.text)
})

test('fixture: synthesis failure retains the notes and distinguishes a partial report from a complete report', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 820 })
  await installFixture(page, 'failed')
  const work = page.getByRole('region', { name: '深度调研成果' })
  await expect(work.getByText('部分成果', { exact: true })).toBeVisible()
  await expect(work.getByText(partialReport.reason)).toBeVisible()
  await expect(work.getByRole('heading', { name: '已取得的部分资料' })).toBeVisible()
  await expect(work.getByRole('heading', { name: note.subquestion })).toBeVisible()
})
