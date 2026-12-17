<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'

import type { Bar, Chan } from '@/api'

const props = defineProps<{ bars: Bar[]; chan?: Chan | null; showChan?: boolean }>()
const canvas = ref<HTMLCanvasElement | null>(null)

/** 画布上的颜色一律读自 design token（docs/11 §3.1）：写死 #ff453a/#30d158 就是把深色档的
 *  红绿钉在浅色主题上，K线与旁边那两个数字会对不上。 */
function tokens(el: HTMLElement) {
  const css = getComputedStyle(el)
  const pick = (name: string, fallback: string) => css.getPropertyValue(name).trim() || fallback
  return {
    up: pick('--zx-up', '#d70015'),
    down: pick('--zx-down', '#1a8a4a'),
    grid: pick('--zx-stroke', 'rgba(15,23,42,.10)'),
    label: pick('--zx-text-2', '#5b6472'),
    ink: pick('--zx-text', '#14161c'),
    warn: pick('--zx-warn', '#b26a00'),
    surface: pick('--zx-surface-solid', '#ffffff'),
  }
}

function draw() {
  const el = canvas.value
  if (!el) return
  const ratio = window.devicePixelRatio || 1
  const width = el.clientWidth
  const height = 260
  el.width = width * ratio
  el.height = height * ratio
  const ctx = el.getContext('2d')
  if (!ctx) return
  ctx.scale(ratio, ratio)
  ctx.clearRect(0, 0, width, height)

  const view = props.bars
  const t = tokens(el)
  ctx.font = '12px -apple-system, "SF Pro Text", "PingFang SC", sans-serif'

  // 少于两根画不出一根完整的K线。说清楚是「数据不够」，别留一张空白图让人以为坏了。
  if (view.length < 2) {
    ctx.fillStyle = t.label
    ctx.fillText('盘上K线不足两根，画不出来', 12, height / 2)
    return
  }

  // 画**全部**传进来的K线：悄悄 slice(-90) 等于把「取了 120 天」和「画了 90 天」这两件事
  // 分开又不告诉人（ADR-0012 要求实际区间写清楚）。区间用首末日期标在图上。
  const pad = { top: 10, right: 6, bottom: 34, left: 6 }
  const highs = view.map((b) => b.high)
  const lows = view.map((b) => b.low)
  const max = Math.max(...highs)
  const min = Math.min(...lows)
  const span = max - min || 1
  const plotH = height - pad.top - pad.bottom
  const step = (width - pad.left - pad.right) / view.length
  const bodyW = Math.max(1.5, step * 0.62)
  const y = (price: number) => pad.top + (1 - (price - min) / span) * plotH

  ctx.strokeStyle = t.grid
  ctx.fillStyle = t.label
  for (let i = 0; i <= 3; i++) {
    const price = min + (span * i) / 3
    const yy = y(price)
    ctx.beginPath()
    ctx.moveTo(pad.left, yy)
    ctx.lineTo(width - pad.right, yy)
    ctx.stroke()
    ctx.fillText(price.toFixed(2), pad.left + 2, yy - 3)
  }

  for (let i = 0; i < view.length; i++) {
    const b = view[i]
    const x = pad.left + step * (i + 0.5)
    // 口径沿用基准实现（旧 app.js）：收 >= 开 为阳，空心；否则实心。
    const rising = b.close >= b.open
    const color = rising ? t.up : t.down
    ctx.strokeStyle = color
    ctx.fillStyle = color
    ctx.beginPath()
    ctx.moveTo(x, y(b.high))
    ctx.lineTo(x, y(b.low))
    ctx.stroke()
    const top = y(Math.max(b.open, b.close))
    const bottom = y(Math.min(b.open, b.close))
    if (rising) {
      ctx.strokeRect(x - bodyW / 2, top, bodyW, Math.max(1, bottom - top))
    } else {
      ctx.fillRect(x - bodyW / 2, top, bodyW, Math.max(1, bottom - top))
    }
  }

  // ── 缠论叠加（笔级别，服务端算好）：中枢框在K线之下，笔与买卖点在上 ──
  // 下标与 bars 同坐标（服务端已换算），起点可为负（结构始于展示区外），画线裁剪到图内。
  if (props.showChan && props.chan) {
    const chan = props.chan
    const x = (index: number) => pad.left + step * (index + 0.5)
    const clipX = (index: number) => Math.min(Math.max(x(index), pad.left), width - pad.right)

    for (const z of chan.zhongshus) {
      const x1 = clipX(z.start_index)
      const x2 = clipX(z.end_index)
      ctx.save()
      ctx.globalAlpha = 0.1
      ctx.fillStyle = t.warn
      ctx.fillRect(x1, y(z.zg), x2 - x1, y(z.zd) - y(z.zg))
      ctx.globalAlpha = z.confirmed ? 0.65 : 0.4
      ctx.strokeStyle = t.warn
      ctx.setLineDash(z.confirmed ? [] : [4, 3])
      ctx.strokeRect(x1, y(z.zg), x2 - x1, y(z.zd) - y(z.zg))
      ctx.restore()
    }

    for (const bi of chan.bis) {
      ctx.save()
      ctx.strokeStyle = t.ink
      ctx.globalAlpha = bi.confirmed ? 0.72 : 0.45
      ctx.lineWidth = 1.4
      // 未完成笔虚线：端点还会延伸，不能画得和已确认的笔一样实。
      ctx.setLineDash(bi.confirmed ? [] : [5, 4])
      ctx.beginPath()
      ctx.moveTo(clipX(bi.start_index), y(bi.start_price))
      ctx.lineTo(clipX(bi.end_index), y(bi.end_price))
      ctx.stroke()
      ctx.restore()
    }

    // 买卖点：买红卖绿（A股红涨绿跌口径），三角+文字；未确认空心。
    // 相邻信号标签纵向错开，避免叠成一团不可读。
    const placed: { x: number; y: number }[] = []
    for (const signal of chan.signals) {
      const buy = signal.kind.startsWith('buy') || signal.kind === 'divergence_buy'
      const color = buy ? t.up : t.down
      const sx = x(signal.index)
      const sy = y(signal.price)
      const dir = buy ? 1 : -1
      ctx.save()
      ctx.strokeStyle = color
      ctx.fillStyle = color
      ctx.lineWidth = 1.4
      ctx.beginPath()
      ctx.moveTo(sx, sy + dir * 4)
      ctx.lineTo(sx - 5, sy + dir * 13)
      ctx.lineTo(sx + 5, sy + dir * 13)
      ctx.closePath()
      if (signal.confirmed) ctx.fill()
      else ctx.stroke()
      let ly = sy + dir * 24
      for (const p of placed) {
        if (Math.abs(p.x - sx) < 34 && Math.abs(p.y - ly) < 13) ly = p.y + dir * 13
      }
      // 标签不许画出图外：贴边时翻到信号点另一侧。
      if (ly > height - pad.bottom - 2) ly = sy - 16
      if (ly < pad.top + 10) ly = sy + 24
      placed.push({ x: sx, y: ly })
      ctx.font = 'bold 11px -apple-system, "PingFang SC", sans-serif'
      ctx.textAlign = 'center'
      ctx.strokeStyle = t.surface
      ctx.lineWidth = 3
      ctx.strokeText(signal.label, sx, ly)
      ctx.fillText(signal.label, sx, ly)
      ctx.restore()
    }
    ctx.textAlign = 'left'
  }

  ctx.fillStyle = t.label
  // 横轴区间：日K 是日期、分钟线带时分（`2026-12-17 10:30`）——分钟线只标
  // 月-日 时:分，年份在 240 根窗口里是冗余，标全了移动端挤不下。
  const axis = (stamp: string) => (stamp.includes(' ') ? stamp.slice(5) : stamp)
  const last = axis(view[view.length - 1].date)
  const first = axis(view[0].date)
  ctx.fillText(`${first} → ${last}`, pad.left, height - pad.bottom + 20)
}

let raf = 0
function schedule() {
  cancelAnimationFrame(raf)
  raf = requestAnimationFrame(draw)
}

let observer: MutationObserver | null = null

onMounted(() => {
  draw()
  window.addEventListener('resize', schedule)
  // 主题换了要跟着重画，否则深浅两套红绿会停在上一次算出的颜色上。
  observer = new MutationObserver(schedule)
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', schedule)
  observer?.disconnect()
})
watch(() => [props.bars, props.chan, props.showChan], schedule, { deep: true })
</script>

<template>
  <canvas ref="canvas" class="block w-full" style="height: 260px" aria-label="K线图" />
</template>
