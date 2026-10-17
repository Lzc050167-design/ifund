import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Alert, Button, Card, Input, Modal, Popconfirm, Select, Space, Tabs, message,
} from 'antd'
import { DeleteOutlined, EditOutlined, PlusOutlined } from '@ant-design/icons'
import request, { errorDetail } from '../../api/request'
import type { Portfolio } from './types'
import HoldingsManager from './HoldingsManager'
import HoldingsPenetration from './HoldingsPenetration'
import ReconcileView from './ReconcileView'

export default function HoldingsPage() {
  const [portfolios, setPortfolios] = useState<Portfolio[]>([])
  const [pid, setPid] = useState<number | null>(null)
  const [editOpen, setEditOpen] = useState(false)
  const [editMode, setEditMode] = useState<'create' | 'rename'>('create')
  const [editName, setEditName] = useState('')
  const [targets, setTargets] = useState<{ label: string; value: string }[]>([])
  const [binding, setBinding] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [reloadSignal, setReloadSignal] = useState(0)

  const current = useMemo(() => portfolios.find((p) => p.id === pid) ?? null, [portfolios, pid])

  const loadPortfolios = useCallback(async (selectId?: number) => {
    try {
      const { data } = await request.get<{ items: Portfolio[] }>('/reconcile/portfolios')
      const items = data.items ?? []
      setPortfolios(items)
      setPid((prev) => {
        if (selectId && items.some((p) => p.id === selectId)) return selectId
        if (prev && items.some((p) => p.id === prev)) return prev
        return items[0]?.id ?? null
      })
    } catch {
      message.error('加载实盘列表失败')
    }
  }, [])

  useEffect(() => { loadPortfolios() }, [loadPortfolios])

  const loadTargets = useCallback(async () => {
    try {
      const [saved, presets] = await Promise.all([request.get('/perpetual/saved'), request.get('/fund/presets')])
      setTargets([
        { label: '未绑定目标', value: 'none' },
        ...(saved.data.items ?? []).map((r: { id: number; as_of?: string; created_at: string }) => ({
          label: `永续组合 #${r.id} · ${r.as_of || r.created_at}`, value: `perpetual:${r.id}` })),
        ...(presets.data.items ?? presets.data ?? []).map((r: { id: number; name: string }) => ({
          label: `预设：${r.name}（随镜像重算）`, value: `preset:${r.id}` })),
      ])
    } catch (error) { message.error(errorDetail(error, '加载目标列表失败')) }
  }, [])
  useEffect(() => { loadTargets() }, [loadTargets])

  const bindTarget = async (value: string) => {
    if (!current) return
    const [target_kind, id] = value.split(':')
    setBinding(true)
    try {
      await request.patch(`/reconcile/portfolios/${current.id}`, { target_kind, target_id: id ? Number(id) : null })
      await loadPortfolios(current.id)
      setReloadSignal((s) => s + 1)
      message.success('已更新此实盘的调仓目标')
    } catch (error) { message.error(errorDetail(error)) }
    finally { setBinding(false) }
  }

  const openCreate = () => {
    setEditMode('create')
    setEditName('')
    setEditOpen(true)
  }
  const openRename = () => {
    if (!current) return
    setEditMode('rename')
    setEditName(current.name)
    setEditOpen(true)
  }
  const submitEdit = async () => {
    const name = editName.trim()
    if (!name) {
      message.warning('请输入实盘名称')
      return
    }
    if (submitting) return
    setSubmitting(true)
    try {
      if (editMode === 'create') {
        const { data } = await request.post<Portfolio>('/reconcile/portfolios', { name })
        await loadPortfolios(data.id)
        message.success('已新建实盘')
      } else if (current) {
        await request.patch(`/reconcile/portfolios/${current.id}`, { name })
        setPortfolios((prev) => prev.map((p) => (p.id === current.id ? { ...p, name } : p)))
        message.success('已重命名')
      }
      setEditOpen(false)
    } catch {
      message.error('操作失败')
    } finally { setSubmitting(false) }
  }

  const removePortfolio = async () => {
    if (!current) return
    try {
      await request.delete(`/reconcile/portfolios/${current.id}`)
      message.success('已删除实盘')
      await loadPortfolios()
    } catch {
      message.error('删除失败')
    }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <Alert type="info" showIcon
        message="此处仅记录本地账本，不向交易平台下单。金额按确认份额 × 确认单位净值填写；收益未计手续费。发生分红、再投资或拆分后，请核对并更新日终快照。" />
      <Card size="small" title="选择实盘">
        <Space wrap size="middle">
          <Select
            style={{ minWidth: 220 }}
            placeholder="选择实盘"
            value={pid ?? undefined}
            onChange={setPid}
            options={portfolios.map((p) => ({ label: p.name, value: p.id }))}
          />
          <Button icon={<PlusOutlined />} onClick={openCreate}>
            新建
          </Button>
          <Button icon={<EditOutlined />} onClick={openRename} disabled={!current}>
            重命名
          </Button>
          <Popconfirm
            title="删除该实盘？"
            description="该实盘下的持仓和交易记录将一并删除，不可恢复。"
            onConfirm={removePortfolio}
            disabled={!current || portfolios.length <= 1}
          >
            <Button icon={<DeleteOutlined />} danger disabled={!current || portfolios.length <= 1}>
              删除
            </Button>
          </Popconfirm>
        </Space>
        <Space style={{ marginTop: 12 }} wrap>
          <span>调仓目标</span>
          <Select style={{ minWidth: 360 }} options={targets} disabled={!current || binding} loading={binding}
            value={current?.target_kind === 'perpetual' ? `perpetual:${current.target_perpetual_id}` :
              current?.target_kind === 'preset' ? `preset:${current.preset_id}` : 'none'}
            onChange={bindTarget} onOpenChange={(open) => { if (open) loadTargets() }} />
        </Space>
        <div style={{ marginTop: 8 }}>
          <span style={{ color: '#999', fontSize: 12 }}>
            请选择目标来源。绑定的永续组合版本保持不变，新保存的组合不会自动替换；预设目标则按当前镜像重算。
          </span>
        </div>
      </Card>

      <Tabs
        defaultActiveKey="holdings"
        items={[
          {
            key: 'holdings',
            label: '实际持仓管理',
            children: <HoldingsManager portfolioId={pid} reloadSignal={reloadSignal} />,
          },
          {
            key: 'penetration',
            label: '底层穿透',
            children: <HoldingsPenetration portfolioId={pid} reloadSignal={reloadSignal} />,
          },
          {
            key: 'reconcile',
            label: '调仓建议',
            children: (
              <ReconcileView
                key={`${pid}-${reloadSignal}`}
                portfolioId={pid}
                onSavedTxns={() => setReloadSignal((s) => s + 1)}
              />
            ),
          },
        ]}
      />

      <Modal
        open={editOpen}
        title={editMode === 'create' ? '新建实盘' : '重命名实盘'}
        onOk={submitEdit}
        confirmLoading={submitting}
        onCancel={() => setEditOpen(false)}
        okText="确定"
        cancelText="取消"
        destroyOnClose
      >
        <Input
          autoFocus
          placeholder="实盘名称，如：我的实盘 / 老王的钱"
          value={editName}
          onChange={(e) => setEditName(e.target.value)}
          onPressEnter={submitEdit}
        />
      </Modal>
    </div>
  )
}
