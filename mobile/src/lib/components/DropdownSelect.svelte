<script module lang="ts">
  export type SelectOption = { value: string; label: string };

  let instance = 0;
</script>

<script lang="ts">
  /**
   * Select-only combobox (ARIA "select-only combobox" pattern): focus stays on the button,
   * the open list is a listbox whose active option follows aria-activedescendant.
   * Keys: ↓ / ↑ / Enter / Space open; ↓ ↑ Home End move; Enter / Space pick; Esc / Tab close;
   * typing letters opens the list and moves to the matching option (typeahead).
   * Back (gesture or browser button) closes the list before anything under it.
   */
  import { anchoredPopover, popoverEscape } from '$lib/actions/anchoredPopover';
  import { useHistoryOverlay } from '$lib/actions/historyOverlay.svelte';
  import { typeaheadIndex } from '$lib/utils/typeahead';

  let {
    id,
    value = $bindable(),
    options = [],
    disabled = false,
    ariaLabel,
    buttonClass = '',
    popoverClass = '',
    align = 'left',
  }: {
    id?: string;
    value: string;
    options?: SelectOption[];
    disabled?: boolean;
    ariaLabel?: string;
    buttonClass?: string;
    popoverClass?: string;
    align?: 'left' | 'right';
  } = $props();

  const uid = `dd-${++instance}`;
  const listId = `${uid}-list`;
  const optionId = (i: number) => `${uid}-opt-${i}`;

  let open = $state(false);
  let activeIndex = $state(-1);
  let anchorEl = $state<HTMLElement | null>(null);
  let popoverEl = $state<HTMLElement | null>(null);

  const selectedIndex = $derived(options.findIndex((o) => String(o.value) === String(value)));
  const selected = $derived(selectedIndex >= 0 ? options[selectedIndex] : null);
  const label = $derived(selected?.label ?? 'Select');

  const baseButton =
    'w-full flex items-center justify-between gap-2 bg-bg3 border border-border rounded-lg text-text0 outline-none focus:border-blue disabled:opacity-50';

  useHistoryOverlay(() => open, () => close());

  function openList() {
    if (disabled || open) return;
    activeIndex = selectedIndex >= 0 ? selectedIndex : 0;
    open = true;
  }

  function toggle() {
    if (open) close();
    else openList();
  }

  function close() {
    open = false;
  }

  function selectOpt(opt: SelectOption) {
    value = opt.value;
    close();
    anchorEl?.focus({ preventScroll: true });
  }

  function move(to: number) {
    if (!options.length) return;
    activeIndex = Math.max(0, Math.min(options.length - 1, to));
    popoverEl?.querySelector(`#${CSS.escape(optionId(activeIndex))}`)?.scrollIntoView({ block: 'nearest' });
  }

  let typed = '';
  let typedTimer: ReturnType<typeof setTimeout> | null = null;

  /** A printable key: open the list if needed and move to the option the typed text matches. */
  function typeahead(e: KeyboardEvent): boolean {
    if (e.key.length !== 1 || e.ctrlKey || e.metaKey || e.altKey || (e.key === ' ' && !typed)) return false;
    e.preventDefault();
    typed += e.key;
    if (typedTimer) clearTimeout(typedTimer);
    typedTimer = setTimeout(() => (typed = ''), 700);
    const from = open ? activeIndex : selectedIndex;
    if (!open) openList();
    const i = typeaheadIndex(options.map((o) => o.label), typed, from);
    if (i >= 0) move(i);
    return true;
  }

  function onKeydown(e: KeyboardEvent) {
    if (typeahead(e)) return;
    if (!open) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        openList();
      }
      return; // Esc while closed reaches the enclosing dialog
    }
    switch (e.key) {
      case 'ArrowDown':
        e.preventDefault();
        move(activeIndex + 1);
        break;
      case 'ArrowUp':
        e.preventDefault();
        move(activeIndex - 1);
        break;
      case 'Home':
        e.preventDefault();
        move(0);
        break;
      case 'End':
        e.preventDefault();
        move(options.length - 1);
        break;
      case 'Enter':
      case ' ':
        e.preventDefault();
        if (options[activeIndex]) selectOpt(options[activeIndex]);
        break;
      case 'Escape':
        e.preventDefault();
        e.stopPropagation();
        close();
        break;
      case 'Tab':
        close();
        break;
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
</script>

<div class="relative inline-block w-full">
  <button
    bind:this={anchorEl}
    id={id}
    type="button"
    role="combobox"
    class={baseButton + ' ' + (buttonClass || 'p-2.5 text-sm')}
    aria-label={ariaLabel}
    aria-haspopup="listbox"
    aria-expanded={open}
    aria-controls={open ? listId : undefined}
    aria-activedescendant={open && activeIndex >= 0 ? optionId(activeIndex) : undefined}
    disabled={disabled}
    onclick={toggle}
    onkeydown={onKeydown}
  >
    <span class="truncate">{label}</span>
    <span class="opacity-70 shrink-0">
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <path d="M7 10l5 5 5-5" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
      </svg>
    </span>
  </button>

  {#if open}
    <div
      bind:this={popoverEl}
      id={listId}
      use:anchoredPopover={{ anchor: anchorEl, align, matchWidth: 'min' }}
      class={[
        'rounded-xl border border-popover-border bg-popover shadow-[0_8px_24px_rgba(0,0,0,0.35)] p-1 z-[70] max-h-[60vh] overflow-y-auto',
        popoverClass
      ].join(' ')}
      role="listbox"
      aria-label={ariaLabel ?? 'Select'}
    >
      {#each options as opt, i (opt.value)}
        {@const isSelected = i === selectedIndex}
        <button
          type="button"
          role="option"
          id={optionId(i)}
          tabindex="-1"
          aria-selected={isSelected}
          class={[
            'w-full text-left px-2.5 py-2 rounded-lg text-[12px] font-mono transition-colors',
            isSelected ? 'bg-blue text-bg0' : i === activeIndex ? 'bg-border text-text0' : 'hover:bg-border text-text0',
            i === activeIndex ? 'outline outline-1 outline-text2 -outline-offset-1' : ''
          ].join(' ')}
          onpointermove={() => (activeIndex = i)}
          onclick={() => selectOpt(opt)}
        >
          {opt.label}
        </button>
      {/each}
    </div>
  {/if}
</div>
