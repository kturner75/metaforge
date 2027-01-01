import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { describe, expect, it } from 'vitest'
import '@/components/styles'
import type { AggregateRequest } from '@/hooks/useApi'
import type { ScreenConfig } from '@/lib/screenTypes'
import type { EntityMetadata, FieldMetadata, FilterGroup, QueryRequest } from '@/lib/types'
import type { ConfigBase } from '@/lib/viewTypes'
import { ConfiguredComponent } from './ConfiguredComponent'
import { EntityCrudScreen } from './EntityCrudScreen'

const ui = { component: '' }
const fieldUi = { display: ui, edit: ui, filter: ui, grid: ui }

const fields: FieldMetadata[] = [
  { name: 'id', displayName: 'ID', type: 'text', primaryKey: true, ui: fieldUi },
  { name: 'name', displayName: 'Name', type: 'name', ui: fieldUi },
  { name: 'city', displayName: 'City', type: 'text', ui: fieldUi },
  {
    name: 'companyId',
    displayName: 'Company',
    type: 'relation',
    relation: { entity: 'Company', displayField: 'name' },
    ui: fieldUi,
  },
  {
    name: 'status',
    displayName: 'Status',
    type: 'picklist',
    status: { listFilter: true },
    options: [
      { value: 'lead', label: 'Lead', tone: 'info', actionOrder: 1 },
      { value: 'active', label: 'Active', tone: 'success', actionOrder: 2 },
      { value: 'inactive', label: 'Inactive', tone: 'neutral', closed: true },
    ],
    ui: fieldUi,
  },
]

const contactMetadata: EntityMetadata = {
  entity: 'Contact',
  displayName: 'Contact',
  pluralName: 'Contacts',
  primaryKey: 'id',
  labelField: 'name',
  statusField: 'status',
  fields,
}

const contactScreen: ScreenConfig = {
  slug: 'contacts',
  name: 'Contacts',
  type: 'entity',
  entityName: 'Contact',
  nav: { section: 'CRM', order: 1, icon: null, label: 'Contacts', requiredRole: null },
  views: { list: 'yaml:contact-grid' },
}

const orFilter: FilterGroup = {
  operator: 'or',
  conditions: [
    { field: 'name', operator: 'eq', value: 'a' },
    { field: 'name', operator: 'eq', value: 'b' },
  ],
}

const andFilter: FilterGroup = {
  operator: 'and',
  conditions: [{ field: 'name', operator: 'eq', value: 'a' }],
}

const cityDrilldown: FilterGroup = {
  operator: 'and',
  conditions: [{ field: 'city', operator: 'eq', value: 'X' }],
}

function makeConfig(overrides: Partial<ConfigBase> = {}): ConfigBase {
  return {
    id: 'yaml:contact-grid',
    name: 'Contact Grid',
    entityName: 'Contact',
    pattern: 'query',
    style: 'grid',
    scope: 'global',
    source: 'yaml',
    dataConfig: {},
    styleConfig: {},
    ...overrides,
  }
}

function makeClient(): QueryClient {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  })
  client.setQueryData(['metadata', 'Contact'], contactMetadata)
  return client
}

function findQueryRequest(client: QueryClient, entity: string): QueryRequest | undefined {
  const matches = client.getQueryCache().findAll({ queryKey: ['query', entity] })
  return matches.at(-1)?.queryKey[2] as QueryRequest | undefined
}

function findAggregateRequest(client: QueryClient, entity: string): AggregateRequest | undefined {
  const matches = client.getQueryCache().findAll({ queryKey: ['aggregate', entity] })
  return matches.at(-1)?.queryKey[2] as AggregateRequest | undefined
}

function renderListScreen(
  config: ConfigBase,
  drilldownFilter?: FilterGroup,
): { html: string; client: QueryClient } {
  const client = makeClient()
  client.setQueryData(['screen', 'contacts'], { data: contactScreen })
  client.setQueryData(['viewConfig', config.id], { data: config })

  const initialEntry = drilldownFilter
    ? { pathname: '/contacts', state: { drilldownFilter } }
    : '/contacts'

  const html = renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/:slug" element={<EntityCrudScreen />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { html, client }
}

function renderConfigured(
  config: ConfigBase,
  options: {
    parentContext?: { recordId: string }
    seedCounts?: { request: AggregateRequest; data: Record<string, unknown>[] }
  } = {},
): { html: string; client: QueryClient } {
  const client = makeClient()
  if (options.seedCounts) {
    client.setQueryData(['aggregate', 'Contact', options.seedCounts.request], {
      data: options.seedCounts.data,
      total: options.seedCounts.data.length,
    })
  }

  const html = renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ConfiguredComponent config={config} parentContext={options.parentContext} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { html, client }
}

