<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'

import type { Bar, Chan } from '@/api'

// 缠论副图：MACD(12,26,9) 柱 + DIF/DEA，背驰段高亮，买卖点同步打点。
// 横轴与主图严格同构（同样的 pad/step/下标），两图竖着对齐才看得出背驰发生在哪一笔。
const props = defineProps<{ bars: Bar[]; chan: Chan }>()
const canvas = ref<HTMLCanvasElement | null>(null)

function tokens(el: HTMLElement) {
  const css = getComputedStyle(el)
  const pick = (name: string, fallback: string) => css.getPropertyValue(name).trim() || fallback
  return {
    up: pick('--zx-up', '#d70015'),
    down: pick('--zx-down', '#1a8a4a'),
    grid: pick('--zx-stroke', 'rgba(15,23,42,.10)'),
    label: pick('--zx-text-2', '#5b6472'),
    warn: pick('--zx-warn', '#b26a00'),
  }
}

function draw() {
  const el = canvas.value
  if (!el) return
  const ratio = window.devicePixelRatio || 1
  const width = el.clientWidth
  const height = 110
  el.width = width * ratio
  el.height = height * ratio
  const ctx = el.getContext('2d')
  if (!ctx) return
  ctx.scale(ratio, ratio)
  ctx.clearRect(0, 0, width, height)

  const rows = props.chan.macd
  const t = tokens(el)
  ctx.font = '11px -apple-system, "PingFang SC", sans-serif'
  if (rows.length < 2 || rows.length !== props.bars.length) {
    ctx.fillStyle = t.label
    ctx.fillText('MACD 数据不足', 12, height / 2)
    return
  }

  const pad = { top: 16, right: 6, bottom: 6, left: 6 }
  const step = (width - pad.left - pad.right) / rows.length
  const x = (index: number) => pad.left + step * (index + 0.5)
  const values = rows.flatMap((r) => [r.dif, r.dea, r.bar])
  const max = Math.max(...values, 0)
  const min = Math.min(...values, 0)
  const span = max - min || 1
  const plotH = height - pad.top - pad.bottom
  const y = (v: number) => pad.top + (1 - (v - min) / span) * plotH

  // 背驰段高亮：一买/一卖/盘整背驰点所在笔的区间底色，说明面积是在哪一段比的。
  for (const signal of props.chan.signals) {
    if (!['buy1', 'sell1', 'divergence_buy', 'divergence_sell'].includes(signal.kind)) continue
    ctx.save()
    ctx.globalAlpha = 0.1
    ctx.fillStyle = t.warn
    const x1 = Math.max(x(signal.bi_start_index), pad.left)
    const x2 = Math.min(x(signal.bi_end_index), width - pad.right)
    ctx.fillRect(x1, pad.top, x2 - x1, plotH)
    ctx.restore()
  }

  ctx.strokeStyle = t.grid
  ctx.beginPath()
  ctx.moveTo(pad.left, y(0))
  ctx.lineTo(width - pad.right, y(0))
  ctx.stroke()

  const bodyW = Math.max(1, step * 0.62)
  rows.forEach((row, i) => {
    ctx.fillStyle = row.bar >= 0 ? t.up : t.down
    const top = y(Math.max(row.bar, 0))
    const bottom = y(Math.min(row.bar, 0))
    ctx.fillRect(x(i) - bodyW / 2, top, bodyW, Math.max(1, bottom - top))
  })

  const line = (pick: (r: (typeof rows)[number]) => number, color: string) => {
    ctx.strokeStyle = color
    ctx.lineWidth = 1.2
    ctx.beginPath()
    rows.forEach((row, i) => {
      if (i === 0) ctx.moveTo(x(i), y(pick(row)))
      else ctx.lineTo(x(i), y(pick(row)))
    })
    ctx.stroke()
  }
  line((r) => r.dif, t.warn)
  line((r) => r.dea, t.label)

  // 买卖点同步打点：与主图同一套红买绿卖、空心未确认。
  for (const signal of props.chan.signals) {
    const buy = signal.kind.startsWith('buy') || signal.kind === 'divergence_buy'
    ctx.save()
    ctx.strokeStyle = buy ? t.up : t.down
    ctx.fillStyle = buy ? t.up : t.down
    ctx.beginPath()
    ctx.arc(x(signal.index), y(rows[signal.index]?.bar ?? 0), 3, 0, Math.PI * 2)
    if (signal.confirmed) ctx.fill()
    else ctx.stroke()
    ctx.restore()
  }

  ctx.fillStyle = t.label
  ctx.fillText('MACD(12,26,9)', pad.left + 2, 12)
  ctx.fillStyle = t.warn
  ctx.fillText('DIF —', pad.left + 86, 12)
  ctx.fillStyle = t.label
  ctx.fillText('DEA —', pad.left + 122, 12)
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
  observer = new MutationObserver(schedule)
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', schedule)
  observer?.disconnect()
})
watch(() => [props.bars, props.chan], schedule, { deep: true })
</script>

<template>
  <canvas ref="canvas" class="block w-full" style="height: 110px" aria-label="缠论MACD副图" />
</template>
