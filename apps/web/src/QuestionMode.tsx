import { BookOpen, Globe, NotebookPen, Search } from 'lucide-react'
import { useEffect, useRef } from 'react'
import type { QuestionMode, QuestionOptions } from './api'

export type QuestionSettings = {
  mode: QuestionMode
  allowWeb: boolean
  domains: string
  dateFrom: string
  dateTo: string
}

export const defaultQuestionSettings: QuestionSettings = {
  mode: 'rag', allowWeb: false, domains: '', dateFrom: '', dateTo: '',
}

const domainPattern = /^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i
const datePattern = /^(?!0000)\d{4}-\d{2}-\d{2}$/

export function questionOptions(settings: QuestionSettings): QuestionOptions | string | undefined {
  if (settings.mode === 'rag') return undefined
  let domains: string[] = []
  if (settings.allowWeb) {
    const entries = settings.domains.toLowerCase().split(/[,，\s]+/u).filter(Boolean)
    domains = [...new Set(entries.map((domain) => domain.replace(/\.$/, '')))]
    if (domains.length > 4) return '最多填写 4 个网站域名。'
    if (domains.some((domain) => !domainPattern.test(domain) || /(?:^|\.)\d+$/.test(domain))) {
      return '请填写网站域名，例如 example.org。'
    }
    if ([settings.dateFrom, settings.dateTo].some((date) => date && !datePattern.test(date))) {
      return '请填写四位年份的有效日期。'
    }
    if (settings.dateFrom && settings.dateTo && settings.dateFrom > settings.dateTo) {
      return '结束日期不能早于起始日期。'
    }
  }
  return {
    mode: settings.mode,
    allow_web: settings.allowWeb,
    web_domains: domains,
    web_date_from: settings.allowWeb && settings.dateFrom ? settings.dateFrom : null,
    web_date_to: settings.allowWeb && settings.dateTo ? settings.dateTo : null,
  }
}

export function QuestionModeControls({
  value, onChange, disabled, error,
}: {
  value: QuestionSettings
  onChange: (value: QuestionSettings) => void
  disabled: boolean
  error?: string
}) {
  const filters = useRef<HTMLDetailsElement>(null)
  useEffect(() => {
    if (error && filters.current) filters.current.open = true
  }, [error])

  function changeMode(mode: QuestionMode) {
    onChange({ ...value, mode, allowWeb: false })
  }

  return (
    <div className="question-mode-controls">
      <div className="question-mode-row">
        <fieldset className="question-mode-switch" disabled={disabled}>
          <legend className="sr-only">回答方式</legend>
          <label>
            <input type="radio" name="question-mode" checked={value.mode === 'rag'} onChange={() => changeMode('rag')} />
            <span><BookOpen size={14} /> 文档问答</span>
          </label>
          <label>
            <input type="radio" name="question-mode" checked={value.mode === 'agent'} onChange={() => changeMode('agent')} />
            <span><Search size={14} /> Agent 查证</span>
          </label>
          <label>
            <input type="radio" name="question-mode" checked={value.mode === 'research'} onChange={() => changeMode('research')}
              aria-describedby="research-mode-hint" />
            <span><NotebookPen size={14} /> 深度调研</span>
          </label>
        </fieldset>
        {value.mode !== 'rag' && <label className="allow-web-control">
          <input type="checkbox" checked={value.allowWeb} disabled={disabled}
            aria-describedby="web-consent-hint"
            onChange={(event) => onChange({ ...value, allowWeb: event.target.checked })} />
          <Globe size={14} /> 允许联网
        </label>}
      </div>
      {value.mode === 'research' && <p className="web-consent-hint" id="research-mode-hint">
        拆解研究目标，多轮补查，保存笔记并生成带引用的报告。
      </p>}
      {value.mode !== 'rag' && value.allowWeb && (
        <details className="web-filters" ref={filters}>
          <summary>网页筛选</summary>
          <fieldset disabled={disabled}>
            <legend className="sr-only">网页筛选条件</legend>
            <label className="domain-filter">
              限定域名
              <input type="text" placeholder="例如 example.org" value={value.domains}
                onChange={(event) => onChange({ ...value, domains: event.target.value })}
                aria-describedby="domain-filter-help" />
              <span id="domain-filter-help">最多 4 个域名，用逗号分隔</span>
            </label>
            <label>最早发布日期
              <input type="date" value={value.dateFrom}
                onChange={(event) => onChange({ ...value, dateFrom: event.target.value })} />
            </label>
            <label>最晚发布日期
              <input type="date" value={value.dateTo}
                onChange={(event) => onChange({ ...value, dateTo: event.target.value })} />
            </label>
          </fieldset>
          {error && <p className="web-filters-error" role="alert">{error}</p>}
        </details>
      )}
      {value.mode !== 'rag' && <p className="web-consent-hint" id="web-consent-hint">
        开启后，必要的搜索词会发送给 DeepSeek。
      </p>}
    </div>
  )
}
