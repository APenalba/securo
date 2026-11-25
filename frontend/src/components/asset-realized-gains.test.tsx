import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { AssetRealizedGains } from '@/components/asset-realized-gains'
import { renderWithProviders } from '@/test/utils'
import type { RealizedGainsReport } from '@/types'

const api = vi.hoisted(() => ({
  assets: { realizedGains: vi.fn() },
}))
const privacy = vi.hoisted(() => ({ on: false }))

vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => (privacy.on ? '•••••' : value) }),
}))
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
        converted: true, from_ledger: true,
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
        converted: false, from_ledger: true, lots: [],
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
    ...over,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  privacy.on = false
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
    expect(screen.getByText(/10 units · €1,000\.00/)).toBeInTheDocument()
    expect(screen.getByText(/5 units · €600\.00/)).toBeInTheDocument()
    // More than one currency: a native total per currency.
    expect(screen.getByText('In JPY')).toBeInTheDocument()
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

  it('asks again with the average method and remembers it', async () => {
    const { user } = renderWithProviders(<AssetRealizedGains />)
    await screen.findByText('Acme Corp')

    await user.click(screen.getByRole('combobox', { name: 'Method' }))
    await user.click(await screen.findByRole('option', { name: 'Average cost' }))

    await waitFor(() => expect(api.assets.realizedGains).toHaveBeenCalledWith(YEAR, 'average'))
    expect(localStorage.getItem('securo:assets:realizedMethod')).toBe('average')
    // Lots are a FIFO-only detail.
    await waitFor(() => expect(screen.queryByText(/10 units · €1,000\.00/)).not.toBeInTheDocument())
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
