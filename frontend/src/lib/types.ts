/**
 * Metadata types matching the backend API.
 */

export interface ValidationRules {
  required?: boolean
  min?: number
  max?: number
  minLength?: number
  maxLength?: number
  pattern?: string
}

export interface FieldUIConfig {
  component: string
  format?: string
  alignment?: string
  operator?: string
  mode?: string
}

export interface FieldAccess {
  read: boolean
  write: boolean
}

/** Host-owned metadata keyed by namespace; MetaForge never interprets it. */
export type ExtensionsMap = Record<string, Record<string, unknown>>

/** What a state means, not its color: the theme picks the color (ADR-0021). */
export type Tone = 'neutral' | 'info' | 'warning' | 'success' | 'danger'

export interface PicklistOption {
  value: string
  label: string
  /** Always present from the API (neutral when the metadata names none). */
  tone?: Tone
  /** Lower needs action sooner; options without one sort after those with one. */
  actionOrder?: number
  /** An end state: sorts last, and a view can hide it until picked. */
  closed?: boolean
}

export interface FieldMetadata {
  name: string
  displayName: string
  description?: string
  type: string
  primaryKey?: boolean
  readOnly?: boolean
  access?: FieldAccess
  validation?: ValidationRules
  options?: PicklistOption[]
  /** Set when the field is a status (ADR-0021). */
  status?: { listFilter: boolean } | null
  relation?: {
    entity: string
    displayField: string
  } | null
  ui: {
    display: FieldUIConfig
    edit: FieldUIConfig
    filter: FieldUIConfig
    grid: FieldUIConfig
  }
  extensions?: ExtensionsMap
}

export interface EntityOperations {
  create: boolean
  update: boolean
  delete: boolean
}

export interface EntityMetadata {
  entity: string
  displayName: string
  pluralName: string
  description?: string
  primaryKey: string
  labelField: string | null
  /** The primary status field: the first field marked as a status (ADR-0021). */
  statusField?: string | null
  isDraft?: boolean
  operations?: EntityOperations
  fields: FieldMetadata[]
  extensions?: ExtensionsMap
}

export interface FilterCondition {
  field: string
  operator: string
  value: unknown
}

export interface FilterGroup {
  operator: 'and' | 'or'
  conditions: (FilterCondition | FilterGroup)[]
}

export interface SortField {
  field: string
  direction: 'asc' | 'desc'
  /** Sort a status picklist in needs-action order instead of by its value. */
  by?: 'actionOrder'
}

export interface QueryRequest {
  fields?: string[]
  filter?: FilterGroup
  sort?: SortField[]
  limit?: number
  offset?: number
}

export interface PaginationInfo {
  total: number
  limit: number | null
  offset: number
  hasMore: boolean
}

export interface QueryResult<T = Record<string, unknown>> {
  data: T[]
  pagination: PaginationInfo
}

export type UIContext = 'display' | 'edit' | 'filter' | 'grid'

export interface FieldComponentProps<T = unknown> {
  value: T
  onChange?: (value: T) => void
  field: FieldMetadata
  disabled?: boolean
  error?: string
}
