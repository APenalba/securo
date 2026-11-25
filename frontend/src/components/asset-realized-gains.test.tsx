import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { AssetRealizedGains } from '@/components/asset-realized-gains'
import { renderWithProviders } from '@/test/utils'
import type { RealizedGainsReport } from '@/types'

const api = vi.hoisted(() => ({
  assets: { realizedGains: vi.fn() },
}))
const privacy = vi.hoisted(() => ({ on: false }))
const viewport = vi.hoisted(() => ({ narrow: false }))

vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => (privacy.on ? '•••••' : value) }),
}))
vi.mock('@/hooks/use-media-query', () => ({ useMediaQuery: () => viewport.narrow }))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))

const YEAR = Number(new Date().toISOString().slice(0, 4))

function report(over: Partial<RealizedGainsReport> = {}): RealizedGainsReport {
  return {
    year: YEAR,
    method: 'fifo',
    primary_currency: 'EUR',
    sales: [
      {
        asset_id: 'a1', asset_name: 'Acme Corp', ticker: 'ACME', currency: 'EUR',
        sold_on: `${YEAR}-02-01`, units: '15.000000', units_short: '0',
        proceeds: '2400.00', cost: '1600.00', gain: '800.00',
        proceeds_primary: '2400.00', cost_primary: '1600.00', gain_primary: '800.00',
        converted: true, from_ledger: true, rate_approximate: false,
        lots: [
          { acquired_on: `${YEAR - 1}-01-10`, units: '10.000000', cost: '1000.00', cost_primary: '1000.00' },
          { acquired_on: `${YEAR - 1}-03-10`, units: '5.000000', cost: '600.00', cost_primary: '600.00' },
        ],
      },
      {
        asset_id: 'a2', asset_name: 'Yen Fund', ticker: null, currency: 'JPY',
        sold_on: `${YEAR}-03-01`, units: '3.000000', units_short: '0',
        proceeds: '30000.00', cost: '20000.00', gain: '10000.00',
        proceeds_primary: null, cost_primary: null, gain_primary: null,
        converted: false, from_ledger: true, rate_approximate: false, lots: [],
      },
    ],
    proceeds_primary: '2400.00',
    cost_primary: '1600.00',
    gain_primary: '800.00',
    unconverted_count: 1,
    currency_totals: [
      { currency: 'EUR', proceeds: '2400.00', cost: '1600.00', gain: '800.00' },
      { currency: 'JPY', proceeds: '30000.00', cost: '20000.00', gain: '10000.00' },
    ],
    years: [YEAR, YEAR - 1],
    excluded_synced: 2,
    excluded_no_cost: 0,
    approximate_count: 0,
    ...over,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  privacy.on = false
  viewport.narrow = false
  api.assets.realizedGains.mockResolvedValue(report())
})

