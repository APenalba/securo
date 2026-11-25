// Realized gains tab of the Assets page: every sale of a chosen year with what
// the sold units cost and what was collected, by FIFO or by average cost. The
// numbers come from the server (GET /api/assets/realized-gains); this component
// only picks the year and method and lays the report out.
import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, Info } from 'lucide-react'

import { assets as assetsApi } from '@/lib/api'
import { formatCurrency } from '@/lib/format'
import { todayInTimezone } from '@/lib/date-utils'
import { useDisplayLocale, useDateLocale } from '@/hooks/use-display-locale'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import type { RealizedGainsMethod, RealizedGainsReport, RealizedSale } from '@/types'
import { Label } from '@/components/ui/label'
import { Skeleton } from '@/components/ui/skeleton'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Table,
  TableBody,
  TableCell,
  TableFooter,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'

const YEAR_KEY = 'securo:assets:realizedYear'
const METHOD_KEY = 'securo:assets:realizedMethod'

function readStored(key: string): string | null {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

function writeStored(key: string, value: string) {
  try {
    localStorage.setItem(key, value)
  } catch {
    // Remembering the choice is a convenience; the report works without it.
  }
}

function toNumber(value: string | null | undefined): number {
  const n = Number(value)
  return Number.isFinite(n) ? n : 0
}

function gainTone(value: number): string {
  return value >= 0 ? 'text-emerald-600' : 'text-rose-500'
}

export function AssetRealizedGains() {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const timezone = useEffectiveTimezone()
  const currentYear = Number(todayInTimezone(timezone).slice(0, 4))

  const [year, setYear] = useState<number>(() => {
    const stored = Number(readStored(YEAR_KEY))
    return Number.isInteger(stored) && stored >= 1900 && stored <= 2200 ? stored : currentYear
  })
  const [method, setMethod] = useState<RealizedGainsMethod>(() =>
    readStored(METHOD_KEY) === 'average' ? 'average' : 'fifo',
  )

  const { data: report, isLoading, isError } = useQuery({
    queryKey: ['assets', 'realized-gains', year, method],
    queryFn: () => assetsApi.realizedGains(year, method),
  })

  const years = Array.from(new Set([...(report?.years ?? []), currentYear, year])).sort((a, b) => b - a)

  const money = (value: string | null | undefined, currency: string) =>
    mask(formatCurrency(toNumber(value), currency, locale))
  const units = (value: string | null | undefined) =>
    mask(new Intl.NumberFormat(locale, { maximumFractionDigits: 6 }).format(toNumber(value)))
  const day = (value: string | null) =>
    value ? new Date(value + 'T00:00:00').toLocaleDateString(dateLocale) : t('assets.realized.unknownDate')

  const onYearChange = (value: string) => {
    setYear(Number(value))
    writeStored(YEAR_KEY, value)
  }
  const onMethodChange = (value: string) => {
    const next: RealizedGainsMethod = value === 'average' ? 'average' : 'fifo'
    setMethod(next)
    writeStored(METHOD_KEY, next)
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end gap-3">
        <div className="space-y-1">
          <Label htmlFor="realized-year" className="text-xs text-muted-foreground">
            {t('assets.realized.year')}
          </Label>
          <Select value={String(year)} onValueChange={onYearChange}>
            <SelectTrigger id="realized-year" className="w-28">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {years.map((y) => (
                <SelectItem key={y} value={String(y)}>{y}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="space-y-1">
          <Label htmlFor="realized-method" className="text-xs text-muted-foreground">
            {t('assets.realized.method')}
          </Label>
          <Select value={method} onValueChange={onMethodChange}>
            <SelectTrigger id="realized-method" className="w-44">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="fifo">{t('assets.realized.methodFifo')}</SelectItem>
              <SelectItem value="average">{t('assets.realized.methodAverage')}</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </div>

      {isLoading ? (
        <div className="space-y-2">
          {Array.from({ length: 4 }).map((_, i) => <Skeleton key={i} className="h-12 rounded-lg" />)}
        </div>
      ) : isError || !report ? (
        <div role="alert" className="rounded-xl border border-border bg-card py-12 text-center text-sm text-muted-foreground">
          {t('assets.realized.loadError')}
        </div>
      ) : report.sales.length === 0 ? (
        <div className="rounded-xl border border-border bg-card py-12 text-center text-sm text-muted-foreground">
          {t('assets.realized.empty', { year })}
        </div>
      ) : (
        <ReportTable report={report} money={money} units={units} day={day} showLots={method === 'fifo'} />
      )}

      {report && report.excluded_synced > 0 && (
        <p className="flex items-start gap-2 text-xs text-muted-foreground">
          <Info size={14} className="mt-0.5 shrink-0" aria-hidden="true" />
          {t('assets.realized.excludedSynced', { count: report.excluded_synced })}
        </p>
      )}

      <p className="flex items-start gap-2 rounded-lg border border-border bg-muted/30 px-3 py-2.5 text-xs text-muted-foreground">
        <Info size={14} className="mt-0.5 shrink-0" aria-hidden="true" />
        {t('assets.realized.disclaimer')}
      </p>
    </div>
  )
}

function ReportTable({
  report,
  money,
  units,
  day,
  showLots,
}: {
  report: RealizedGainsReport
  money: (value: string | null | undefined, currency: string) => string
  units: (value: string | null | undefined) => string
  day: (value: string | null) => string
  showLots: boolean
}) {
  const { t } = useTranslation()
  const primary = report.primary_currency

  return (
    <div className="rounded-xl border border-border bg-card shadow-sm overflow-x-auto">
      <Table className="min-w-[640px]">
        <TableHeader>
          <TableRow>
            <TableHead>{t('assets.realized.colDate')}</TableHead>
            <TableHead>{t('assets.realized.colHolding')}</TableHead>
            <TableHead className="text-end">{t('assets.realized.colUnits')}</TableHead>
            <TableHead className="text-end">{t('assets.realized.colProceeds')}</TableHead>
            <TableHead className="text-end">{t('assets.realized.colCost')}</TableHead>
            <TableHead className="text-end">{t('assets.realized.colGain')}</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {report.sales.map((sale, i) => (
            <SaleRows
              key={`${sale.asset_id}-${sale.sold_on}-${i}`}
              sale={sale}
              primary={primary}
              money={money}
              units={units}
              day={day}
              showLots={showLots}
            />
          ))}
        </TableBody>
        <TableFooter>
          <TableRow>
            <TableCell colSpan={3} className="font-medium">
              {t('assets.realized.totals', { currency: primary })}
            </TableCell>
            <TableCell className="text-end tabular-nums" dir="ltr">{money(report.proceeds_primary, primary)}</TableCell>
            <TableCell className="text-end tabular-nums" dir="ltr">{money(report.cost_primary, primary)}</TableCell>
            <TableCell className={`text-end tabular-nums font-semibold ${gainTone(toNumber(report.gain_primary))}`} dir="ltr">
              {money(report.gain_primary, primary)}
            </TableCell>
          </TableRow>
          {report.currency_totals.length > 1 &&
            report.currency_totals.map((c) => (
              <TableRow key={c.currency}>
                <TableCell colSpan={3} className="text-xs text-muted-foreground">
                  {t('assets.realized.totalsIn', { currency: c.currency })}
                </TableCell>
                <TableCell className="text-end text-xs tabular-nums text-muted-foreground" dir="ltr">{money(c.proceeds, c.currency)}</TableCell>
                <TableCell className="text-end text-xs tabular-nums text-muted-foreground" dir="ltr">{money(c.cost, c.currency)}</TableCell>
                <TableCell className={`text-end text-xs tabular-nums ${gainTone(toNumber(c.gain))}`} dir="ltr">{money(c.gain, c.currency)}</TableCell>
              </TableRow>
            ))}
          {report.unconverted_count > 0 && (
            <TableRow>
              <TableCell colSpan={6} className="text-xs text-amber-700 dark:text-amber-300 whitespace-normal">
                {t('assets.realized.unconvertedNote', { count: report.unconverted_count })}
              </TableCell>
            </TableRow>
          )}
        </TableFooter>
      </Table>
    </div>
  )
}

function SaleRows({
  sale,
  primary,
  money,
  units,
  day,
  showLots,
}: {
  sale: RealizedSale
  primary: string
  money: (value: string | null | undefined, currency: string) => string
  units: (value: string | null | undefined) => string
  day: (value: string | null) => string
  showLots: boolean
}) {
  const { t } = useTranslation()
  const foreign = sale.currency !== primary
  const shortUnits = toNumber(sale.units_short)
  const lots = showLots ? sale.lots : []
  const hasExtra = lots.length > 0 || shortUnits > 0

  // The primary-currency line sits under the native amount; a row that could
  // not be converted says so instead of showing a made-up figure.
  const primaryLine = (value: string | null, tone?: string) =>
    foreign && sale.converted ? (
      <span className={`block text-[10px] ${tone ?? 'text-muted-foreground'}`} dir="ltr">
        {money(value, primary)}
      </span>
    ) : null

  return (
    <>
      <TableRow className={hasExtra ? 'border-b-0' : undefined}>
        <TableCell className="whitespace-nowrap tabular-nums">{day(sale.sold_on)}</TableCell>
        <TableCell>
          <span className="block font-medium text-foreground">{sale.asset_name}</span>
          {sale.ticker && <span className="block text-[11px] text-muted-foreground">{sale.ticker}</span>}
          {!sale.from_ledger && (
            <span className="block text-[11px] text-muted-foreground">{t('assets.realized.manual')}</span>
          )}
        </TableCell>
        <TableCell className="text-end tabular-nums" dir="ltr">{sale.units != null ? units(sale.units) : '—'}</TableCell>
        <TableCell className="text-end tabular-nums" dir="ltr">
          {money(sale.proceeds, sale.currency)}
          {primaryLine(sale.proceeds_primary)}
        </TableCell>
        <TableCell className="text-end tabular-nums" dir="ltr">
          {money(sale.cost, sale.currency)}
          {primaryLine(sale.cost_primary)}
        </TableCell>
        <TableCell className="text-end tabular-nums" dir="ltr">
          <span className={`font-semibold ${gainTone(toNumber(sale.gain))}`}>{money(sale.gain, sale.currency)}</span>
          {primaryLine(sale.gain_primary, gainTone(toNumber(sale.gain_primary)))}
          {foreign && !sale.converted && (
            <span className="block text-[10px] text-amber-700 dark:text-amber-300">
              {t('assets.realized.notConverted')}
            </span>
          )}
        </TableCell>
      </TableRow>
      {hasExtra && (
        <TableRow className="hover:bg-transparent">
          <TableCell colSpan={6} className="pt-0 whitespace-normal">
            {lots.length > 0 && (
              <ul className="space-y-0.5 text-[11px] text-muted-foreground tabular-nums">
                {lots.map((lot, i) => (
                  <li key={i}>
                    {t('assets.realized.lot', {
                      date: day(lot.acquired_on),
                      units: lot.units != null ? units(lot.units) : '—',
                      cost: money(lot.cost, sale.currency),
                    })}
                  </li>
                ))}
              </ul>
            )}
            {shortUnits > 0 && (
              <p className="mt-1 flex items-start gap-1.5 text-[11px] text-amber-700 dark:text-amber-300">
                <AlertTriangle size={12} className="mt-0.5 shrink-0" aria-hidden="true" />
                {t('assets.realized.unitsShort', { units: units(sale.units_short) })}
              </p>
            )}
          </TableCell>
        </TableRow>
      )}
    </>
  )
}
