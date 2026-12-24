import type { ArtifactOut } from '../api/sessions'
import { Markdown } from '../components/Markdown'

// "next_steps" is a field name and reads "Next steps"; a key like "test_prices.py" is a name of its own and stays as it is.
const label = (key: string) => (/^[a-z0-9]+([_-][a-z0-9]+)*$/i.test(key) ? key.replace(/[_-]+/g, ' ').replace(/^\w/, (c) => c.toUpperCase()) : key)

// The database does not keep the writer's order of fields, so put the answer first (api/export.py does the same).
const ANSWER_FIRST = ['verdict', 'decision', 'recommendation', 'answer']
function fields(value: object): [string, unknown][] {
  const rank = (k: string) => { const i = ANSWER_FIRST.indexOf(k.toLowerCase()); return i < 0 ? ANSWER_FIRST.length : i }
  return Object.entries(value).sort(([a], [b]) => rank(a) - rank(b))
}

// The synthesizer chooses the shape of content_json, so render whatever arrives.
function Value({ value, depth = 0 }: { value: unknown; depth?: number }) {
  if (value === null || value === undefined || value === '') return null
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
    return <div className="syn-text"><Markdown text={String(value)} /></div>
  }
  if (Array.isArray(value)) {
    return (
      <ul className="syn-list">
        {value.map((v, i) => (
          <li key={i}>{typeof v === 'object' && v !== null ? <Value value={v} depth={depth + 1} /> : <Markdown text={String(v)} />}</li>
        ))}
      </ul>
    )
  }
  return (
    <div className="syn-group">
      {fields(value).map(([k, v]) => (
        <section key={k} className={depth === 0 ? `syn-sec syn-sec-${k.toLowerCase().replace(/[^a-z0-9]+/g, '-')}` : undefined}>
          {depth === 0 ? <h3 className="syn-h">{label(k)}</h3> : <h4 className="syn-h2">{label(k)}</h4>}
          <Value value={v} depth={depth + 1} />
        </section>
      ))}
    </div>
  )
}

function toMarkdown(value: unknown, depth = 0): string {
  if (value === null || value === undefined || value === '') return ''
  if (typeof value !== 'object') return `${String(value)}\n\n`
  if (Array.isArray(value)) {
    return value.map((v) => (typeof v === 'object' && v !== null ? toMarkdown(v, depth + 1) : `- ${String(v)}\n`)).join('') + '\n'
  }
  return fields(value)
    .map(([k, v]) => `${'#'.repeat(Math.min(depth + 2, 5))} ${label(k)}\n\n${toMarkdown(v, depth + 1)}`)
    .join('')
}

/** The synthesis (and minority report) as Markdown, for the room's Export menu. Null when there is none. */
export function synthesisMarkdown(title: string, artifacts: ArtifactOut[]): string | null {
  const synthesis = artifacts.find((a) => a.type === 'synthesis')
  const minority = artifacts.find((a) => a.type === 'minority_report')
  if (!synthesis) return null
  return `# ${title}\n\n${toMarkdown(synthesis.content_json)}${
    minority ? `## Minority report\n\n${toMarkdown(minority.content_json, 1)}` : ''
  }`
}

export function Synthesis({ title, artifacts }: { title: string; artifacts: ArtifactOut[] }) {
  const synthesis = artifacts.find((a) => a.type === 'synthesis')
  const minority = artifacts.find((a) => a.type === 'minority_report')
  if (!synthesis) return null

  return (
    <article className="synthesis" aria-label="Final synthesis">
      <header className="syn-head">
        <div>
          <p className="room-kicker">Final synthesis</p>
          <h2 className="syn-title">{title}</h2>
        </div>
      </header>
      <Value value={synthesis.content_json} />
      {synthesis.source_turn_ids.length > 0 && (
        <p className="syn-source">Based on {synthesis.source_turn_ids.length} turns in the transcript below.</p>
      )}
      {minority && (
        <section className="syn-minority" aria-label="Minority report">
          <h3 className="syn-h">Minority report</h3>
          <Value value={minority.content_json} depth={1} />
        </section>
      )}
    </article>
  )
}
