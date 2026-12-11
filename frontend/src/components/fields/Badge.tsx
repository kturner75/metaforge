import type { FieldComponentProps } from '@/lib/types'
import { optionTone } from '@/lib/status'

export function Badge({ value, field }: FieldComponentProps<string | null>) {
  if (value === null || value === undefined) {
    return <span className="field-empty">—</span>
  }

  // Find label from options
  const option = field.options?.find((o) => o.value === value)
  const label = option?.label ?? value

  // A status, or an option with a tone, shows a dot in its tone (ADR-0021). Other picklists
  // keep the older per-value classes.
  if (field.status || (option?.tone && option.tone !== 'neutral')) {
    return (
      <span className="field-badge field-badge-tone">
        <span aria-hidden className={`tone-dot tone-${optionTone(option)}`} />
        {label}
      </span>
    )
  }

  return <span className={`field-badge field-badge-${value}`}>{label}</span>
}
