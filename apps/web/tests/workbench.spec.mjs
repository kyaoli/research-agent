import { mkdir } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'

const artifacts = fileURLToPath(new URL('../../../artifacts/stage1/screenshots/', import.meta.url))
const fixture = (name) => fileURLToPath(new URL(`../../../tests/fixtures/stage1/documents/${name}`, import.meta.url))

function documentRow(page, name) {
  return page.locator('.document-item').filter({ has: page.getByRole('checkbox', { name: `选择文档 ${name}`, exact: true }) })
}

async function newBase(page, name) {
  await page.getByRole('complementary', { name: '资料与会话' }).getByRole('button', { name: '新建资料库' }).click()
  const dialog = page.getByRole('dialog', { name: '新建资料库' })
  await dialog.getByRole('textbox', { name: '资料库名称' }).fill(name)
  await dialog.getByRole('button', { name: '新建', exact: true }).click()
  await expect(dialog).toBeHidden()
  await expect(page.getByRole('combobox', { name: '选择资料库' }).locator('option:checked')).toHaveText(name)
}

test('real backend: upload, scoped answer, PDF page, conversation recovery, and mobile layout', async ({ page }) => {
  test.skip(!process.env.STAGE1_URL, 'Set STAGE1_URL to the same-origin FastAPI workbench on a test instance.')
  const run = new Date().toISOString().replace(/[:.]/g, '-')
  const existingBase = process.env.STAGE1_REUSE_BASE
  if (existingBase && !existingBase.startsWith('浏览器验收 ')) throw new Error('Reuse only an earlier disposable browser test library.')
  const base = existingBase || `浏览器验收 ${run}`
  const secondBase = `浏览器隔离 ${run}`
  const question = '甲型设备电池能连续供电几个小时？'
  const pageErrors = []
  page.on('pageerror', (error) => pageErrors.push(error.message))
  await mkdir(artifacts, { recursive: true })
  await page.goto('/')
  await expect(page.getByRole('button', { name: '使用帮助' })).toBeVisible()
  const pdf = documentRow(page, 'battery-a.pdf')
  const docx = documentRow(page, 'chamber.docx')
  const answer = page.getByRole('article', { name: '回答' })
  if (existingBase) {
    await page.getByRole('combobox', { name: '选择资料库' }).selectOption({ label: base })
    await page.getByRole('button', { name: question, exact: true }).click()
  } else {
    await newBase(page, base)
    await expect(page.getByRole('heading', { name: '先放入你的资料' })).toBeVisible()
    await page.getByRole('button', { name: '关闭提示' }).click()
    await page.screenshot({ path: `${artifacts}/01-empty.png` })

    const upload = page.getByLabel('选择要上传的文档文件')
    await upload.setInputFiles({ name: 'unsupported.csv', mimeType: 'text/csv', buffer: Buffer.from('test\n') })
    await expect(page.getByText('格式不支持，请选择 PDF、DOCX、TXT 或 Markdown。')).toBeVisible()
    await page.getByRole('button', { name: '关闭 unsupported.csv 的提示' }).click()
    await upload.setInputFiles([fixture('battery-a.pdf'), fixture('chamber.docx')])
    await expect(pdf.getByText('可提问')).toBeVisible({ timeout: 120_000 })
    await expect(docx.getByText('可提问')).toBeVisible({ timeout: 120_000 })
    await upload.setInputFiles(fixture('battery-a.pdf'))
    await expect(page.getByText('1 份文档已在库中，已保留原记录。')).toBeVisible()
    await expect(pdf).toHaveCount(1)
    await page.getByRole('button', { name: '关闭提示' }).click()

    // Keep the test reversible on a disposable library; unrelated libraries aren't touched.
    await newBase(page, secondBase)
    await expect(pdf).toHaveCount(0)
    await expect(page.getByRole('button', { name: '发送问题' })).toBeDisabled()
    await page.getByRole('combobox', { name: '选择资料库' }).selectOption({ label: base })
    await expect(pdf.getByText('可提问')).toBeVisible()

    await pdf.getByRole('checkbox').check()
    await expect(page.getByText('已选 1 份文档')).toBeVisible()
    await page.getByRole('textbox', { name: '输入你的问题' }).fill(question)
    const receipt = page.waitForResponse((response) =>
      new URL(response.url()).pathname === '/api/questions' && response.request().method() === 'POST',
    )
    const eventStream = page.waitForResponse((response) => /\/api\/tasks\/[^/]+\/events$/.test(new URL(response.url()).pathname))
    await page.getByRole('button', { name: '发送问题' }).click()
    const askResponse = await receipt
    expect(askResponse.status()).toBe(202)
    const body = askResponse.request().postDataJSON()
    expect(body.document_ids).toHaveLength(1)
    expect(body.question).toBe(question)
    expect((await eventStream).headers()['content-type']).toContain('text/event-stream')
  }
  await expect(answer).toContainText(/12\s*小时/, { timeout: 90_000 })
  await expect(page.getByRole('region', { name: '生成中的草稿' })).toHaveCount(0)
  const citation = answer.getByRole('button', { name: /打开引用 E\d+：battery-a\.pdf/ }).first()
  await citation.click()
  const sources = page.getByRole('complementary', { name: '引用来源' })
  await expect(sources.getByText('提取片段', { exact: true })).toBeVisible()
  await expect(sources.getByText(/电池续航为\s*12\s*小时/)).toBeVisible()
  const preview = sources.locator('iframe[title^="PDF 原文"]')
  await expect(preview).toHaveAttribute('src', /\/api\/(?:documents\/[^/]+\/file|evidence\/[^/]+\/highlight)#page=2(?:&|$)/)
  await expect(sources.getByRole('link', { name: '新标签页打开' })).toHaveAttribute('href', /#page=2$/)
  const zoom = sources.getByRole('combobox', { name: 'PDF 预览缩放' })
  await zoom.selectOption('75')
  await expect(preview).toHaveAttribute('src', /#page=2&zoom=75&/)
  await zoom.selectOption('0')
  const previewFile = await page.request.get((await preview.getAttribute('src')).split('#')[0])
  expect(previewFile.status()).toBe(200)
  expect(previewFile.headers()['content-type']).toContain('application/pdf')
  expect((await previewFile.body()).subarray(0, 4).toString()).toBe('%PDF')
  // The browser-native PDF viewer renders its surface after the document request finishes.
  await page.waitForTimeout(1000)
  await page.screenshot({ path: `${artifacts}/02-answer-sources.png` })
  await page.keyboard.press('Escape')
  await expect(sources).toHaveCount(0)
  await expect(citation).toBeFocused()

  await page.reload()
  await expect(answer).toContainText(/12\s*小时/)
  await expect(page.getByRole('combobox', { name: '选择资料库' }).locator('option:checked')).toHaveText(base)
  await expect(page.getByRole('button', { name: question, exact: true })).toHaveAttribute('aria-current', 'true')
  await page.getByRole('button', { name: '新建会话' }).click()
  await expect(page.getByRole('heading', { name: '你想从文档里了解什么？' })).toBeVisible()
  await page.getByRole('button', { name: question, exact: true }).click()
  await expect(answer).toContainText(/12\s*小时/)

  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('complementary', { name: '资料与会话' })).toBeHidden()
  await expect(page.locator('body')).toHaveJSProperty('scrollWidth', 390)
  await page.getByRole('button', { name: '打开资料与会话' }).click()
  const drawer = page.getByRole('dialog', { name: '资料与会话' })
  await expect(drawer).toBeVisible()
  await drawer.getByRole('button', { name: '关闭资料与会话' }).click()
  await expect(drawer).toHaveCount(0)
  await citation.click()
  const mobileSources = page.getByRole('dialog', { name: '引用来源' })
  await expect(mobileSources).toBeVisible()
  await expect(mobileSources.locator('iframe')).toHaveAttribute('src', /#page=2(?:&|$)/)
  await expect(page.locator('body')).toHaveJSProperty('scrollWidth', 390)
  await page.waitForTimeout(1000)
  await page.screenshot({ path: `${artifacts}/03-mobile-sources.png` })
  await mobileSources.getByRole('button', { name: '关闭来源' }).click()
  await page.setViewportSize({ width: 1440, height: 900 })

  await docx.getByRole('button', { name: 'chamber.docx 的操作' }).click()
  const reindex = page.waitForResponse((response) => new URL(response.url()).pathname.endsWith('/reindex'))
  await docx.getByRole('button', { name: '重建索引 chamber.docx' }).click()
  const reindexResponse = await reindex
  expect(reindexResponse.status()).toBe(202)
  const { task_id: taskId } = await reindexResponse.json()
  await expect.poll(async () => (await (await page.request.get(`/api/tasks/${taskId}`)).json()).status, {
    timeout: 120_000,
  }).toBe('succeeded')
  await expect(docx.getByText('可提问')).toBeVisible()

  await pdf.getByRole('button', { name: 'battery-a.pdf 的操作' }).click()
  await pdf.getByRole('button', { name: '删除文档 battery-a.pdf' }).click()
  await page.getByRole('dialog', { name: '删除文档' }).getByRole('button', { name: '确认删除' }).click()
  await expect(pdf).toHaveCount(0)
  await citation.click()
  await expect(sources.getByText('原文件已不可用。上方保留回答生成时的引用片段。')).toBeVisible()
  await expect(sources.locator('iframe')).toHaveCount(0)
  await expect(answer).toContainText(/12\s*小时/)
  expect(pageErrors).toEqual([])
})

test('real backend: upload retry, cancel ingestion, and retry a stopped task', async ({ page }) => {
  test.skip(!process.env.STAGE1_URL, 'Set STAGE1_URL to a disposable workbench instance.')
  await page.goto('/')
  await newBase(page, `浏览器任务验收 ${new Date().toISOString().replace(/[:.]/g, '-')}`)
  const upload = page.getByLabel('选择要上传的文档文件')
  const radio = documentRow(page, 'radio.txt')
  const scan = documentRow(page, 'battery-b-scan.pdf')
  let failUpload = true

  // Interrupt one upload in the browser; the actual retry reaches the original backend.
  await page.route('**/api/documents', async (route) => {
    if (failUpload && route.request().method() === 'POST') {
      failUpload = false
      await route.abort('failed')
    } else await route.continue()
  })
  await upload.setInputFiles(fixture('radio.txt'))
  await expect(page.getByText('无法连接到工作台。请检查网络后重试。')).toBeVisible()
  await page.getByRole('button', { name: '重试上传' }).click()
  await expect(radio.getByText('可提问')).toBeVisible({ timeout: 120_000 })

  const submitted = page.waitForResponse((response) =>
    new URL(response.url()).pathname === '/api/documents' && response.request().method() === 'POST',
  )
  await upload.setInputFiles(fixture('battery-b-scan.pdf'))
  const { task_id: originalTask } = await (await submitted).json()
  const cancellation = page.waitForResponse((response) => new URL(response.url()).pathname === `/api/tasks/${originalTask}/cancel`)
  await scan.getByRole('button', { name: '取消入库 battery-b-scan.pdf' }).click()
  expect((await cancellation).status()).toBe(200)
  await expect(scan.getByText('已取消', { exact: true })).toBeVisible({ timeout: 30_000 })
  const retry = page.waitForResponse((response) => new URL(response.url()).pathname === `/api/tasks/${originalTask}/retry`)
  await scan.getByRole('button', { name: '重试入库 battery-b-scan.pdf' }).click()
  const retryResponse = await retry
  expect(retryResponse.status()).toBe(202)
  const retryTask = await retryResponse.json()
  expect(retryTask.retry_of).toBe(originalTask)
  expect(retryTask.id).not.toBe(originalTask)
  await expect(scan.getByText('可提问')).toBeVisible({ timeout: 120_000 })

  const bad = documentRow(page, 'invalid-encoding.txt')
  await upload.setInputFiles({ name: 'invalid-encoding.txt', mimeType: 'text/plain', buffer: Buffer.from([0xff, 0xfe, 0xff]) })
  await expect(bad.getByText('入库失败', { exact: true })).toBeVisible({ timeout: 30_000 })
  await expect(bad.getByRole('button', { name: '重试入库 invalid-encoding.txt' })).toBeVisible()
})

test('saved evaluation: Word citation download and missing source state', async ({ page }) => {
  const base = process.env.STAGE1_EVALUATION_BASE
  test.skip(!process.env.STAGE1_URL || !base, 'Set STAGE1_EVALUATION_BASE to a completed synthetic trial evaluation library.')
  await page.goto('/')
  await page.getByRole('combobox', { name: '选择资料库' }).selectOption({ label: base })
  const turn = page.locator('.turn').filter({
    has: page.getByText('环境舱试验时设置的温度是多少？', { exact: true }),
  })
  await turn.getByRole('button', { name: /打开引用 E\d+：chamber\.docx/ }).first().click()
  const sources = page.getByRole('complementary', { name: '引用来源' })
  await expect(sources.getByText(/第 3 段/).first()).toBeVisible()
  await expect(sources.getByText(/环境舱温度设为\s*23\s*摄氏度/)).toBeVisible()
  await expect(sources.locator('iframe')).toHaveCount(0)
  const downloading = page.waitForEvent('download')
  await sources.getByRole('link', { name: '下载原文件' }).click()
  const downloaded = await downloading
  expect(downloaded.suggestedFilename()).toBe('chamber.docx')
  expect(await downloaded.failure()).toBeNull()
  await sources.getByRole('button', { name: '关闭来源' }).click()
  const unknown = page.locator('.turn').filter({
    has: page.getByText('What is the solar array manufacturer\'s warranty period?', { exact: true }),
  })
  await expect(unknown.getByText('这次回答没有可引用的文档片段。')).toBeVisible()
})
