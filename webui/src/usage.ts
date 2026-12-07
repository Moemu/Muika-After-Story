import type { ApiModel } from '../api/client'
type UsageRow = ApiModel<'UsageRow'>

export type Counts = Pick<UsageRow, 'input' | 'output' | 'cached'>
export const empty = (): Counts => ({ input: 0, output: 0, cached: 0 })
export const tokens = (r: Counts) => r.input + r.output
export const hitRate = (r: Counts) =>
  r.input && r.cached ? ((100 * r.cached) / r.input).toFixed(1) + '%' : '—'

function add(a: Counts, r: Counts) {
  a.input += r.input
  a.output += r.output
  a.cached += r.cached
}
export function summary(rows: Counts[]) {
  const result = empty()
  for (const r of rows) add(result, r)
  return result
}
export function group(rows: UsageRow[], key: 'model' | 'day') {
  const groups = new Map<string, Counts>()
  for (const r of rows) {
    const id = r[key]
    const counts = groups.get(id) ?? empty()
    add(counts, r)
    groups.set(id, counts)
  }
  return groups
}

// UTC arithmetic preserves the database's local calendar labels across daylight-saving changes.
export function trend(days: Map<string, Counts>, start: string, end: string) {
  const date = (s: string) => new Date(s.replaceAll('.', '-') + 'T00:00:00Z')
  const cursor = date(start),
    last = date(end)
  const monthly = last.getTime() - cursor.getTime() >= 90 * 86400000
  if (monthly) cursor.setUTCDate(1)
  const bins = new Map<string, Counts>()
  const key = (s: string) => (monthly ? s.slice(0, 7) : s)
  while (cursor <= last) {
    bins.set(key(cursor.toISOString().slice(0, 10).replaceAll('-', '.')), empty())
    if (monthly) cursor.setUTCMonth(cursor.getUTCMonth() + 1)
    else cursor.setUTCDate(cursor.getUTCDate() + 1)
  }
  for (const [day, counts] of days) {
    const target = bins.get(key(day))
    if (target) add(target, counts)
  }
  return { monthly, bins: Array.from(bins, ([label, counts]) => ({ label, ...counts })) }
}
