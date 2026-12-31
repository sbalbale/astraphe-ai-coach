/** Shape of static/third-party-notices.json, written by scripts/generate-notices.mjs. */
export interface NoticeText {
  file: string;
  text: string;
}

export interface NoticePackage {
  name: string;
  version: string;
  license: string;
  repository: string | null;
  homepage: string | null;
  texts: NoticeText[];
  notes: string[];
}

export const NOTICES_JSON_PATH = '/third-party-notices.json';
export const NOTICES_TEXT_PATH = '/THIRD_PARTY_NOTICES.txt';

/** Fetch the generated notices. Throws if the file is missing (e.g. a dev build that skipped generation). */
export async function loadNotices(fetchFn: typeof fetch = fetch): Promise<NoticePackage[]> {
  const res = await fetchFn(NOTICES_JSON_PATH, { cache: 'no-cache' });
  if (!res.ok) throw new Error(`notices: HTTP ${res.status}`);
  const body = (await res.json()) as { packages?: unknown };
  if (!Array.isArray(body.packages)) throw new Error('notices: malformed file');
  return body.packages as NoticePackage[];
}

/** Case-insensitive match on package name or license identifier. */
export function filterNotices(packages: NoticePackage[], query: string): NoticePackage[] {
  const q = query.trim().toLowerCase();
  if (!q) return packages;
  return packages.filter((p) => p.name.toLowerCase().includes(q) || p.license.toLowerCase().includes(q));
}
