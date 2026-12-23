// 历史详情与流式输出共用解析和消毒规则，按需加载一次。
let rendererPromise: Promise<(content: string) => string> | null = null

export function getMarkdownRenderer() {
  if (!rendererPromise) {
    rendererPromise = Promise.all([
      import('dompurify'),
      import('marked'),
    ]).then(([domPurifyModule, markedModule]) => {
      const DOMPurify = domPurifyModule.default
      const { marked } = markedModule
      return (content: string) => {
        const rawHtml = marked.parse(content)
        return DOMPurify.sanitize(typeof rawHtml === 'string' ? rawHtml : '')
      }
    })
  }

  return rendererPromise
}
