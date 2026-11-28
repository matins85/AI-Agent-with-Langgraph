/**
 * Code block for ReactMarkdown — syntax-highlighted, with a copy button.
 *
 * ReactMarkdown calls into this twice per fenced block:
 *   - once for the <pre>  (block context, `inline` is false, has className)
 *   - once for `code`     (inline context, `inline` is true)
 * We handle the block case ourselves and defer to the parent for inline
 * `code` so inline snippets keep their simple tinted-background styling.
 */
import { useState } from 'react'
import { Button, Tooltip } from 'antd'
import { CopyOutlined, CheckOutlined } from '@ant-design/icons'
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter'
import { oneLight } from 'react-syntax-highlighter/dist/esm/styles/prism'

interface Props {
  inline?: boolean
  className?: string
  children?: React.ReactNode
}

export function CodeBlock({ inline, className, children, ...rest }: Props) {
  const text = String(children ?? '').replace(/\n$/, '')
  const languageMatch = /language-(\w+)/.exec(className ?? '')
  const language = languageMatch?.[1]

  // Inline `code` — let the browser style it via the .md-body code CSS rule.
  // Heuristic: ReactMarkdown v9 doesn't always pass `inline`, so fall back
  // to "no language class AND no newline" meaning inline.
  if (inline || (!language && !text.includes('\n'))) {
    return (
      <code className={className} {...rest}>
        {children}
      </code>
    )
  }

  return <PrettyCodeBlock code={text} language={language} />
}

function PrettyCodeBlock({ code, language }: { code: string; language?: string }) {
  const [copied, setCopied] = useState(false)

  const onCopy = async () => {
    try {
      await navigator.clipboard.writeText(code)
      setCopied(true)
      setTimeout(() => setCopied(false), 1400)
    } catch {
      // Clipboard API can fail on insecure origins or if the user denied
      // permission. Swallow silently — the user can still select the text.
    }
  }

  return (
    <div className="code-block-wrap">
      {language && <div className="code-block-lang">{language}</div>}
      <Tooltip title={copied ? 'Copied' : 'Copy'} placement="left">
        <Button
          size="small"
          type="text"
          className="code-block-copy"
          icon={copied ? <CheckOutlined /> : <CopyOutlined />}
          onClick={onCopy}
          aria-label="Copy code"
        />
      </Tooltip>
      <SyntaxHighlighter
        language={language ?? 'text'}
        style={oneLight}
        customStyle={{
          margin: 0,
          padding: '14px 16px',
          background: 'var(--bg-muted)',
          border: '1px solid var(--border-hair)',
          borderRadius: 'var(--radius)',
          fontSize: 13,
          lineHeight: 1.55,
        }}
        codeTagProps={{
          style: {
            fontFamily:
              'ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace',
          },
        }}
        // Don't wrap long lines in the middle of a token; horizontal scroll
        // on a code block is expected and preserves formatting.
        wrapLongLines={false}
      >
        {code}
      </SyntaxHighlighter>
    </div>
  )
}
