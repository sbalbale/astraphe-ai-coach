/**
 * The coach markdown renderer (marked + KaTeX + DOMPurify, ~300 KB) loaded on demand, for
 * screens that only sometimes show rendered notes (Plan's session sheet and editor). Until it
 * arrives, `coachMarkdown.render` is null and callers show the plain text.
 */
type Render = (text: string) => string;

let render = $state<Render | null>(null);
let loading: Promise<void> | null = null;

export const coachMarkdown = {
  /** The renderer once loaded; null before (and while) it loads. */
  get render(): Render | null {
    return render;
  },
  /** Start loading (once); resolves when `render` is set. */
  load(): Promise<void> {
    loading ??= import('$lib/coachMarkdown').then(
      (m) => {
        render = m.renderCoachMarkdownToSafeHtml;
      },
      (e) => {
        loading = null; // let a later call retry (chunk fetch failed offline)
        console.warn('[coachMarkdown] lazy load failed:', e);
        // Back online with the notes still open: try again.
        if (typeof window !== 'undefined') window.addEventListener('online', () => void coachMarkdown.load(), { once: true });
      }
    );
    return loading;
  }
};
