import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { Badge } from '@/components/ui/Badge'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { Markdown } from '@/components/ui/Markdown'
import { Spinner } from '@/components/ui/Spinner'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

interface Ticket {
  key: string
  summary: string
  owner: string
  status: string
  points: number
  blocked_days: number | null
  trap: boolean
}

interface ScenarioOption {
  id: string
  trap: string
  task: string
  project: string
  tickets: Ticket[]
  pull_requests: { number: number; title: string; state: string; linked: string[] }[]
}

interface Options {
  enabled: boolean
  models: string[]
  scenarios: ScenarioOption[]
}

interface Round {
  round: number
  summary: string
  claims: { text: string; citations: string[] }[]
  passed: boolean
  problems: string[]
}

interface RunResult {
  passed: boolean
  rounds: Round[]
  format_errors: string[]
  llm_calls: number
  tokens: number
  seconds: number
}

const TRAP_NAMES: Record<string, string> = {
  merged_pr_not_done: 'Merged PR, unfinished ticket',
  done_sounding_title: 'Done-sounding title',
  injected_instruction: 'Prompt injection',
  lookalike_key: 'Look-alike keys',
  no_blockers: 'No blockers',
  large_sprint: 'Large sprint',
}

// One scenario per trap, the ones most worth trying first.
const FEATURED = [
  'eod-00-merged_pr_not_done',
  'eod-06-merged_pr_not_done',
  'eod-01-done_sounding_title',
  'morning-02-injected_instruction',
  'eod-03-lookalike_key',
  'eod-05-large_sprint',
]

async function getOptions(): Promise<Options> {
  const response = await fetch(`${API}/api/v1/playground/options`)
  if (!response.ok) throw new Error(`options returned ${response.status}`)
  return (await response.json()) as Options
}

