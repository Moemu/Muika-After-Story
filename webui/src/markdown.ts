import MarkdownIt from 'markdown-it'

export const markdown = new MarkdownIt({ html: false, breaks: true })
markdown.renderer.rules.image = (tokens, index) => {
  return markdown.utils.escapeHtml(tokens[index].content)
}
