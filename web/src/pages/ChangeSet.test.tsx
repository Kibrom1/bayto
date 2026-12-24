import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ArtifactOut } from '../api/sessions'
import { ChangeSet } from './ChangeSet'
import { stopReasonText } from './BaytoRoom'

const base = {
  branch: 'bayto/build-12345678', base_branch: 'main', switch_command: 'git switch bayto/build-12345678',
  status: 'ready_to_merge', commits: [{ sha: 'abc123def456', subject: 'feat: add queue' }],
  files: [{ status: 'A', path: 'src/queue.py' }, { status: 'M', path: 'src/app.py' }],
  files_changed: 2, insertions: 40, deletions: 3, fix_cycles: 1, open_issues: [],
  tests: { command: 'pytest -q', exit_code: 0, tail: '12 passed in 1.1s' },
  review: { verdict: 'approve', notes: 'Reads well.' },
}
const art = (over: object = {}): ArtifactOut =>
  ({ id: 'a', type: 'change_set', content_json: { ...base, ...over }, source_turn_ids: [] }) as ArtifactOut

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

describe('ChangeSet', () => {
  it('renders nothing when the session has no change set', () => {
    const { container } = render(<ChangeSet artifacts={[{ id: 's', type: 'synthesis', content_json: {}, source_turn_ids: [] }]} />)
    expect(container).toBeEmptyDOMElement()
  })

  it('shows a finished build: branch, tests with exit code, review, commits and counts', () => {
    render(<ChangeSet artifacts={[art()]} />)
    expect(screen.getByText('Ready to review and merge')).toBeInTheDocument()
    expect(screen.getByText('git switch bayto/build-12345678')).toBeInTheDocument()
    expect(screen.getByText('exit 0')).toBeInTheDocument()
    expect(screen.getByText('pytest -q')).toBeInTheDocument()
    expect(screen.getByText('12 passed in 1.1s')).toBeInTheDocument()
    expect(screen.getByText('approve')).toBeInTheDocument()
    expect(screen.getByText(/feat: add queue/)).toBeInTheDocument()
    expect(screen.getByText('+40')).toBeInTheDocument()
    expect(screen.getByText('−3')).toBeInTheDocument()
  })

  it('says plainly when a build is not finished, and what is open', () => {
    render(<ChangeSet artifacts={[art({
      status: 'needs_you', commits: [], tests: null, review: null,
      open_issues: ['The session ended early (it was stopped by hand); review the branch before trusting it.', 'No commits landed on the branch.'],
    })]} />)
    expect(screen.getByText('Needs your attention')).toBeInTheDocument()
    expect(screen.getByText(/ended early/)).toBeInTheDocument()
    expect(screen.getByText('The tester did not report a test run.')).toBeInTheDocument()
    expect(screen.getByText('The reviewer did not report.')).toBeInTheDocument()
  })

  it('says that the tests did not pass when a build finished with an accepted failure', () => {
    render(<ChangeSet artifacts={[art({ status: 'needs_you', tests: { command: 'pytest', exit_code: 1, tail: '1 failed' },
      open_issues: ['The tests did not pass: `pytest` ended with exit code 1.'] })]} />)
    expect(screen.getByText('Tests did not pass')).toBeInTheDocument()
    expect(screen.queryByText('Not finished')).not.toBeInTheDocument()
    expect(within(screen.getByLabelText('Open issues')).getByText('pytest').tagName).toBe('CODE')
  })

  it('marks a failing test run as failed, not as passed', () => {
    render(<ChangeSet artifacts={[art({ tests: { command: 'pytest', exit_code: 1, tail: '1 failed' } })]} />)
    expect(screen.getByText('exit 1')).toHaveClass('bad')
  })

  it('copies the git switch command', async () => {
    const user = userEvent.setup() // installs its own clipboard stub; spy on that one
    const writeText = vi.spyOn(navigator.clipboard, 'writeText')
    render(<ChangeSet artifacts={[art()]} />)
    await user.click(screen.getByRole('button', { name: 'Copy' }))
    expect(writeText).toHaveBeenCalledWith('git switch bayto/build-12345678')
  })
})

describe('stop reason', () => {
  it('explains a completed build', () => {
    expect(stopReasonText('build_complete')).toMatch(/reviewer approved/)
  })

  it('tells you the repository was left on the build branch, and how to get back', () => {
    render(<ChangeSet artifacts={[art()]} />)
    const note = screen.getByTestId('repo-left-on')
    expect(note).toHaveTextContent('still checked out on bayto/build-12345678')
    expect(note).toHaveTextContent('git switch main')
  })

  it('shows the test report and the review as formatted text, not raw Markdown', () => {
    render(<ChangeSet artifacts={[art({
      tests: { command: 'pytest', exit_code: 0, tail: '**What I ran**\n- `pytest` exited 0' },
      review: { verdict: 'approve', notes: 'Fine.\n\n- **Risk:** none' },
    })]} />)
    expect(screen.getByText('What I ran').tagName).toBe('STRONG')
    expect(screen.getByText('Risk:').tagName).toBe('STRONG')
  })

  it('puts Open pull request in the card header and folds the switch-back note into details', () => {
    render(<ChangeSet artifacts={[art()]} sessionId="s1" />)
    const header = screen.getByRole('banner', { hidden: true }) ?? null
    expect(header).toBeTruthy()
    expect(within(header).getByRole('button', { name: /open pull request/i })).toBeInTheDocument()
    const note = screen.getByTestId('repo-left-on')
    expect(note.tagName).toBe('DETAILS')
    expect(note).not.toHaveAttribute('open')
  })
})
