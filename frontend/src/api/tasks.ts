import request from './request'

export async function waitForTask(module: string, taskId: number): Promise<void> {
  const deadline = Date.now() + 360_000
  let failures = 0
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 1500))
    let task
    try {
      const response = await request.get(`/${module}/task/latest`)
      task = response.data
      failures = 0
    } catch (error) { if (++failures >= 3) throw error; continue }
    if (task?.id !== taskId) throw new Error('任务状态已变化，请刷新查看最新状态')
    if (task.status === 'finished') return
    if (task.status !== 'running') throw new Error(task.last_error || `采集任务${task.status}`)
  }
  throw new Error('等待超时，请刷新任务状态；尚未确认同步成功')
}
