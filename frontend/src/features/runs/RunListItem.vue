<template>
  <button type="button" class="run-card" :class="{ active, 'live-run-card': live }" :aria-pressed="active">
    <span class="dot" :class="statusTone(status)" />
    <span class="label">{{ label }}</span>
    <time :datetime="start || undefined">{{ formatShortTime(start) }}</time>
    <span class="state">{{ statusText(status) }}</span>
    <span class="duration">{{ duration }}</span>
  </button>
</template>
<script setup lang="ts">
import { formatShortTime, statusText, statusTone } from '@/utils/formatters'
defineProps<{
  active: boolean, live?: boolean, label: string, start: string | null, status: string, duration: string,
}>()
</script>
<style scoped>
button.run-card {
  width: 100%; display: grid; grid-template-columns: 8px 1fr auto; gap: 5px 10px;
  text-align: left; align-items: center; padding: 11px 13px; color: var(--text); background: #191f26;
  border: 1px solid transparent; border-radius: 8px; font-size: 14px;
}
button.run-card:hover { background: #232b33 }
button.run-card.active { background: #192f2b; border-color: #408774; box-shadow: none }
time { text-align: right; font-size: 14px; font-weight: 550 }
.active time { color: var(--accent) }
.dot { width: 7px; height: 7px; border-radius: 50%; background: #778392 }
.dot.tone-info { background: #7eb6ff }
.dot.tone-error { background: var(--gain) }
.dot.tone-success { background: var(--loss) }
.state, .duration { font-size: 12px; color: var(--muted) }
.state { grid-column: 2; overflow-wrap: anywhere }
.duration { text-align: right }
</style>
