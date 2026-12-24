import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { Markdown } from './Markdown'

describe('Markdown', () => {
  it('formats what agents write', () => {
    const { container } = render(<Markdown text={'## Plan\n\nPick **A** in `x.py`\n\n- one\n- two\n\n| a | b |\n|---|---|\n| 1 | 2 |'} />)
    expect(screen.getByText('A').tagName).toBe('STRONG')
    expect(screen.getByText('x.py').tagName).toBe('CODE')
    expect(screen.getAllByRole('listitem')).toHaveLength(2)
    expect(screen.getByRole('table')).toBeInTheDocument()
    expect(container.querySelector('h2')).toBeNull() // a message must not add to the page's outline
  })

  it('never loads an image, runs HTML or links to a script', () => {
    const { container } = render(<Markdown text={'![pixel](https://evil.example/x.png?d=secret)\n\n<img src=x onerror=alert(1)>\n\n[go](javascript:alert(1))'} />)
    expect(container.querySelector('img')).toBeNull()
    expect(screen.getByText('pixel')).toHaveAttribute('href', 'https://evil.example/x.png?d=secret')
    expect(container.innerHTML).not.toContain('javascript:')
  })

  it('opens links in a new tab without handing over this page', () => {
    render(<Markdown text="[docs](https://example.com)" />)
    expect(screen.getByRole('link')).toHaveAttribute('rel', 'noopener noreferrer')
  })
})
