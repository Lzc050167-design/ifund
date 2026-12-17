import axios from 'axios'
import { useEffect, useMemo, useState } from 'react'
import {
  Alert, Button, Card, Col, DatePicker, Progress, Row, Select, Space,
  Statistic, Table, Tag, message, theme,
} from 'antd'
import { ThunderboltOutlined, HistoryOutlined, InfoCircleOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import request, { errorDetail } from '../../api/request'
import PortfolioCharts from '../position/PortfolioCharts'
import FundDetailModal from '../fund/components/FundDetailModal'
import AlgoExplainer from './AlgoExplainer'
import StyleScatter from './StyleScatter'
import ReplayCompare from './ReplayCompare'
import type { LiquidityReport, PerpetualResult, ReplayResult } from './types'

interface Preset { id: number; name: string }

function periodReturn(curve: { date: string; nav: number }[], years: number): number | null {
  if (!curve.length) return null
  const end = curve[curve.length - 1]
  const cutoff = dayjs(end.date).subtract(years, 'year')
  const start = curve.find((p) => dayjs(p.date).isAfter(cutoff))
  if (!start) return null
  return (end.nav / start.nav - 1) * 100
}

function ytdReturn(curve: { date: string; nav: number }[]): number | null {
  if (!curve.length) return null
  const end = curve[curve.length - 1]
  const yearStart = dayjs(end.date).startOf('year')
  const start = curve.find((p) => !dayjs(p.date).isBefore(yearStart))
  if (!start) return null
  return (end.nav / start.nav - 1) * 100
}

function DealingReport({ data }: { data: LiquidityReport }) {
  if (data.mode === 'historical') {
    return <Alert type="warning" showIcon message="历史模拟未核验当日申赎状态，请勿据此判断当时能否交易。" />
  }
  return (
    <Card size="small">
      <details>
        <summary style={{ cursor: 'pointer' }}>
          申赎核验 · 规模和类型符合 {data.total} 只，受限 {data.blocked} 只，待核实 {data.pending} 只，
          保留 {data.limited} 只限大额基金　查看明细
        </summary>
        <p>天天基金 · {data.checked_at ? dayjs(data.checked_at).format('YYYY-MM-DD HH:mm') : '暂无可用数据'}
          {data.fallback && data.checked_at ? '（刷新失败，使用近期缓存）' : ''}。
          受限和待核实的基金暂不入围。申赎状态不能说明每笔份额的持有期限，具体以合同和公告为准。</p>
        {data.items.length > 0 && <Table size="small" rowKey="code"
          dataSource={data.items} pagination={{ pageSize: 8, showSizeChanger: false }}
          columns={[
            { title: '代码', dataIndex: 'code' }, { title: '基金', dataIndex: 'name' },
            { title: '状态', dataIndex: 'status' }, { title: '核验说明', dataIndex: 'reason' },
          ]} />}
      </details>
    </Card>
  )
}

export default function PerpetualPage() {
  const { token } = theme.useToken()
  const [failedReport, setFailedReport] = useState<LiquidityReport>()
  const [loading, setLoading] = useState(false)
  const [replayLoading, setReplayLoading] = useState(false)
  const [result, setResult] = useState<PerpetualResult | null>(null)
  const [replayResult, setReplayResult] = useState<ReplayResult | null>(null)
  const [presets, setPresets] = useState<Preset[]>([])
  const [presetId, setPresetId] = useState<number | undefined>(() => {
    const v = localStorage.getItem('perpetual_preset')
    return v === null ? undefined : Number(v)
  })
  const [asOf, setAsOf] = useState<string | undefined>()
  const [replayStart, setReplayStart] = useState<string>('2024-01-01')
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [detailCode, setDetailCode] = useState<string | null>(null)
  const [savedAt, setSavedAt] = useState<string | null>(null)

  useEffect(() => {
    request.get('/fund/presets')
      .then(({ data }) => setPresets(data.items ?? data ?? []))
      .catch(() => undefined)
    request.get('/perpetual/latest')
      .then(({ data }) => {
        if (data && data.result) {
          setResult(data.result)
          setSavedAt(data.created_at)
          setPresetId((previous) => previous ?? data.preset_id ?? undefined)
        }
      })
      .catch(() => undefined)
  }, [])

  const selectedPreset = presetId === 0 || presets.some((p) => p.id === presetId) ? presetId : undefined

  const onPresetChange = (v: number) => {
    setPresetId(v)
    localStorage.setItem('perpetual_preset', String(v))
  }

  const perf = useMemo(() => {
    if (!result?.backtest?.curve?.length) return null
    const curve = result.backtest.curve
    return {
      ytd: ytdReturn(curve),
      y1: periodReturn(curve, 1),
      y3: periodReturn(curve, 3),
      y5: periodReturn(curve, 5),
    }
  }, [result])

  const runPerpetual = async () => {
    setLoading(true)
    setFailedReport(undefined)
    try {
      const body: Record<string, unknown> = {}
      if (selectedPreset) body.preset_id = selectedPreset
      if (asOf) body.as_of = asOf
      const res = await request.post('/perpetual/run', body, { timeout: 300000 })
      if (res.data.error) {
        message.error(res.data.error)
      } else {
        setResult(res.data)
        await request.post('/perpetual/save', { result: res.data, preset_id: selectedPreset || null, as_of: asOf })
          .then(() => setSavedAt(new Date().toISOString().slice(0, 19).replace('T', ' ')))
          .catch((error) => message.error(errorDetail(error, '组合已生成，保存失败')))
      }
    } catch (e: unknown) {
      if (axios.isAxiosError(e)) setFailedReport(e.response?.data?.meta?.liquidity)
      message.error(errorDetail(e, '生成组合失败'))
    } finally {
      setLoading(false)
    }
  }

  const runReplay = async () => {
    setReplayLoading(true)
    setReplayResult(null)
    try {
      const body: Record<string, unknown> = { start: replayStart, as_of: asOf }
      if (selectedPreset) body.preset_id = selectedPreset
      const res = await request.post('/perpetual/replay', body, { timeout: 600000 })
      if (res.data.error) {
        message.error(res.data.error)
      } else {
        setReplayResult(res.data)
      }
    } catch (e: unknown) {
      message.error(errorDetail(e, '回放失败'))
    } finally {
      setReplayLoading(false)
    }
  }

  const columns = [
    {
      title: '基金', dataIndex: 'name', key: 'name', width: 160, ellipsis: true,
      render: (v: string, r: { code: string }) => <a onClick={() => setDetailCode(r.code)}>{v}</a>,
    },
    { title: '代码', dataIndex: 'code', key: 'code', width: 70 },
    {
      title: '权重', dataIndex: 'weight', key: 'weight', width: 120,
      render: (v: number) => {
        const maxW = result ? Math.max(...result.holdings.map((h) => h.weight)) : 1
        return <Progress percent={+((v / maxW) * 100).toFixed(1)} format={() => `${(v * 100).toFixed(1)}%`} size="small" />
      },
    },
    { title: '质量', dataIndex: 'quality', key: 'quality', width: 70, render: (v?: number) => v?.toFixed(3) ?? '-' },
    { title: '公司', dataIndex: 'company', key: 'company', width: 90, ellipsis: true },
    {
      title: '股票仓', dataIndex: 'position_stock', key: 'pos', width: 70,
      render: (v: number | null) => v != null ? `${v.toFixed(0)}%` : '-',
    },
    {
      title: 'YTD', dataIndex: 'ytd', key: 'ytd', width: 70,
      render: (v: number | null) => v != null ? `${v.toFixed(1)}%` : '-',
    },
    { title: '任期(年)', dataIndex: 'tenure_years', key: 'tenure', width: 70 },
    {
      title: '夏普中', dataIndex: 'sharpe_med', key: 'sharpe', width: 70,
      render: (v: number | null) => v != null ? v.toFixed(3) : '-',
    },
    {
      title: 'PC2/PC3', key: 'style', width: 100,
      render: (_: unknown, r: { style_axes: number[] }) =>
        r.style_axes ? `${r.style_axes[0]?.toFixed(2)} / ${r.style_axes[1]?.toFixed(2)}` : '-',
    },
  ]

  return (
    <Space direction="vertical" style={{ width: '100%' }} size="middle">
      <Alert type="info" showIcon message="历史模拟说明"
        description="当前候选池/经理资料存在幸存者偏差；回放未核验历史申赎状态，重筛于下一交易收盘执行，默认未计费用及申赎延迟。历史曲线不代表当时可实现的业绩。" />
      <Card size="small">
        <Space wrap>
          <Button type="primary" icon={<ThunderboltOutlined />} loading={loading} disabled={selectedPreset === undefined} onClick={runPerpetual}>
            生成永续组合
          </Button>
          <Select
            placeholder="选择预设或全部基金" style={{ minWidth: 200 }}
            value={selectedPreset} onChange={onPresetChange}
            options={[{ label: '全部基金', value: 0 }, ...presets.map((p) => ({ label: p.name, value: p.id }))]}
          />
          <DatePicker
            placeholder="决策日 / 回放截止日"
            onChange={(_, ds) => setAsOf(Array.isArray(ds) ? ds[0] || undefined : ds || undefined)}
          />
          <DatePicker
            placeholder="回放起点"
            defaultValue={dayjs('2024-01-01')}
            onChange={(_, ds) => setReplayStart(Array.isArray(ds) ? ds[0] || '2024-01-01' : ds || '2024-01-01')}
          />
          <Button icon={<HistoryOutlined />} loading={replayLoading} disabled={selectedPreset === undefined} onClick={runReplay}>
            重筛回放
          </Button>
          <Button icon={<InfoCircleOutlined />} onClick={() => setDrawerOpen(true)}>
            算法详解
          </Button>
        </Space>
      </Card>

      {failedReport && <>
        <Alert type="warning" showIcon message="本次未能生成组合，已有结果保持不变。" />
        <DealingReport data={failedReport} />
      </>}
      {result && (
        <>
          {result.meta?.liquidity
            ? <DealingReport data={result.meta.liquidity} />
            : <Alert type="info" showIcon message="这是旧版保存的组合。重新生成后可查看申赎核验明细。" />}
          {result.stats && result.meta && <Alert
            type="info" showIcon
            message={`候选 ${result.stats.universe} → 通过任期和净值检查 ${result.stats.passed_gate} → 打分 ${result.stats.scored} → 去重 -${result.stats.dedup_removed} → 对齐 ${result.stats.aligned_pool}（${result.stats.common_days} 交易日） · PC1 方差 ${(result.meta.pc1_var_ratio * 100).toFixed(1)}% · λ=${result.meta.lambda_div} μ=${result.meta.mu_style} wmax=${result.meta.wmax}`}
          />}
          <Card title={`永续组合持仓（${result.holdings.length} 只）`} size="small"
            extra={savedAt ? <span style={{ fontSize: 12, color: token.colorTextTertiary }}>保存于 {savedAt}</span> : undefined}>
            <Table
              dataSource={result.holdings} columns={columns} rowKey="code"
              size="small" pagination={false}
            />
          </Card>

          {result.backtest && result.backtest.curve?.length > 0 && (
            <>
              <Card size="small">
                <Row gutter={16}>
                  <Col span={6}>
                    <Statistic title="累计收益" value={((result.backtest.curve[result.backtest.curve.length - 1].nav - 1) * 100)} precision={2} suffix="%"
                      valueStyle={{ color: token.colorPrimary }} />
                  </Col>
                  <Col span={6}>
                    <Statistic title="年化收益" value={result.backtest.annual_return * 100} precision={2} suffix="%"
                      valueStyle={{ color: token.colorSuccess }} />
                  </Col>
                  <Col span={6}>
                    <Statistic title="最大回撤" value={result.backtest.max_drawdown * 100} precision={2} suffix="%"
                      valueStyle={{ color: token.colorError }} />
                  </Col>
                  <Col span={6}>
                    <Statistic title="夏普比率" value={result.backtest.sharpe} precision={2} />
                  </Col>
                </Row>
                {perf && (
                  <Row gutter={16} style={{ marginTop: 12 }}>
                    <Col span={6}>
                      <Statistic title="今年以来" value={perf.ytd ?? '-'} precision={2} suffix={perf.ytd != null ? '%' : ''}
                        valueStyle={perf.ytd != null ? { color: perf.ytd >= 0 ? token.colorSuccess : token.colorError } : undefined} />
                    </Col>
                    <Col span={6}>
                      <Statistic title="近一年" value={perf.y1 ?? '-'} precision={2} suffix={perf.y1 != null ? '%' : ''}
                        valueStyle={perf.y1 != null ? { color: perf.y1 >= 0 ? token.colorSuccess : token.colorError } : undefined} />
                    </Col>
                    <Col span={6}>
                      <Statistic title="近三年" value={perf.y3 ?? '-'} precision={2} suffix={perf.y3 != null ? '%' : ''}
                        valueStyle={perf.y3 != null ? { color: perf.y3 >= 0 ? token.colorSuccess : token.colorError } : undefined} />
                    </Col>
                    <Col span={6}>
                      <Statistic title="近五年" value={perf.y5 ?? '-'} precision={2} suffix={perf.y5 != null ? '%' : ''}
                        valueStyle={perf.y5 != null ? { color: perf.y5 >= 0 ? token.colorSuccess : token.colorError } : undefined} />
                    </Col>
                  </Row>
                )}
              </Card>
              <PortfolioCharts portfolio={{
                curve: result.backtest.curve.map((p) => ({ date: p.date, nav: p.nav, drawdown: p.drawdown })),
                max_drawdown: result.backtest.max_drawdown,
                annual_return: result.backtest.annual_return,
                annual_vol: result.backtest.annual_vol,
                sharpe: result.backtest.sharpe,
              }} />
            </>
          )}

          <Row gutter={16}>
            {result.diversification && <Col span={12}>
              <Card size="small" title="分散度">
                <Row gutter={8}>
                  <Col span={8}>
                    <Statistic title="原始相关均值" value={result.diversification.orig_corr_mean} precision={3} />
                  </Col>
                  <Col span={8}>
                    <Statistic title="残差相关均值" value={result.diversification.resid_corr_mean} precision={3}
                      valueStyle={{ color: token.colorSuccess }} />
                  </Col>
                  <Col span={8}>
                    <Statistic title="ENB" value={result.diversification.enb} precision={2}
                      suffix={`/ ${result.diversification.enb_target}`} />
                  </Col>
                </Row>
              </Card>
            </Col>}
            {result.meta && <Col span={12}>
              <Card size="small" title="风格轴方差占比">
                <Space>
                  <Tag>PC1(β) {(result.meta.pc1_var_ratio * 100).toFixed(1)}%</Tag>
                  {result.meta.style_axis_var?.map((v, i) => (
                    <Tag key={i}>PC{i + 2} {(v * 100).toFixed(1)}%</Tag>
                  ))}
                </Space>
              </Card>
            </Col>}
          </Row>

          {result.cloud && result.cloud.length > 0 && <StyleScatter cloud={result.cloud} onOpenDetail={setDetailCode} />}
        </>
      )}

      {replayResult && (
        <ReplayCompare
          replay={replayResult.replay}
          buyhold={replayResult.buyhold}
          turnover={replayResult.turnover}
        />
      )}

      <AlgoExplainer open={drawerOpen} onClose={() => setDrawerOpen(false)} minNavDays={result?.meta?.min_nav_days} />
      <FundDetailModal code={detailCode} open={detailCode !== null} onClose={() => setDetailCode(null)} />
    </Space>
  )
}
