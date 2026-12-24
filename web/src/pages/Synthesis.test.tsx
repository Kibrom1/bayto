import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import type { ArtifactOut } from '../api/sessions'
import { Synthesis, synthesisMarkdown } from './Synthesis'

afterEach(cleanup)
const arts = [{ id: 's', type: 'synthesis', content_json: { decision: 'Ship it' }, source_turn_ids: [] }] as ArtifactOut[]

describe('Synthesis', () => {
  it('has no export buttons of its own; the room has one Export menu', () => {
    render(<Synthesis title="T" artifacts={arts} />)
    expect(screen.getByText('Ship it')).toBeInTheDocument()
    expect(screen.queryByRole('button')).toBeNull()
  })
  it('builds Markdown for the Export menu, or null without a synthesis', () => {
    expect(synthesisMarkdown('T', arts)).toContain('# T')
    expect(synthesisMarkdown('T', arts)).toContain('Ship it')
    expect(synthesisMarkdown('T', [])).toBeNull()
  })

  it('leaves file names alone when it turns field names into headings', () => {
    render(<Synthesis title="T" artifacts={[{ ...arts[0], content_json: { files_changed: { 'test_prices.py': 'Three tests added' } } }]} />)
    expect(screen.getAllByRole('heading').map((h) => h.textContent)).toEqual(['T', 'Files changed', 'test_prices.py'])
  })

  it('shows small list entries as short lines and does not repeat the title', () => {
    const a = [{ ...arts[0], content_json: { title: 'T', tests_run: [{ who: 'tester', result: 'OK' }] } }]
    render(<Synthesis title="T" artifacts={a} />)
    expect(screen.getAllByRole('heading').map((h) => h.textContent)).toEqual(['T', 'Tests run'])
    expect(screen.getAllByRole('term').map((t) => t.textContent)).toEqual(['Who', 'Result'])
  })

  it('puts the answer first whatever order the fields arrive in', () => {
    const a = [{ ...arts[0], content_json: { reasons: ['r'], verdict: 'v', next_steps: 'n', decision: 'd' } }]
    render(<Synthesis title="T" artifacts={a} />)
    expect(screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent)).toEqual(['Decision', 'Verdict', 'Reasons', 'Next steps'])
    expect(synthesisMarkdown('T', a)).toMatch(/^# T\n\n## Decision/)
  })
})