describe('EntityCrudScreen drilldown filter merging', () => {
  it('keeps an "or" view filter nested inside "and" when a drilldown is applied', () => {
    const viewFilter: FilterGroup = {
      operator: 'or',
      conditions: [
        { field: 'name', operator: 'eq', value: 'a' },
        { field: 'name', operator: 'eq', value: 'b' },
      ],
    }
    const { client } = renderListScreen(
      makeConfig({ dataConfig: { filter: viewFilter } }),
      cityDrilldown,
    )

    expect(findQueryRequest(client, 'Contact')?.filter).toEqual({
      operator: 'and',
      conditions: [viewFilter, { field: 'city', operator: 'eq', value: 'X' }],
    })
    expect(viewFilter.conditions).toHaveLength(2)
  })

  it('shows only the drilldown condition in "Filtered by" and returns to the view filter when cleared', () => {
    const config = makeConfig({ dataConfig: { filter: orFilter } })
    const { html: withDrilldown } = renderListScreen(config, cityDrilldown)

    const badgeMatch = withDrilldown.match(/<div class="drilldown-filter-badge">.*?<\/div>/)
    expect(badgeMatch).not.toBeNull()
    expect(badgeMatch![0]).toContain('Filtered by:')
    expect(badgeMatch![0]).toContain('city = X')
    expect(badgeMatch![0]).toContain('Clear filter')
    expect(badgeMatch![0]).not.toContain('name')

    const { html: cleared, client: clearedClient } = renderListScreen(config)
    expect(cleared).not.toContain('drilldown-filter-badge')
    expect(findQueryRequest(clearedClient, 'Contact')?.filter).toEqual(orFilter)
  })

  it('does not crash on a drilldown when the view filter is {}', () => {
    const emptyFilter = {} as FilterGroup
    const { client } = renderListScreen(
      makeConfig({ dataConfig: { filter: emptyFilter } }),
      cityDrilldown,
    )

    expect(findQueryRequest(client, 'Contact')?.filter).toEqual(cityDrilldown)
  })

  it('keeps an "and" view filter flat with the view conditions first and drilldown after', () => {
    const { client } = renderListScreen(
      makeConfig({ dataConfig: { filter: andFilter } }),
      cityDrilldown,
    )

    expect(findQueryRequest(client, 'Contact')?.filter).toEqual({
      operator: 'and',
      conditions: [
        { field: 'name', operator: 'eq', value: 'a' },
        { field: 'city', operator: 'eq', value: 'X' },
      ],
    })
  })
})

describe('ConfiguredComponent context and status filter merging', () => {
  it('keeps an "or" view filter nested inside "and" when a context filter is added', () => {
    const config = makeConfig({
      dataConfig: { filter: orFilter, contextFilter: { field: 'companyId' } },
      styleConfig: { statusFilter: false },
    })
    const { client } = renderConfigured(config, { parentContext: { recordId: 'co-1' } })

    expect(findQueryRequest(client, 'Contact')?.filter).toEqual({
      operator: 'and',
      conditions: [orFilter, { field: 'companyId', operator: 'eq', value: 'co-1' }],
    })
  })

  it('keeps an "and" view filter flat when a context filter is added', () => {
    const config = makeConfig({
      dataConfig: { filter: andFilter, contextFilter: { field: 'companyId' } },
      styleConfig: { statusFilter: false },
    })
    const { client } = renderConfigured(config, { parentContext: { recordId: 'co-1' } })

    expect(findQueryRequest(client, 'Contact')?.filter).toEqual({
      operator: 'and',
      conditions: [
        { field: 'name', operator: 'eq', value: 'a' },
        { field: 'companyId', operator: 'eq', value: 'co-1' },
      ],
    })
  })

  it('shows the status filter on an "or" view and requests counts under the view filter', () => {
    const config = makeConfig({ dataConfig: { filter: orFilter } })
    const expectedCountsRequest: AggregateRequest = {
      groupBy: ['status'],
      measures: [{ field: '*', aggregate: 'count', label: 'count' }],
      filter: orFilter,
    }
    const { client } = renderConfigured(config)

    expect(findAggregateRequest(client, 'Contact')).toEqual(expectedCountsRequest)
    expect(findQueryRequest(client, 'Contact')?.filter).toEqual(orFilter)

    const { html } = renderConfigured(config, {
      seedCounts: {
        request: expectedCountsRequest,
        data: [
          { status: 'lead', count: 3 },
          { status: 'active', count: 5 },
        ],
      },
    })
    expect(html).toContain('aria-label="Filter contacts by status"')
    expect(html).toContain('All 8')
    expect(html).toContain('3 lead')
    expect(html).toContain('5 active')
  })

  it('narrows an "or" view with a status condition while keeping counts under the view filter', () => {
    const config = makeConfig({
      dataConfig: { filter: orFilter },
      styleConfig: { statusFilter: { hideClosed: true } },
    })
    const { client } = renderConfigured(config)

    expect(findAggregateRequest(client, 'Contact')?.filter).toEqual(orFilter)
    expect(findQueryRequest(client, 'Contact')?.filter).toEqual({
      operator: 'and',
      conditions: [orFilter, { field: 'status', operator: 'notIn', value: ['inactive'] }],
    })
  })

  it('combines an "or" view filter with both a context filter and a status condition', () => {
    const config = makeConfig({
      dataConfig: { filter: orFilter, contextFilter: { field: 'companyId' } },
      styleConfig: { statusFilter: { hideClosed: true } },
    })
    const { client } = renderConfigured(config, { parentContext: { recordId: 'co-1' } })

    expect(findAggregateRequest(client, 'Contact')?.filter).toEqual({
      operator: 'and',
      conditions: [orFilter, { field: 'companyId', operator: 'eq', value: 'co-1' }],
    })
    expect(findQueryRequest(client, 'Contact')?.filter).toEqual({
      operator: 'and',
      conditions: [
        orFilter,
        { field: 'companyId', operator: 'eq', value: 'co-1' },
        { field: 'status', operator: 'notIn', value: ['inactive'] },
      ],
    })
  })
})