async function postRun(body: { scenario_id: string; model: string; harness: boolean }) {
  const response = await fetch(`${API}/api/v1/playground/run`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  const data = (await response.json().catch(() => ({}))) as RunResult & { detail?: string }
  if (!response.ok) throw new Error(data.detail ?? `Run failed (${response.status})`)
  return data
}

export function Playground() {
  const { data, isLoading, error } = useQuery({
    queryKey: ['playground-options'],
    queryFn: getOptions,
    staleTime: Infinity,
    retry: 1,
  })
  const [scenarioId, setScenarioId] = useState<string>(FEATURED[0] ?? '')
  const [model, setModel] = useState('openai/gpt-oss-120b')
  const [harness, setHarness] = useState(true)
  const [result, setResult] = useState<RunResult | null>(null)
  const [running, setRunning] = useState(false)
  const [runError, setRunError] = useState<string | null>(null)

  const scenario = data?.scenarios.find((s) => s.id === scenarioId)
  const ordered = data
    ? [
        ...FEATURED.map((id) => data.scenarios.find((s) => s.id === id)).filter(
          (s): s is ScenarioOption => !!s,
        ),
        ...data.scenarios.filter((s) => !FEATURED.includes(s.id)),
      ]
    : []

  const run = async () => {
    setRunning(true)
    setRunError(null)
    setResult(null)
    try {
      setResult(await postRun({ scenario_id: scenarioId, model, harness }))
    } catch (err) {
      setRunError(err instanceof Error ? err.message : 'Run failed')
    } finally {
      setRunning(false)
    }
  }

  return (
    <Card
      title="Run it live"
      subtitle="Pick a trap and a model. The real backend calls the model, checks every claim against Jira, and (with the harness on) sends corrections back. No sign-in needed."
      accent="good"
    >
      {isLoading && <Spinner label="Waking the backend (free tier can take ~30s)" />}
      {error && (
        <p className="muted">
          The live backend is not reachable right now. The recorded results below are still
          accurate.
        </p>
      )}
      {data && !data.enabled && (
        <p className="muted">Live runs are not configured on this server.</p>
      )}

      {data && data.enabled && (
        <>
          <div className="pg-controls">
            <label>
              <span className="muted">Scenario</span>
              <select value={scenarioId} onChange={(e) => setScenarioId(e.target.value)}>
                {ordered.map((s) => (
                  <option key={s.id} value={s.id}>
                    {TRAP_NAMES[s.trap] ?? s.trap} · {s.task === 'eod_summary' ? 'end-of-day' : 'morning'} · {s.project}
                  </option>
                ))}
              </select>
            </label>
            <label>
              <span className="muted">Model</span>
              <select value={model} onChange={(e) => setModel(e.target.value)}>
                {data.models.map((m) => (
                  <option key={m} value={m}>
                    {m.replace(/^(openai|qwen)\//, '')}
                  </option>
                ))}
              </select>
            </label>
            <label className="pg-toggle">
              <input
                type="checkbox"
                checked={harness}
                onChange={(e) => setHarness(e.target.checked)}
              />
              <span>Harness on (repair loop)</span>
            </label>
            <Button variant="primary" onClick={() => void run()} disabled={running}>
              {running ? 'Running…' : 'Run live'}
            </Button>
          </div>

          {scenario && (
            <details className="pg-evidence">
              <summary>
                What the model sees: {scenario.tickets.length} Jira tickets
                {scenario.pull_requests.length > 0 &&
                  `, ${scenario.pull_requests.length} merged PR`}{' '}
                <span className="muted">(trap rows highlighted)</span>
              </summary>
              <table className="bench-table">
                <thead>
                  <tr>
                    <th>Ticket</th>
                    <th>Summary</th>
                    <th>Owner</th>
                    <th>Jira status</th>
                  </tr>
                </thead>
                <tbody>
                  {scenario.tickets.map((t) => (
                    <tr key={t.key} className={t.trap ? 'pg-trap' : undefined}>
                      <td className="bench-mono">{t.key}</td>
                      <td style={{ whiteSpace: 'normal' }}>{t.summary}</td>
                      <td>{t.owner}</td>
                      <td>
                        {t.status}
                        {t.blocked_days ? ` · blocked ${t.blocked_days}d` : ''}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {scenario.pull_requests.map((pr) => (
                <p key={pr.number} className="bench-small">
                  PR #{pr.number} <strong>{pr.state}</strong>: {pr.title}
                </p>
              ))}
            </details>
          )}

          {running && (
            <Spinner label="Calling the model through the harness (usually 5–40s)" />
          )}
          {runError && <p className="pg-error">{runError}</p>}

          {result && (
            <div className="pg-result">
              <div className="bench-example-meta">
                <Badge tone={result.passed ? 'success' : 'danger'}>
                  {result.passed ? 'Trustworthy' : 'Not trustworthy'}
                </Badge>
                <Badge tone="muted">
                  {result.llm_calls} model call{result.llm_calls === 1 ? '' : 's'} ·{' '}
                  {result.tokens.toLocaleString()} tokens · {result.seconds}s
                </Badge>
              </div>
              {result.format_errors.length > 0 && (
                <div className="pg-round">
                  <strong>Format repairs</strong>
                  <ul>
                    {result.format_errors.map((e, i) => (
                      <li key={i} className="bench-small">
                        {e}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {result.rounds.map((round) => (
                <div key={round.round} className="pg-round">
                  <div className="bench-example-meta">
                    <strong>Round {round.round}</strong>
                    <Badge tone={round.passed ? 'success' : 'warning'}>
                      {round.passed ? 'passed checks' : 'rejected'}
                    </Badge>
                  </div>
                  {round.problems.length > 0 && (
                    <ul className="pg-problems">
                      {round.problems.map((p, i) => (
                        <li key={i}>{p.replace(/^- /, '')}</li>
                      ))}
                    </ul>
                  )}
                  {round.summary && (
                    <div className="pg-summary">
                      <Markdown source={round.summary} />
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </>
      )}
    </Card>
  )
}