describe('AssetRealizedGains', () => {
  it('renders the sales, lots and totals', async () => {
    renderWithProviders(<AssetRealizedGains />)

    expect(await screen.findByText('Acme Corp')).toBeInTheDocument()
    expect(api.assets.realizedGains).toHaveBeenCalledWith(YEAR, 'fifo')
    expect(screen.getByText('Yen Fund')).toBeInTheDocument()
    // Sale row and total row both show the converted gain.
    expect(screen.getAllByText('€800.00').length).toBeGreaterThanOrEqual(2)
    // FIFO lots are listed under the sale.
    expect(screen.getByText(/Bought .*: 10 units for €1,000\.00/)).toBeInTheDocument()
    expect(screen.getByText(/Bought .*: 5 units for €600\.00/)).toBeInTheDocument()
    expect(screen.getByText('Total in EUR')).toBeInTheDocument()
    // A currency other than the primary gets its own native subtotal; the primary doesn't.
    expect(screen.getByText('Sales in JPY')).toBeInTheDocument()
    expect(screen.queryByText('Sales in EUR')).not.toBeInTheDocument()
    expect(screen.getByText(/synced holdings with no trade history/i)).toBeInTheDocument()
    expect(screen.getByText(/not tax advice/i)).toBeInTheDocument()
  })

  it('marks a sale that could not be converted and says it is left out of the totals', async () => {
    renderWithProviders(<AssetRealizedGains />)

    expect(await screen.findByText('not converted')).toBeInTheDocument()
    expect(screen.getByText(/left out of the totals above: 1/)).toBeInTheDocument()
  })

  it('shows an empty state when the year has no sales', async () => {
    api.assets.realizedGains.mockResolvedValue(report({ sales: [], unconverted_count: 0, currency_totals: [], excluded_synced: 0 }))
    renderWithProviders(<AssetRealizedGains />)

    expect(await screen.findByText(`No sales in ${YEAR}`)).toBeInTheDocument()
  })

  it('shows the sold-more-than-held warning', async () => {
    const base = report()
    api.assets.realizedGains.mockResolvedValue(
      report({ sales: [{ ...base.sales[0], units_short: '3.000000' }] }),
    )
    renderWithProviders(<AssetRealizedGains />)

    expect(await screen.findByText(/Sold 3 more than the recorded history holds\./)).toBeInTheDocument()
  })

  it('shows the primary cost of a lot of a foreign sale, and no lot text without units', async () => {
    const base = report()
    api.assets.realizedGains.mockResolvedValue(
      report({
        sales: [
          {
            ...base.sales[0], currency: 'USD', proceeds: '1200.00', cost: '1000.00', gain: '200.00',
            proceeds_primary: '960.00', cost_primary: '900.00', gain_primary: '60.00',
            lots: [
              { acquired_on: `${YEAR - 1}-03-03`, units: '10.000000', cost: '1000.00', cost_primary: '900.00' },
              { acquired_on: `${YEAR - 1}-05-01`, units: null, cost: '500.00', cost_primary: '450.00' },
            ],
          },
        ],
        currency_totals: [{ currency: 'USD', proceeds: '1200.00', cost: '1000.00', gain: '200.00' }],
        unconverted_count: 0,
      }),
    )
    renderWithProviders(<AssetRealizedGains />)

    expect(await screen.findByText(/: 10 units for \$1,000\.00 \(€900\.00\)/)).toBeInTheDocument()
    const noUnits = screen.getByText(/for \$500\.00 \(€450\.00\)/)
    expect(noUnits.textContent).not.toMatch(/—|units/)
    // Only foreign currencies get a "Sales in" subtotal, even when it is the only one.
    expect(screen.getByText('Sales in USD')).toBeInTheDocument()
  })

  it('marks a sale converted at an approximate rate and says so below', async () => {
    const base = report()
    api.assets.realizedGains.mockResolvedValue(
      report({
        sales: [{ ...base.sales[0], currency: 'USD', rate_approximate: true }],
        approximate_count: 1,
      }),
    )
    renderWithProviders(<AssetRealizedGains />)

    await screen.findByText('Acme Corp')
    expect(screen.getAllByTitle('Converted at the rate of the nearest stored date').length).toBeGreaterThan(0)
    expect(screen.getByText(/nearest stored date, as no rate was stored for the day: 1\./)).toBeInTheDocument()
  })

  it('names holdings left out for having no purchase price', async () => {
    api.assets.realizedGains.mockResolvedValue(report({ excluded_no_cost: 2 }))
    renderWithProviders(<AssetRealizedGains />)

    expect(
      await screen.findByText(`Holdings sold in ${YEAR} with no purchase price, left out of this report: 2.`),
    ).toBeInTheDocument()
  })

  it('does not ask under the assets query key', async () => {
    const { queryClient } = renderWithProviders(<AssetRealizedGains />)
    await screen.findByText('Acme Corp')
    const keys = queryClient.getQueryCache().getAll().map((q) => q.queryKey[0])
    expect(keys).toContain('asset-realized-gains')
    expect(keys).not.toContain('assets')
  })

  it('lays the sales out as cards on a narrow screen, with the notes below', async () => {
    viewport.narrow = true
    renderWithProviders(<AssetRealizedGains />)

    expect(await screen.findByText('Acme Corp')).toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
    // Proceeds, cost and gain are label/value lines, not columns.
    expect(screen.getAllByText('Proceeds').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Gain').length).toBeGreaterThan(0)
    expect(screen.getByText('Total in EUR')).toBeInTheDocument()
    expect(screen.getByText(/left out of the totals above: 1/)).toBeInTheDocument()
  })

  it('uses a table on a wide screen', async () => {
    renderWithProviders(<AssetRealizedGains />)

    await screen.findByText('Acme Corp')
    expect(screen.getByRole('table')).toBeInTheDocument()
    expect(screen.getByText(/left out of the totals above: 1/).closest('table')).toBeNull()
  })

  it('asks again with the average method and remembers it', async () => {
    const { user } = renderWithProviders(<AssetRealizedGains />)
    await screen.findByText('Acme Corp')

    await user.click(screen.getByRole('combobox', { name: 'Method' }))
    await user.click(await screen.findByRole('option', { name: 'Average cost' }))

    await waitFor(() => expect(api.assets.realizedGains).toHaveBeenCalledWith(YEAR, 'average'))
    expect(localStorage.getItem('securo:assets:realizedMethod')).toBe('average')
    // Lots are a FIFO-only detail.
    await waitFor(() => expect(screen.queryByText(/Bought .*: 10 units for/)).not.toBeInTheDocument())
  })

  it('hides every amount in privacy mode', async () => {
    privacy.on = true
    renderWithProviders(<AssetRealizedGains />)

    expect(await screen.findByText('Acme Corp')).toBeInTheDocument()
    expect(screen.queryByText(/800\.00/)).not.toBeInTheDocument()
    expect(screen.queryByText(/1,000\.00/)).not.toBeInTheDocument()
    expect(screen.getAllByText('•••••').length).toBeGreaterThan(0)
  })
})
