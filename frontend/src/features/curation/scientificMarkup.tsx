import { Fragment, type ReactNode } from 'react'

type ScientificTag = 'sup' | 'sub' | 'i' | 'em'

const ALLOWLISTED_TAG_RE = /<(\/?)(sup|sub|i|em)>/gi

type MarkupNode =
  | string
  | {
    tag: ScientificTag
    children: MarkupNode[]
  }

interface StackFrame {
  tag: ScientificTag | null
  rawOpen: string
  children: MarkupNode[]
}

/**
 * Parse a string into a shared AST of plain text and allowlisted bare
 * scientific markup tags (`<sup>`, `<sub>`, `<i>`, `<em>`).
 *
 * Any disallowed tag, tag with attributes (e.g. `<i onclick="...">`), or
 * unmatched open/close tag stays literal text so rendered output and stripped
 * plain text are always identical.
 */
function parseScientificMarkupNodes(text: string): MarkupNode[] {
  if (!text || !text.includes('<')) {
    return text ? [text] : []
  }

  ALLOWLISTED_TAG_RE.lastIndex = 0
  const root: StackFrame = { tag: null, rawOpen: '', children: [] }
  const stack: StackFrame[] = [root]
  let cursor = 0
  let match: RegExpExecArray | null

  while ((match = ALLOWLISTED_TAG_RE.exec(text)) !== null) {
    const matchIndex = match.index
    if (matchIndex > cursor) {
      stack[stack.length - 1]!.children.push(text.slice(cursor, matchIndex))
    }

    const rawToken = match[0]
    const isClosing = match[1] === '/'
    const tag = match[2]!.toLowerCase() as ScientificTag

    if (!isClosing) {
      stack.push({ tag, rawOpen: rawToken, children: [] })
    } else {
      // Find the nearest matching open tag on the stack.
      let matchPos = -1
      for (let i = stack.length - 1; i >= 1; i -= 1) {
        if (stack[i]!.tag === tag) {
          matchPos = i
          break
        }
      }

      if (matchPos === -1) {
        // Unmatched closing tag stays literal text.
        stack[stack.length - 1]!.children.push(rawToken)
      } else {
        // Any intervening unclosed tags become literal text inside their parent.
        while (stack.length - 1 > matchPos) {
          const unclosed = stack.pop()!
          const parent = stack[stack.length - 1]!
          parent.children.push(unclosed.rawOpen, ...unclosed.children)
        }
        const closed = stack.pop()!
        const parent = stack[stack.length - 1]!
        parent.children.push({ tag: closed.tag!, children: closed.children })
      }
    }

    cursor = matchIndex + rawToken.length
  }

  if (cursor < text.length) {
    stack[stack.length - 1]!.children.push(text.slice(cursor))
  }

  // Flush any remaining unclosed open tags as literal text.
  while (stack.length > 1) {
    const unclosed = stack.pop()!
    const parent = stack[stack.length - 1]!
    parent.children.push(unclosed.rawOpen, ...unclosed.children)
  }

  return root.children
}

function flattenMarkupNodes(nodes: readonly MarkupNode[]): string {
  let result = ''
  for (const node of nodes) {
    if (typeof node === 'string') {
      result += node
    } else {
      result += flattenMarkupNodes(node.children)
    }
  }
  return result
}

function renderMarkupNodes(nodes: readonly MarkupNode[], keyRef: { current: number }): ReactNode[] {
  return nodes.map((node) => {
    if (typeof node === 'string') {
      return node
    }
    const key = ++keyRef.current
    const children = renderMarkupNodes(node.children, keyRef)
    switch (node.tag) {
      case 'sup':
        return <sup key={key}>{children}</sup>
      case 'sub':
        return <sub key={key}>{children}</sub>
      case 'i':
        return <i key={key}>{children}</i>
      case 'em':
        return <em key={key}>{children}</em>
    }
  })
}

/**
 * Strip ONLY matched allowlisted bare scientific markup tags (`<sup>`, `<sub>`,
 * `<i>`, `<em>`) using the same parser as `parseScientificMarkup`, ensuring
 * rendered text content and stripped plain text always match for sorting,
 * search matching, tooltips, and ARIA labels.
 */
export function stripScientificMarkup(text: string): string {
  if (!text || !text.includes('<')) {
    return text
  }
  return flattenMarkupNodes(parseScientificMarkupNodes(text))
}

/**
 * Parse a string containing optional allowlisted scientific markup tags
 * (`<sup>`, `<sub>`, `<i>`, `<em>` with no attributes) into safe React nodes.
 *
 * Uses a pure tokenizer with zero `dangerouslySetInnerHTML`: any other tag or
 * tag carrying attributes (e.g. `<script>`, `<i onclick=...>`) stays escaped as
 * plain text. Unmatched open/close tags degrade safely to literal text.
 */
export function parseScientificMarkup(text: string): ReactNode {
  if (!text || !text.includes('<')) {
    return text
  }

  const nodes = parseScientificMarkupNodes(text)
  if (nodes.length === 1 && typeof nodes[0] === 'string') {
    return nodes[0]
  }
  return <Fragment>{renderMarkupNodes(nodes, { current: 0 })}</Fragment>
}

export interface ScientificMarkupTextProps {
  text: string
}

export function ScientificMarkupText({ text }: ScientificMarkupTextProps) {
  return <>{parseScientificMarkup(text)}</>
}
