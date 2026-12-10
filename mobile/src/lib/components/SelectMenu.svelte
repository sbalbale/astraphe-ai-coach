<script module lang="ts">
  export type SelectOption = { value: string; label: string };
</script>

<script lang="ts">
  import { anchoredPopover, popoverEscape } from '$lib/actions/anchoredPopover';
  import { useHistoryOverlay } from '$lib/actions/historyOverlay.svelte';

  let {
    id,
    value = $bindable(),
    options = [],
    disabled = false,
    placeholder = 'Select',
    buttonClass = '',
    popoverClass = '',
    ariaLabel
  }: {
    id?: string;
    value: string;
    options: SelectOption[];
    disabled?: boolean;
    placeholder?: string;
    buttonClass?: string;
    popoverClass?: string;
    ariaLabel?: string;
  } = $props();

  let open = $state(false);
  let anchorEl = $state<HTMLElement | null>(null);
  let popoverEl = $state<HTMLElement | null>(null);
  let activeIndex = $state<number>(-1);

  const selectedLabel = $derived.by(() => {
    const m = options.find((o) => o.value === value);
    return m?.label ?? '';
  });

  function toggle() {
    if (disabled) return;
    open = !open;
    if (open) {
      activeIndex = Math.max(0, options.findIndex((o) => o.value === value));
    }
  }

  // Back closes the open list instead of leaving the page.
  useHistoryOverlay(() => open, () => close());

  function close() {
    open = false;
  }

  function selectAt(idx: number) {
    const opt = options[idx];
    if (!opt) return;
    value = opt.value;
    close();
  }

  function onButtonKey(e: KeyboardEvent) {
    if (e.key === 'Escape' && open) { // closed: let Esc reach the enclosing dialog
      e.stopPropagation();
      close();
    }
    if ((e.key === 'Enter' || e.key === ' ') && !open) {
      e.preventDefault();
      toggle();
    }
  }

  function onListKey(e: KeyboardEvent) {
    if (e.key === 'Escape' && open) { // closed: let Esc reach the enclosing dialog
      e.stopPropagation();
      close();
      return;
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      activeIndex = Math.min(options.length - 1, Math.max(0, activeIndex) + 1);
      return;
    }
    if (e.key === 'ArrowUp') {
      e.preventDefault();
      activeIndex = Math.max(0, Math.max(0, activeIndex) - 1);
      return;
    }
    if (e.key === 'Enter') {
      e.preventDefault();
      if (activeIndex >= 0) selectAt(activeIndex);
    }
  }

  $effect(() => {
    if (!open) return;
    const onDocPointerDown = (e: PointerEvent) => {
      const t = e.target as Node | null;
      if (!t) return;
      if (anchorEl?.contains(t)) return;
      if (popoverEl?.contains(t)) return;
      close();
    };
    const offEscape = popoverEscape(close);
    document.addEventListener('pointerdown', onDocPointerDown, { capture: true });
    return () => {
      document.removeEventListener('pointerdown', onDocPointerDown, { capture: true } as any);
      offEscape();
    };
  });

  const baseButton =
    'w-full flex items-center justify-between gap-2 bg-bg3 border border-border rounded-lg text-text0 outline-none focus:border-blue disabled:opacity-50';
</script>

<div class="relative inline-block w-full">
  <button
    bind:this={anchorEl}
    id={id}
    type="button"
    class={baseButton + ' ' + (buttonClass || 'p-2.5 pr-2 text-sm')}
    aria-label={ariaLabel}
    aria-haspopup="listbox"
    aria-expanded={open}
    disabled={disabled}
    onclick={toggle}
    onkeydown={onButtonKey}
  >
    <span class={selectedLabel ? 'truncate' : 'truncate opacity-60'}>
      {selectedLabel || placeholder}
    </span>
    <span class="opacity-70 shrink-0">
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <path d="M7 10l5 5 5-5" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
      </svg>
    </span>
  </button>

  {#if open}
    <div
      bind:this={popoverEl}
      use:anchoredPopover={{ anchor: anchorEl, matchWidth: 'exact' }}
      class={
        'rounded-xl border border-popover-border bg-popover shadow-[0_8px_24px_rgba(0,0,0,0.35)] p-1.5 z-[70] max-h-64 ' +
        popoverClass
      }
      role="listbox"
      tabindex="0"
      onkeydown={onListKey}
    >
    {#each options as opt, i (opt.value)}
      <button
        type="button"
        role="option"
        aria-selected={opt.value === value}
        class={[
          'w-full text-left px-2.5 py-2 rounded-lg text-[12px] transition-colors',
          i === activeIndex ? 'bg-border' : 'bg-transparent hover:bg-border',
          opt.value === value ? 'text-text0 font-medium' : 'text-text1'
        ].join(' ')}
        onclick={() => selectAt(i)}
        onmouseenter={() => (activeIndex = i)}
      >
        {opt.label}
      </button>
    {/each}
    </div>
  {/if}
</div>

