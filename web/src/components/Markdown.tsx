import { memo } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import './Markdown.css'

// Agent text is untrusted: raw HTML stays text (react-markdown's default), and an image is shown as a link, because
// loading one would let an agent's message make this browser call any address.
const components: Components = {
  a: ({ href, children }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>,
  img: ({ src, alt }) => (typeof src === 'string' && src
    ? <a href={src} target="_blank" rel="noopener noreferrer">{alt || 'image'}</a>
    : <>{alt}</>),
  // A heading inside a message is emphasis, not part of the page's outline.
  h1: ({ children }) => <p className="md-h">{children}</p>,
  h2: ({ children }) => <p className="md-h">{children}</p>,
  h3: ({ children }) => <p className="md-h">{children}</p>,
  h4: ({ children }) => <p className="md-h">{children}</p>,
  h5: ({ children }) => <p className="md-h">{children}</p>,
  h6: ({ children }) => <p className="md-h">{children}</p>,
  table: ({ children }) => <div className="md-scroll" tabIndex={0} role="region" aria-label="Table"><table>{children}</table></div>,
}
const plugins = [remarkGfm]

/** Text written by an agent. Memoized: the room re-renders on every streamed word. */
export const Markdown = memo(function Markdown({ text }: { text: string }) {
  return <div className="md"><ReactMarkdown remarkPlugins={plugins} components={components}>{text}</ReactMarkdown></div>
})
