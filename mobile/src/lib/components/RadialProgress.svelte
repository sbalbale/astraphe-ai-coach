<script lang="ts">
  let { value, max = 100, size = 56, color = 'var(--sky)', label, sub } = $props<{
    value: number;
    max?: number;
    size?: number;
    color?: string;
    label?: string | number;
    sub?: string;
  }>();

  const radius = $derived(size / 2 - 5);
  const circumference = $derived(2 * Math.PI * radius);
  const strokeDashoffset = $derived(circumference - (value / max) * circumference);
</script>

<div class="radial-container" style="width: {size}px; height: {size}px;">
  <svg width={size} height={size}>
    <!-- Background track -->
    <circle
      cx={size / 2}
      cy={size / 2}
      r={radius}
      fill="transparent"
      stroke="var(--bg3)"
      stroke-width="4"
    />
    <!-- Progress track -->
    <circle
      cx={size / 2}
      cy={size / 2}
      r={radius}
      fill="transparent"
      stroke={color}
      stroke-width="4"
      stroke-linecap="round"
      stroke-dasharray={circumference}
      stroke-dashoffset={strokeDashoffset}
      transform="rotate(-90 {size / 2} {size / 2})"
    />
  </svg>
  <div class="content">
    <span class="label" style="font-size: {size > 50 ? '14px' : '11px'};">{label || value}</span>
    {#if sub}
      <span class="sub">{sub}</span>
    {/if}
  </div>
</div>

<style>
  .radial-container {
    position: relative;
    flex-shrink: 0;
  }
  .content {
    position: absolute;
    inset: 0;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
  }
  .label {
    font-weight: 500;
    color: var(--text0);
    line-height: 1;
  }
  .sub {
    font-size: 11px;
    color: var(--text2);
    font-family: var(--mono);
  }
</style>
