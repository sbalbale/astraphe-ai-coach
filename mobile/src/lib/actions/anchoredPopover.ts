/**
 * Svelte action that pins a popover to its trigger with `position: fixed`, so
 * it is not clipped by a scrolling or `overflow-hidden` ancestor (modal bodies,
 * the page scroll area above the phone bottom nav).
 *
 * It opens below the anchor and flips above when there is more room there,
 * keeps the popover inside the viewport (capping its height and letting it
 * scroll if neither side fits), and follows the anchor on scroll and resize.
 */

export type PopoverAlign = 'left' | 'right' | 'center';

export type AnchoredPopoverOptions = {
  anchor: HTMLElement | null;
  align?: PopoverAlign;
  /** Gap between the anchor and the popover, in px. */
  gap?: number;
  /** 'min' sets min-width to the anchor's width, 'exact' sets width, 'none' leaves it alone. */
  matchWidth?: 'none' | 'min' | 'exact';
};

const EDGE = 8; // keep this far from the viewport edges

export type Placement = { top: number; left: number; maxHeight: number; side: 'below' | 'above' };

/** Pure placement maths, exported for tests. */
export function placePopover(
  anchor: { top: number; bottom: number; left: number; right: number; width: number },
  size: { width: number; height: number },
  viewport: { width: number; height: number },
  align: PopoverAlign = 'left',
  gap = 8
): Placement {
  const below = viewport.height - anchor.bottom - gap - EDGE;
  const above = anchor.top - gap - EDGE;
  const side: 'below' | 'above' = size.height <= below || below >= above ? 'below' : 'above';
  const room = Math.max(0, side === 'below' ? below : above);
  const height = Math.min(size.height, room);
  const top = side === 'below' ? anchor.bottom + gap : anchor.top - gap - height;

  let left =
    align === 'right'
      ? anchor.right - size.width
      : align === 'center'
        ? anchor.left + anchor.width / 2 - size.width / 2
        : anchor.left;
  left = Math.min(left, viewport.width - EDGE - size.width);
  left = Math.max(EDGE, left);

  return { top, left, maxHeight: room, side };
}

export function anchoredPopover(node: HTMLElement, options: AnchoredPopoverOptions) {
  let opts = options;
  let frame = 0;

  node.style.position = 'fixed';
  node.style.margin = '0';
  node.style.overflowY = 'auto';

  function update() {
    const a = opts.anchor;
    if (!a || !node.isConnected) return;
    const r = a.getBoundingClientRect();
    const match = opts.matchWidth ?? 'none';
    if (match === 'min') node.style.minWidth = `${r.width}px`;
    if (match === 'exact') node.style.width = `${r.width}px`;
    // Measure at natural height (still honouring any max-height class) before capping.
    node.style.maxHeight = '';
    const cssMax = parseFloat(getComputedStyle(node).maxHeight);
    const p = placePopover(
      r,
      { width: node.offsetWidth, height: node.offsetHeight },
      { width: window.innerWidth, height: window.innerHeight },
      opts.align,
      opts.gap ?? 8
    );
    node.style.top = `${p.top}px`;
    node.style.left = `${p.left}px`;
    node.style.maxHeight = `${Number.isFinite(cssMax) ? Math.min(cssMax, p.maxHeight) : p.maxHeight}px`;
    node.dataset.side = p.side;
  }

  function schedule() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(update);
  }

  update();
  window.addEventListener('resize', schedule);
  window.addEventListener('scroll', schedule, true);
  const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(schedule) : null;
  ro?.observe(node);

  return {
    update(next: AnchoredPopoverOptions) {
      opts = next;
      update();
    },
    destroy() {
      cancelAnimationFrame(frame);
      window.removeEventListener('resize', schedule);
      window.removeEventListener('scroll', schedule, true);
      ro?.disconnect();
    }
  };
}

/**
 * Keydown listener for an open popover: closes it on Escape and claims the key
 * (capture phase on document) so an enclosing modal does not also close.
 */
export function popoverEscape(close: () => void) {
  const onKey = (e: KeyboardEvent) => {
    if (e.key !== 'Escape') return;
    e.preventDefault();
    e.stopPropagation();
    close();
  };
  document.addEventListener('keydown', onKey, true);
  return () => document.removeEventListener('keydown', onKey, true);
}
